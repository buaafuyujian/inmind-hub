"""把不可信的仓库相对路径映射为当前平台上的安全本地产物路径。"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

from ..paths import valid_relative_path

_WINDOWS_RESERVED = re.compile(r'^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)', re.IGNORECASE)
_WINDOWS_FORBIDDEN = frozenset('<>:"|?*')


def _validate_segment(segment: str, path: str) -> None:
    if os.name != 'nt':
        return
    if segment.endswith((' ', '.')) or any(char in _WINDOWS_FORBIDDEN for char in segment):
        raise ValueError(f'仓库路径包含 Windows 不支持的文件名: {path!r}')
    if _WINDOWS_RESERVED.match(segment):
        raise ValueError(f'仓库路径包含 Windows 保留文件名: {path!r}')


def relative_destination(root: Path, path: str) -> Path:
    """按已校验的仓库相对路径拼接本地位置，不解析目标位置已有链接。"""
    if not valid_relative_path(path):
        raise ValueError(f'仓库相对路径不合法: {path!r}')
    parts = path.split('/')
    for part in parts:
        _validate_segment(part, path)
    return root.joinpath(*parts)


def destination_for(root: Path, path: str) -> Path:
    """将 POSIX 风格仓库路径安全地放到 root 下，不允许逃逸目标目录。"""
    destination = relative_destination(root, path)
    # valid_relative_path 已排除 ..；resolve 再拦截目标目录内既有符号链接逃逸。
    if not destination.resolve(strict=False).is_relative_to(root.resolve()):
        raise ValueError(f'仓库路径会逃逸下载目录: {path!r}')
    return destination


def plan_relative_paths(paths: Iterable[str]) -> None:
    """仅按仓库路径检查重复、文件/目录冲突和平台文件名限制。"""
    seen: dict[tuple[str, ...], str] = {}
    files: set[tuple[str, ...]] = set()
    directories: set[tuple[str, ...]] = set()
    for path in paths:
        relative_destination(Path('.'), path)
        original_parts = tuple(path.split('/'))
        parts = tuple(part.casefold() for part in original_parts) if os.name == 'nt' else original_parts
        if parts in seen:
            raise ValueError(f'下载文件清单存在本地路径冲突: {seen[parts]!r} 与 {path!r}')
        seen[parts] = path
        if any(parts[:index] in files for index in range(1, len(parts))) or parts in directories:
            raise ValueError(f'下载文件清单存在文件/目录冲突: {path!r}')
        files.add(parts)
        directories.update(parts[:index] for index in range(1, len(parts)))
    for file_parts in files:
        if file_parts in directories:
            raise ValueError(f'下载文件清单存在文件/目录冲突: {seen[file_parts]!r}')


def plan_destinations(root: Path, paths: Iterable[str]) -> None:
    """在任何网络写入前检查重复、文件/目录冲突和平台文件名冲突。"""
    entries = list(paths)
    for path in entries:
        destination = destination_for(root, path)
        if destination.exists() and destination.is_dir():
            raise ValueError(f'下载文件目标是既有目录: {path!r}')
    plan_relative_paths(entries)
