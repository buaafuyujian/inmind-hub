"""客户端工作池：N 个长驻 httpx.AsyncClient 的检出/归还。

C10 文件级并发的基础设施。为什么不能用单一共享客户端：

- transfer.stream_file_to_disk 每跳结束会清空客户端 cookie jar，
  两个并发传输共用同一客户端会互相清掉对方刚收到的 Cookie；
- 每个文件新建客户端又会把 TLS 握手/连接池预热成本乘以文件数。

池化是两者的折中：``max_workers`` 个客户端长驻，协程检出后独占使用、
用完归还。队列空时检出自然阻塞，因此池本身就是并发限流器——
同时处于"检出态"的客户端数恒 ≤ 池大小，无需额外信号量。

生命周期：池随 download() 创建、随 download() 结束（含异常路径）关闭；
Downloader 自身的 ``self._client`` 不参与池，仍作为单文件委托方法的
默认客户端（兼容既有契约测试的 stub 方式）。
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from ..config import HubConfig
from ..http import create_async_client


class ClientPool:
    """长驻 AsyncClient 池；checkout() 是唯一的取还入口。"""

    def __init__(self, config: HubConfig, size: int) -> None:
        if size < 1:
            raise ValueError('ClientPool size 必须 ≥ 1')
        # set 记录全部客户端用于 aclose；queue 记录空闲可检出的。
        self._clients: set[httpx.AsyncClient] = set()
        self._idle: asyncio.Queue[httpx.AsyncClient] = asyncio.Queue()
        for _ in range(size):
            client = create_async_client(config)
            self._clients.add(client)
            self._idle.put_nowait(client)

    @asynccontextmanager
    async def checkout(self) -> AsyncIterator[httpx.AsyncClient]:
        """检出池中一个客户端，块结束后归还。

        队列为空时阻塞等待归还——池大小即并发上限。归还一定发生在
        finally 中，下载失败/取消也不会泄漏检出态。
        """
        client = await self._idle.get()
        try:
            yield client
        finally:
            self._idle.put_nowait(client)

    async def aclose(self) -> None:
        """关闭池内全部客户端；调用前应确保没有未归还的检出。"""
        for client in self._clients:
            await client.aclose()
