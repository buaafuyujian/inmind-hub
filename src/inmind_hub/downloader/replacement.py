"""单个已验证下载文件的最终替换。

正常路径直接原子替换；失败时可在有限预算内等待并重试同一个 os.replace。预算耗尽后，
只有目标已存在且最终报 OSError 时，才把旧目标改名为备份、放入新文件，失败则尝试恢复
旧目标。回退用于兼容拒绝覆盖已有条目的挂载点，不是多文件发布事务，也不能消除“旧目标
已移为备份、新目标尚未放好”之间硬退出窗口。

重试口径参考 pip：直接 os.replace、捕获 Exception、总预算含调用耗时，最终异常原样上抛。
异步路径只用异步等待，取消（BaseException）不会被捕获。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from .cleanup import is_link_entry, remove_local_path

logger = logging.getLogger(__name__)
_REPLACE_RETRY_INTERVAL = 0.25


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


def _retry_delay(deadline: float, clock: Callable[[], float]) -> float | None:
    """返回下一次尝试前的等待时间；预算已耗尽时返回 None。"""
    remaining = deadline - clock()
    if remaining <= 0:
        return None
    return min(_REPLACE_RETRY_INTERVAL, remaining)


def _replace_primary(
    source: Path,
    destination: Path,
    *,
    retry_timeout: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    deadline = clock() + retry_timeout
    while True:
        try:
            os.replace(source, destination)
            return
        except Exception:
            delay = _retry_delay(deadline, clock)
            if delay is None:
                raise
            sleep(delay)


async def _replace_primary_async(
    source: Path,
    destination: Path,
    *,
    retry_timeout: float,
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    deadline = clock() + retry_timeout
    while True:
        try:
            os.replace(source, destination)
            return
        except Exception:
            delay = _retry_delay(deadline, clock)
            if delay is None:
                raise
            await sleep(delay)


def replace_downloaded(
    source: Path,
    destination: Path,
    *,
    retry_timeout: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """把调用方已校验的单文件临时产物发布到目标位置。

    source 与 destination 应位于同一目录；正常情况只调用一次 ``os.replace``。失败时在
    ``retry_timeout`` 秒的总预算内按固定短间隔重试该调用，耗尽后原样抛出最后一次异常。
    本函数同步等待，供已经在工作线程中的调用方使用；事件循环内应使用异步版本。
    目标是不存在的路径或普通目录时，不把直接替换失败改写成备份切换。
    """
    try:
        _replace_primary(
            source,
            destination,
            retry_timeout=retry_timeout,
            clock=clock,
            sleep=sleep,
        )
        return
    except OSError:
        if not _has_replaceable_target(destination):
            raise
    _replace_with_backup(source, destination)


async def replace_downloaded_async(
    source: Path,
    destination: Path,
    *,
    retry_timeout: float = 0.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """异步下载路径的最终替换；重试策略与同步版本相同，等待让出事件循环。"""
    try:
        await _replace_primary_async(
            source,
            destination,
            retry_timeout=retry_timeout,
            clock=clock,
            sleep=sleep,
        )
        return
    except OSError:
        if not _has_replaceable_target(destination):
            raise
    _replace_with_backup(source, destination)
