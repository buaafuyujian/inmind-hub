"""按 commit 校验本地产物的下载 manifest；不保存下载 URL、签名参数或凭证。

LFS 文件的本地产物是实体，而仓库树项和 Provider 的 Git blob SHA 指向 pointer。
清单同时保存实体身份（大小、SHA-256/OID）和已核验的 pointer 原文，复用时分别
核对本地实体与当前 Provider 给出的 Git 身份，不能把两者当成同一个哈希。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import TypedDict

from ..errors import LfsInvalidPointer
from ..lfs import LfsPointer, parse_pointer
from ..paths import valid_commit, valid_relative_path
from .hashes import new_git_blob_digest

MANIFEST_RELATIVE_PATH = Path('.inmind_hub/manifest.json')
METADATA_DIRECTORY = MANIFEST_RELATIVE_PATH.parts[0]
# 3：LFS 同时记录实体身份与 pointer 原文；旧清单缺少 pointer 身份，不能直接复用。
_MANIFEST_VERSION = 3
_OID_RE = re.compile(r'[0-9a-f]{64}')


class ManifestEntry(TypedDict):
    size: int
    sha256: str
    lfs: bool
    pointer: str | None


def is_reserved_path(path: str) -> bool:
    """路径是否占用下载元数据目录（或其子路径）；保持既有平台大小写归一。"""
    reserved = os.path.normcase(METADATA_DIRECTORY)
    normalized = os.path.normcase(path)
    return normalized == reserved or normalized.startswith(reserved + os.sep)


def _pointer_document(value: object, *, size: int, sha256: str) -> bytes | None:
    """校验清单中的 pointer 原文与实体声明一致，返回可做 Git blob 校验的字节。"""
    if not isinstance(value, str):
        return None
    try:
        document = value.encode('ascii')
        pointer: LfsPointer | None = parse_pointer(document)
    except (LfsInvalidPointer, UnicodeEncodeError):
        return None
    if pointer is None or pointer['oid'] != sha256 or pointer['size'] != size:
        return None
    return document


def manifest_path(root: Path) -> Path:
    return root / MANIFEST_RELATIVE_PATH


def parse_manifest(payload: object, commit: str) -> dict[str, ManifestEntry] | None:
    """校验清单文档结构；版本或 commit 不符、内容损坏时返回 None。"""
    try:
        if not isinstance(payload, dict):
            return None
        if payload.get('version') != _MANIFEST_VERSION or payload.get('commit') != commit:
            return None
        raw_files = payload['files']
        if not isinstance(raw_files, dict):
            return None
        files: dict[str, ManifestEntry] = {}
        for path, raw in raw_files.items():
            if not valid_relative_path(path) or not isinstance(raw, dict):
                return None
            size = raw['size']
            sha256 = raw['sha256']
            lfs = raw['lfs']
            pointer = raw.get('pointer')
            if type(size) is not int or size < 0 or not isinstance(sha256, str) or not _OID_RE.fullmatch(sha256):
                return None
            if type(lfs) is not bool:
                return None
            if lfs:
                if _pointer_document(pointer, size=size, sha256=sha256) is None:
                    return None
            elif pointer is not None:
                return None
            files[path] = {'size': size, 'sha256': sha256, 'lfs': lfs, 'pointer': pointer}
        return files
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def load_manifest(root: Path, commit: str) -> dict[str, ManifestEntry]:
    """读取同一 commit 的完整有效清单；任何损坏都安全回退为全量下载。"""
    try:
        payload = json.loads(manifest_path(root).read_text(encoding='utf-8'))
        return parse_manifest(payload, commit) or {}
    except (OSError, ValueError):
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
    """一次读盘同时核对清单、本地内容与 Provider 的 Git 身份，全部匹配才跳过。

    普通文件的本地字节就是 Git blob 内容；LFS 的本地字节是实体，必须使用清单中
    已验证的 pointer 原文去匹配 Provider 的 Git blob SHA，而不是对实体求 Git 哈希。
    """
    try:
        size = entry['size']
        lfs = entry['lfs']
        if type(size) is not int or size < 0 or type(lfs) is not bool:
            return False
        if not destination.is_file() or destination.stat().st_size != size:
            return False
        git_digest: hashlib._Hash | None = None
        if lfs:
            pointer_document = _pointer_document(entry['pointer'], size=size, sha256=entry['sha256'])
            if pointer_document is None:
                return False
            if expected_git_sha is not None:
                pointer_digest = new_git_blob_digest(len(pointer_document), expected_git_sha)
                pointer_digest.update(pointer_document)
                if pointer_digest.hexdigest() != expected_git_sha:
                    return False
        else:
            if entry['pointer'] is not None:
                return False
            if expected_git_sha is not None:
                git_digest = new_git_blob_digest(size, expected_git_sha)
        digest = hashlib.sha256()
        with destination.open('rb') as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                if git_digest is not None:
                    git_digest.update(chunk)
        # 即使文件和 manifest 被同时改写，也不能伪造 Provider 给出的 Git 身份：
        # 普通文件由实体绑定，LFS 由清单中 pointer 原文的 Git blob 哈希绑定。
        return digest.hexdigest() == entry['sha256'] and (
            git_digest is None or git_digest.hexdigest() == expected_git_sha
        )
    except (KeyError, OSError, TypeError, ValueError):
        return False


def write_manifest(root: Path, commit: str, files: dict[str, ManifestEntry]) -> None:
    payload = manifest_payload(commit, files)
    path = manifest_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2), encoding='utf-8')
    temporary.replace(path)


def manifest_payload(commit: str, files: dict[str, ManifestEntry]) -> dict[str, object]:
    if not valid_commit(commit):
        raise ValueError('commit 必须是完整提交哈希')
    return {'version': _MANIFEST_VERSION, 'commit': commit, 'files': files}
