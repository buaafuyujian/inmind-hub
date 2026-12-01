"""同一目标目录的跨进程下载锁。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from filelock import AsyncFileLock, Timeout

from ..errors import DownloadLockTimeout


@asynccontextmanager
async def directory_lock(root: Path, timeout: float) -> AsyncIterator[None]:
    """串行化同一目录的本地事务，锁等待超时不会泄露本地路径。"""
    lock_path = root.resolve() / '.inmind_hub' / 'download.lock'
    await asyncio.to_thread(lock_path.parent.mkdir, parents=True, exist_ok=True)
    lock = AsyncFileLock(
        lock_path,
        timeout=timeout,
        thread_local=False,
        # 单次系统调用均为非阻塞；若在 executor 中执行，取消协程后线程仍可能
        # 晚些时候拿到锁而无人释放。等待统一由 acquire() 内的异步 sleep 完成。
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
