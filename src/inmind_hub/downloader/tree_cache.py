"""按不可变提交缓存完整文件树元数据（仅在显式配置 cache_dir 时启用）。

缓存只保存路径、大小和 Git blob 身份，用于减少同一提交的重复列树请求；
不保存内容、地址或凭证，也不替代下载后的身份核验。损坏、旧版本或不可读一律视为未命中。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

from ..paths import valid_commit, valid_relative_path
from ..providers import FileEntry

_FORMAT_VERSION = 1
_TREE_DIRECTORY = 'trees'


def tree_cache_path(cache_dir: str | Path, *, base_url: str, repo: str, commit: str) -> Path:
    """按服务地址、仓库和提交隔离，返回对应 JSON 路径。"""
    if not valid_commit(commit):
        raise ValueError('commit 必须是完整提交哈希')
    namespace = hashlib.sha256(f'{base_url.rstrip("/")}\0{repo}'.encode()).hexdigest()[:32]
    return Path(cache_dir) / _TREE_DIRECTORY / namespace / f'{commit.lower()}.json'


def _serialize(entries: tuple[FileEntry, ...]) -> dict[str, object]:
    files: list[dict[str, object]] = []
    for entry in entries:
        if entry.is_directory or not valid_relative_path(entry.path) or entry.name != entry.path.rsplit('/', 1)[-1]:
            raise ValueError('缓存只接受规范的文件路径')
        if entry.size is not None and (type(entry.size) is not int or entry.size < 0):
            raise ValueError('文件大小无效')
        if entry.git_sha is not None and not valid_commit(entry.git_sha):
            raise ValueError('Git blob 身份无效')
        files.append({'name': entry.name, 'path': entry.path, 'size': entry.size, 'git_sha': entry.git_sha})
    return {'format_version': _FORMAT_VERSION, 'files': sorted(files, key=lambda item: str(item['path']))}


def read_tree_cache(path: Path) -> tuple[FileEntry, ...] | None:
    """读取并严格校验缓存；任何损坏或不可读返回 None，由调用方回源。"""
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(payload, dict) or payload.get('format_version') != _FORMAT_VERSION:
            return None
        rows = payload.get('files')
        if not isinstance(rows, list):
            return None
        entries: list[FileEntry] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                return None
            name, relpath, size, git_sha = row.get('name'), row.get('path'), row.get('size'), row.get('git_sha')
            if (
                not isinstance(name, str)
                or not isinstance(relpath, str)
                or not valid_relative_path(relpath)
                or name != relpath.rsplit('/', 1)[-1]
                or relpath in seen
            ):
                return None
            if size is not None and (type(size) is not int or size < 0):
                return None
            if git_sha is not None and (not isinstance(git_sha, str) or not valid_commit(git_sha)):
                return None
            seen.add(relpath)
            entries.append(FileEntry(name=name, path=relpath, is_directory=False, size=size, git_sha=git_sha))
        return tuple(entries)
    except (OSError, ValueError, TypeError, KeyError):
        return None


def write_tree_cache(path: Path, entries: tuple[FileEntry, ...]) -> bool:
    """原子写入有效清单；失败返回 False，不使下载失败。"""
    try:
        payload = _serialize(entries)
    except ValueError:
        return False
    temporary: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.', suffix='.tmp')
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        os.replace(temporary, path)
        temporary = None
        return True
    except OSError:
        return False
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
