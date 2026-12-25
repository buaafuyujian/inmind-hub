"""同一目标目录的跨进程下载锁。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from filelock import AsyncFileLock, Timeout

from ..errors import DownloadLockTimeout
from .manifest import METADATA_DIRECTORY


@asynccontextmanager
async def async_file_lock(path: Path, timeout: float) -> AsyncIterator[None]:
    """以非阻塞系统调用和异步等待保护一个本地锁路径。"""
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    lock = AsyncFileLock(
        path,
        timeout=timeout,
        thread_local=False,
        # 若在 executor 中执行，取消协程后线程仍可能晚些时候拿到锁而无人释放。
        run_in_executor=False,
    )
    try:
        await lock.acquire()
    except Timeout:
        raise DownloadLockTimeout from None
    try:
        yield
    finally:
        await lock.release()


@asynccontextmanager
async def directory_lock(root: Path, timeout: float) -> AsyncIterator[None]:
    """串行化同一目录的本地事务，锁等待超时不会泄露本地路径。"""
    async with async_file_lock(root.resolve() / METADATA_DIRECTORY / 'download.lock', timeout):
        yield
