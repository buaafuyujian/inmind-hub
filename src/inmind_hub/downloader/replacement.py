"""单个已验证下载文件的最终替换。

正常路径直接原子替换；只有目标已存在且直接替换报 OSError 时，才把旧目标改名为备份、
放入新文件，失败则尝试恢复旧目标。回退用于兼容拒绝覆盖已有条目的挂载点，不是多文件
发布事务，也不能消除“旧目标已移为备份、新目标尚未放好”之间硬退出的窗口。
"""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from pathlib import Path

from .cleanup import is_link_entry, remove_local_path

logger = logging.getLogger(__name__)


def _copy_no_matter_what(source: str, destination: str) -> str:
    """复制内容；目标不支持复制元数据时退回只复制文件内容。"""
    try:
        return shutil.copy2(source, destination)
    except OSError:
        return shutil.copyfile(source, destination)


def _move_file(source: Path, destination: Path) -> None:
    shutil.move(str(source), str(destination), copy_function=_copy_no_matter_what)


def _sibling(destination: Path, marker: str) -> Path:
    return destination.with_name(f'.{destination.name}.{uuid.uuid4().hex[:12]}.{marker}')


def _discard_quietly(path: Path, message: str) -> None:
    try:
        remove_local_path(path)
    except OSError:
        # 清理旧备份或暂存副本失败不改变已完成的发布结果，也不输出本地路径。
        logger.warning('%s', message)


def _has_replaceable_target(destination: Path) -> bool:
    """只有已有文件或链接入口才走备份切换；目录仍由原始 OSError 拒绝。"""
    return os.path.lexists(destination) and (is_link_entry(destination) or not destination.is_dir())


def _replace_with_backup(source: Path, destination: Path) -> None:
    staged = _sibling(destination, 'new')
    backup = _sibling(destination, 'old')
    backup_holds_old = False
    cleanup_backup = False
    try:
        _move_file(source, staged)
        os.rename(destination, backup)
        backup_holds_old = True
        try:
            _move_file(staged, destination)
        except OSError as move_error:
            try:
                if os.path.lexists(destination):
                    remove_local_path(destination)
                os.rename(backup, destination)
            except OSError as restore_error:
                raise OSError('替换下载文件失败，且无法恢复原文件') from restore_error
            backup_holds_old = False
            raise move_error
        cleanup_backup = True
    finally:
        _discard_quietly(staged, '下载文件替换的暂存新文件清理失败')
        if backup_holds_old and cleanup_backup:
            _discard_quietly(backup, '下载文件替换后的旧文件备份清理失败')


def replace_downloaded(source: Path, destination: Path) -> None:
    """把调用方已校验的单文件临时产物发布到目标位置。

    source 与 destination 应位于同一目录；正常情况下只有一次 ``os.replace``。
    目标是不存在的路径或普通目录时，不把直接替换失败改写成备份切换。
    """
    try:
        os.replace(source, destination)
        return
    except OSError:
        if not _has_replaceable_target(destination):
            raise
    _replace_with_backup(source, destination)
