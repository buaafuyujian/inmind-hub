"""HTTP 过滤链（观察型）：过滤器接口 + 有序链 + 内建脱敏日志实现。

与 WebClient 的 ExchangeFilterFunction 对齐的思路：请求/响应在进出传输层
前经过一条有序过滤器链。本层是观察型一级（日志、指标），不改写请求；
改写/短路/重试的场景归后续的 transport 中间件层（设计结论：幂等控制面
重试下沉，断点续传留在 transfer 层）。

契约风格与 providers/base.py、committer/base.py 一致：``HttpFilter`` 为
runtime_checkable Protocol，实现结构化匹配即可，无需显式继承。

调用方经客户端工厂的 ``filters`` 参数追加自定义过滤器，与内建 filter
（``config.http_log`` 开启时注入 RedactedLoggingFilter）组成有序链，
内建在前、先执行。

安全约定（与 errors.py 同源，契约测试直接覆盖）：

- URL 只记录 scheme://host/path：查询串整体替换为 ``?***``（LFS 签名
  URL 的临时凭证在查询串里），userinfo 与 fragment 同样不落日志；
- 不记录任何请求/响应头（Authorization、Cookie、LFS 授权头不出现）；
- 传输层异常（连接失败、超时）不会触发 event_hooks，本层不做错误日志。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from typing import Protocol, runtime_checkable

import httpx

logger = logging.getLogger(__name__)

# 请求开始时间挂在 request.extensions 上，on_response 据此算耗时。
# extensions 是 httpx 官方提供的随请求传递的扩展字典，响应对象经
# response.request 可回读到同一份。
_START_EXT = 'inmind_hub.start_monotonic'

EventHooks = dict[str, list[Callable]]


@runtime_checkable
class HttpFilter(Protocol):
    """观察型 HTTP 过滤器契约。

    方法为同步实现：过滤器只准做快速、非阻塞的观察动作（日志、指标、
    计数）。异步客户端使用时由 FilterChain 包一层 async 适配，过滤器
    自身不需要 async def。需要 async I/O 的横切逻辑不属于本层。

    实现约束：

    - 不得改写请求/响应（观察语义）；不得读取响应 body（流式响应的
      body 尚未消费，读取会破坏下游传输）；
    - 抛出异常会中断整个请求——实现必须兜住内部错误。
    """

    def on_request(self, request: httpx.Request) -> None:
        """请求发出前调用；可经 request.extensions 传递状态给 on_response。"""
        ...

    def on_response(self, response: httpx.Response) -> None:
        """响应头到达后调用；经 response.request 回读请求上下文。"""
        ...


def redact_url(url: httpx.URL | str) -> str:
    """URL 脱敏：去掉 userinfo/查询串/fragment，只保留 scheme://host/path。

    有查询串时以 ``?***`` 占位，便于在日志里区分"裸 URL"与"签名 URL"。
    """
    url = httpx.URL(url)
    netloc = url.host or ''
    if url.port is not None:
        netloc = f'{netloc}:{url.port}'
    base = f'{url.scheme}://{netloc}{url.path}'
    return f'{base}?***' if url.query else base


class RedactedLoggingFilter:
    """内建脱敏日志 filter（HttpFilter 实现）：方法/脱敏 URL/状态码/耗时，DEBUG 级。

    传输层异常（连接失败、超时）不触发 event_hooks，本 filter 不做错误
    日志；该场景归后续的 transport 中间件。
    """

    def __init__(self, log: logging.Logger | None = None) -> None:
        self._log = log if log is not None else logger

    def on_request(self, request: httpx.Request) -> None:
        request.extensions[_START_EXT] = time.monotonic()
        self._log.debug('HTTP request: %s %s', request.method, redact_url(request.url))

    def on_response(self, response: httpx.Response) -> None:
        request = response.request
        start = request.extensions.get(_START_EXT)
        timing = '' if start is None else f' ({(time.monotonic() - start) * 1000:.1f} ms)'
        self._log.debug('HTTP response: %s %s -> %d%s',
                        request.method, redact_url(request.url), response.status_code, timing)


class FilterChain:
    """有序过滤器链：按注册顺序逐个调用，编译为 httpx event_hooks 供工厂注入。

    空链编译结果为 None（保持 httpx 默认，零开销）。
    """

    def __init__(self, filters: Iterable[HttpFilter] = ()) -> None:
        self._filters = tuple(filters)

    @property
    def filters(self) -> tuple[HttpFilter, ...]:
        return self._filters

    def async_event_hooks(self) -> EventHooks | None:
        """编译为异步客户端钩子（httpx 要求 async 客户端配 async 钩子）。"""
        if not self._filters:
            return None

        async def on_request(request: httpx.Request) -> None:
            for f in self._filters:
                f.on_request(request)

        async def on_response(response: httpx.Response) -> None:
            for f in self._filters:
                f.on_response(response)

        return {'request': [on_request], 'response': [on_response]}

    def sync_event_hooks(self) -> EventHooks | None:
        """编译为同步客户端钩子（committer 的 REST 快照等同步组件）。"""
        if not self._filters:
            return None

        def on_request(request: httpx.Request) -> None:
            for f in self._filters:
                f.on_request(request)

        def on_response(response: httpx.Response) -> None:
            for f in self._filters:
                f.on_response(response)

        return {'request': [on_request], 'response': [on_response]}


def build_filter_chain(http_log_enabled: bool,
                       extra_filters: Iterable[HttpFilter] = ()) -> FilterChain:
    """组装最终链：内建系统 filter 在前，调用方 filter 在后。"""
    chain: list[HttpFilter] = []
    if http_log_enabled:
        chain.append(RedactedLoggingFilter())
    chain.extend(extra_filters)
    return FilterChain(chain)
