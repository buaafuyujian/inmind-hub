"""按 commit 校验本地产物的下载 manifest；不保存 URL 或凭证。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import TypedDict

from ..paths import valid_commit, valid_relative_path
from .hashes import new_git_blob_digest

MANIFEST_RELATIVE_PATH = Path('.inmind_hub/manifest.json')
# 2：普通文件开始支持 Git blob 校验，旧清单不能证明 raw 内容已验证。
_MANIFEST_VERSION = 2
_OID_RE = re.compile(r'[0-9a-f]{64}')


class ManifestEntry(TypedDict):
    size: int
    sha256: str


def manifest_path(root: Path) -> Path:
    return root / MANIFEST_RELATIVE_PATH


def load_manifest(root: Path, commit: str) -> dict[str, ManifestEntry]:
    """读取同一 commit 的完整有效清单；任何损坏都安全回退为全量下载。"""
    try:
        payload = json.loads(manifest_path(root).read_text(encoding='utf-8'))
        if payload.get('version') != _MANIFEST_VERSION or payload.get('commit') != commit:
            return {}
        raw_files = payload['files']
        if not isinstance(raw_files, dict):
            return {}
        files: dict[str, ManifestEntry] = {}
        for path, raw in raw_files.items():
            if not valid_relative_path(path) or not isinstance(raw, dict):
                return {}
            size = raw['size']
            sha256 = raw['sha256']
            if type(size) is not int or size < 0 or not isinstance(sha256, str) or not _OID_RE.fullmatch(sha256):
                return {}
            files[path] = {'size': size, 'sha256': sha256}
        return files
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_entry_matches(
    entry: ManifestEntry,
    destination: Path,
    *,
    expected_git_sha: str | None = None,
) -> bool:
    """一次读盘同时核对 manifest 与 Provider 的内容身份，全部匹配才允许跳过。"""
    try:
        if not destination.is_file() or destination.stat().st_size != entry['size']:
            return False
        digest = hashlib.sha256()
        git_digest = new_git_blob_digest(entry['size'], expected_git_sha) if expected_git_sha else None
        with destination.open('rb') as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                if git_digest is not None:
                    git_digest.update(chunk)
        # 即使文件和 manifest 被同时改写，也不能伪造 Provider 给出的 Git 身份。
        return digest.hexdigest() == entry['sha256'] and (
            git_digest is None or git_digest.hexdigest() == expected_git_sha
        )
    except OSError:
        return False


def write_manifest(root: Path, commit: str, files: dict[str, ManifestEntry]) -> None:
    if not valid_commit(commit):
        raise ValueError('commit 必须是完整提交哈希')
    path = manifest_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {'version': _MANIFEST_VERSION, 'commit': commit, 'files': files}
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2), encoding='utf-8')
    temporary.replace(path)
