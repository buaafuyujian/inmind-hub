"""LFS oid 并发去重表：同一 oid 只下载一次，其余 entry 等待并复用产物。

C10 文件级并发下，多个 entry 的 pointer 可能同时指向同一 oid。若各自
独立下载，实体流量翻倍且落两份文件；若简单加锁串行化，又退化为隐藏
的串行下载。本模块提供第三个方案：

- 第一个到达的协程成为 owner，唯一负责 batch 申请 + 实体下载；
- 其余协程成为 waiter，挂在 asyncio.Event 上等待 owner 的结果；
- owner 成功：waiter 复用产物路径（本地 pointer 占位文件删除），
  并各自上报 file_skip（与串行版语义一致：重复对象零流量）；
- owner 失败：注销登记并唤醒全部 waiter——waiter 拿到同一异常向上抛，
  后续新到的 entry 可重新成为 owner 重试（不缓存失败）。

所有跨协程状态都在锁内维护；Event/结果一经发布不再修改（单写者）。
"""

from __future__ import annotations

import asyncio
from pathlib import Path


class _PendingLfs:
    """单个 oid 的共享等待点；owner 单写，waiter 读后即走。"""

    def __init__(self) -> None:
        self.event = asyncio.Event()
        # owner 成功时写入 (产物路径, 声明大小)；失败时写入 error（result 保持 None）。
        self.result: tuple[Path, int] | None = None
        self.error: BaseException | None = None


class OidRegistry:
    """并发去重登记处；随一次 download() 创建，生命周期与该次下载相同。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pending: dict[str, _PendingLfs] = {}

    async def start_or_wait(self, oid: str) -> tuple[bool, _PendingLfs]:
        """登记 oid 并返回 (是否 owner, 共享等待点)。

        首个登记者成为 owner（返回 is_owner=True）；之后到达的同一 oid
        返回已有等待点（is_owner=False），调用方应 await pending.event。
        """
        async with self._lock:
            pending = self._pending.get(oid)
            if pending is None:
                pending = _PendingLfs()
                self._pending[oid] = pending
                return True, pending
            return False, pending

    async def release(self, oid: str) -> None:
        """owner 失败路径：注销登记，让后续 entry 可以重新成为 owner。"""
        async with self._lock:
            self._pending.pop(oid, None)
