"""HTTP transport 中间件层（改写型）：中间件协议 + 包装 transport + 内建异常日志。

与 filters.py 的分工：filter 是观察型一级（日志/指标，挂在 event_hooks，
不改写、看不到传输异常）；本层是改写型一级，包装在 transport 之外，
可以改写请求/响应、短路、兜底——也因此能看到 event_hooks 看不到的
传输层异常（连接失败、超时），内建 RedactedErrorLogger 补的就是这块
盲区（挂在 ``config.http_log`` 开关下）。

协议形态与 filters.py 一致（runtime_checkable Protocol，结构化匹配），
但因 httpx 异步/同步 transport 是两套接口，协议也分
``AsyncHttpMiddleware`` / ``SyncHttpMiddleware`` 两个，签名仅差 async。

信任约束（与 filter 的关键差异）：中间件拿到改写权——可以改 URL、
换 body、吞掉响应。只注入受信任的代码；脱敏不变量（查询串不落日志、
异常 message 不直接落日志）由中间件各自负责，内建实现的契约测试
覆盖本包的这部分。

设计边界（当前不做、候选已识别）：重试/重定向策略不下沉为中间件——
控制面幂等重试在各子包重试辅助里，transfer 层的断点续传有安全不变量
（范围校验），双重重试会互相踩踏。将来若要下沉，需先把不变量收拢到
单一owner。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Protocol, runtime_checkable

import httpx

from .filters import redact_url

logger = logging.getLogger(__name__)

AsyncCallNext = Callable[[httpx.Request], Awaitable[httpx.Response]]
SyncCallNext = Callable[[httpx.Request], httpx.Response]


@runtime_checkable
class AsyncHttpMiddleware(Protocol):
    """异步改写型中间件契约：包围 transport 调用，可改写/短路/兜底。

    实现约束：

    - 必须调 ``call_next(request)`` 取得下游响应（除非有意短路）；
    - 改写请求时保留原请求的 extensions（event_hooks 的计时状态在里
      面），最稳妥的做法是就地改 headers/url 而非重建 Request；
    - 抛出异常会中断请求——观察型中间件必须兜住内部错误再放行。
    """

    async def handle(self, request: httpx.Request, call_next: AsyncCallNext) -> httpx.Response:
        """处理请求：调用 call_next 放行，或直接返回响应短路。"""
        ...


@runtime_checkable
class SyncHttpMiddleware(Protocol):
    """同步改写型中间件契约（AsyncHttpMiddleware 的同步版本）。"""

    def handle(self, request: httpx.Request, call_next: SyncCallNext) -> httpx.Response:
        """处理请求：调用 call_next 放行，或直接返回响应短路。"""
        ...


class AsyncRedactedErrorLogger:
    """内建传输异常日志（AsyncHttpMiddleware 实现）：类型名 + 脱敏 URL + 耗时。

    安全约定：异常 message 可能含原始 URL（httpx ConnectError 会带上），
    绝不直接落日志，只记异常类型名。``except Exception`` 不含
    CancelledError（3.8+ 起继承 BaseException），取消语义不被吞掉。
    """

    def __init__(self, log: logging.Logger | None = None) -> None:
        self._log = log if log is not None else logger

    async def handle(self, request: httpx.Request, call_next: AsyncCallNext) -> httpx.Response:
        start = time.monotonic()
        try:
            return await call_next(request)
        except Exception as exc:
            elapsed = (time.monotonic() - start) * 1000
            self._log.debug(
                'HTTP error: %s %s -> %s (%.1f ms)',
                request.method,
                redact_url(request.url),
                type(exc).__name__,
                elapsed,
            )
            raise


class SyncRedactedErrorLogger:
    """内建传输异常日志的同步版本（SyncHttpMiddleware 实现，约定同异步版）。"""

    def __init__(self, log: logging.Logger | None = None) -> None:
        self._log = log if log is not None else logger

    def handle(self, request: httpx.Request, call_next: SyncCallNext) -> httpx.Response:
        start = time.monotonic()
        try:
            return call_next(request)
        except Exception as exc:
            elapsed = (time.monotonic() - start) * 1000
            self._log.debug(
                'HTTP error: %s %s -> %s (%.1f ms)',
                request.method,
                redact_url(request.url),
                type(exc).__name__,
                elapsed,
            )
            raise


class _AsyncMiddlewareTransport(httpx.AsyncBaseTransport):
    """把中间件链折叠为单个 AsyncBaseTransport（洋葱模型，注册序由外到内）。"""

    def __init__(self, inner: httpx.AsyncBaseTransport, middlewares: Iterable[AsyncHttpMiddleware]) -> None:
        self._inner = inner
        self._middlewares = tuple(middlewares)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        async def step(index: int, req: httpx.Request) -> httpx.Response:
            if index == len(self._middlewares):
                return await self._inner.handle_async_request(req)
            return await self._middlewares[index].handle(req, lambda r: step(index + 1, r))

        return await step(0, request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class _SyncMiddlewareTransport(httpx.BaseTransport):
    """_AsyncMiddlewareTransport 的同步版本。"""

    def __init__(self, inner: httpx.BaseTransport, middlewares: Iterable[SyncHttpMiddleware]) -> None:
        self._inner = inner
        self._middlewares = tuple(middlewares)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        def step(index: int, req: httpx.Request) -> httpx.Response:
            if index == len(self._middlewares):
                return self._inner.handle_request(req)
            return self._middlewares[index].handle(req, lambda r: step(index + 1, r))

        return step(0, request)

    def close(self) -> None:
        self._inner.close()


def wrap_async_transport(
    inner: httpx.AsyncBaseTransport, middlewares: Iterable[AsyncHttpMiddleware]
) -> httpx.AsyncBaseTransport:
    """有链则包装，空链原样返回（零开销）。"""
    middlewares = tuple(middlewares)
    if not middlewares:
        return inner
    return _AsyncMiddlewareTransport(inner, middlewares)


def wrap_sync_transport(inner: httpx.BaseTransport, middlewares: Iterable[SyncHttpMiddleware]) -> httpx.BaseTransport:
    """有链则包装，空链原样返回（零开销）。"""
    middlewares = tuple(middlewares)
    if not middlewares:
        return inner
    return _SyncMiddlewareTransport(inner, middlewares)


def build_async_middleware_chain(
    http_log_enabled: bool, extra: Iterable[AsyncHttpMiddleware] = ()
) -> tuple[AsyncHttpMiddleware, ...]:
    """组装最终链：内建系统中间件在前（最外层），调用方中间件在后。"""
    chain: list[AsyncHttpMiddleware] = []
    if http_log_enabled:
        chain.append(AsyncRedactedErrorLogger())
    chain.extend(extra)
    return tuple(chain)


def build_sync_middleware_chain(
    http_log_enabled: bool, extra: Iterable[SyncHttpMiddleware] = ()
) -> tuple[SyncHttpMiddleware, ...]:
    """组装最终链的同步版本。"""
    chain: list[SyncHttpMiddleware] = []
    if http_log_enabled:
        chain.append(SyncRedactedErrorLogger())
    chain.extend(extra)
    return tuple(chain)
