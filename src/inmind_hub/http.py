"""httpx AsyncClient 工厂：固定 User-Agent、显式超时、显式凭据（trust_env=False）、不重定向。

trust_env=False 来自 Label Studio 的安全约定：requests/httpx 默认会读取
.netrc / 环境代理并自动携带凭据，凭据以明文形式转移到外部 LFS 地址时
重写默认行为（follow_redirects=False），需要跳转时由调用方显式处理。

verify 显式落在 transport 上（而非 client 参数）：transport 由工厂始终
显式构造，有中间件链时再经 wrap_*_transport 包装一层（见 middlewares.py）。
"""

from __future__ import annotations

import ssl
import threading
from collections.abc import Iterable
from importlib import metadata
from typing import NoReturn

import httpx

from .config import HubConfig
from .errors import RepositoryAuthenticationError, RepositoryError, RepositoryPermissionDenied
from .filters import HttpFilter, build_filter_chain
from .hosts import HostsAsyncHTTPTransport, HostsHTTPTransport
from .middlewares import (
    AsyncHttpMiddleware,
    SyncHttpMiddleware,
    build_async_middleware_chain,
    build_sync_middleware_chain,
    wrap_async_transport,
    wrap_sync_transport,
)
from .retry import parse_retry_after

try:
    __version__ = metadata.version('inmind-hub')
except metadata.PackageNotFoundError:  # 源码直跑、未安装元数据时的回退
    __version__ = '0.0.0'

# 默认 UA 必须带 git/ 前缀：InMind 网关按 UA 分流，纯 inmind-hub/x.y.z 会被
# 路由到前端 SPA（200 + text/html）而不是 Gitea 后端（C18 实测 inmind-ai.com
# 复现：REST 元数据与 git smart HTTP 全部拿到 HTML）。与 raw_user_agent /
# lfs_user_agent 的同款约定对齐。
DEFAULT_USER_AGENT = f'git/2.40.0 (inmind-hub/{__version__})'


def raise_for_unexpected_status(
    response: httpx.Response,
    error_type: type[RepositoryError],
    *,
    message: str | None = None,
    path: str | None = None,
    not_found: type[RepositoryError] | None = None,
) -> NoReturn:
    """将调用方判定为非预期的 HTTP 状态统一映射为安全的业务异常。"""
    if response.status_code == 401:
        raise RepositoryAuthenticationError(path=path)
    if response.status_code == 403:
        raise RepositoryPermissionDenied(path=path)
    if response.status_code == 404 and not_found is not None:
        # Gitea 可能用 404 隐藏无权访问的资源，不据此断言资源一定不存在。
        raise not_found()
    error = error_type(message, path=path, status_code=response.status_code)
    retry_after = parse_retry_after(response.headers.get('Retry-After'))
    if retry_after is not None:
        error.retry_after = retry_after
    raise error


# 进程级共享的默认 SSL 上下文。httpx 会为每个 AsyncClient 新建
# ssl.create_default_context()，其中加载系统 CA 证书库在 Windows 上实测
# 约 300ms/次（C10 并发客户端池会让下载启动开销随 max_workers 线性膨胀），
# 而 SSL 上下文构造完成后只读、线程安全，官方同样推荐跨客户端复用，
# 因此这里懒加载一份共享实例传给所有客户端。
_ssl_context: ssl.SSLContext | None = None
_ssl_context_lock = threading.Lock()


def shared_ssl_context() -> ssl.SSLContext:
    """返回进程级共享的默认 SSL 上下文（懒加载、线程安全）。"""
    global _ssl_context
    if _ssl_context is None:
        with _ssl_context_lock:
            if _ssl_context is None:
                _ssl_context = ssl.create_default_context()
    return _ssl_context


def _make_timeout(config: HubConfig) -> httpx.Timeout:
    if config.connect_timeout is None or config.read_timeout is None:
        raise ValueError('config 需先 resolve() 再创建客户端')
    return httpx.Timeout(
        connect=config.connect_timeout,
        read=config.read_timeout,
        write=config.read_timeout,
        pool=config.connect_timeout,
    )


def create_async_client(
    config: HubConfig,
    *,
    user_agent: str | None = None,
    filters: Iterable[HttpFilter] = (),
    middlewares: Iterable[AsyncHttpMiddleware] = (),
) -> httpx.AsyncClient:
    """按 HubConfig 创建 AsyncClient。

    config 需先经 resolve()（connect_timeout / read_timeout 为 None 时抛错）。
    调用方负责用 ``async with`` 或 aclose() 关闭客户端。

    filters 为调用方追加的观察型过滤器（HttpFilter 协议：日志/指标），
    middlewares 为调用方追加的改写型中间件（AsyncHttpMiddleware 协议：
    改写/短路/兜底），分别与内建实现（config.http_log 开启时注入）组成
    有序链，内建在前。中间件有改写权，只注入受信任代码。
    """
    timeout = _make_timeout(config)
    headers = {'User-Agent': user_agent or DEFAULT_USER_AGENT}
    ssl_context = shared_ssl_context()
    base_transport = (
        HostsAsyncHTTPTransport(config.hosts or {}, ssl_context)
        if config.hosts
        else httpx.AsyncHTTPTransport(verify=ssl_context, trust_env=False)
    )
    transport = wrap_async_transport(
        base_transport,
        build_async_middleware_chain(bool(config.http_log), middlewares),
    )
    return httpx.AsyncClient(
        timeout=timeout,
        headers=headers,
        trust_env=False,
        follow_redirects=False,
        transport=transport,
        event_hooks=build_filter_chain(bool(config.http_log), filters).async_event_hooks(),
    )


def create_sync_client(
    config: HubConfig,
    *,
    user_agent: str | None = None,
    filters: Iterable[HttpFilter] = (),
    middlewares: Iterable[SyncHttpMiddleware] = (),
) -> httpx.Client:
    """按 HubConfig 创建同步 Client（与 create_async_client 同一组约定）。

    供同步组件使用（提交器的 REST 快照等）；调用方负责用 with 或 close() 关闭。
    filters / middlewares 语义同 create_async_client（同步协议版本）。
    """
    timeout = _make_timeout(config)
    headers = {'User-Agent': user_agent or DEFAULT_USER_AGENT}
    ssl_context = shared_ssl_context()
    base_transport = (
        HostsHTTPTransport(config.hosts or {}, ssl_context)
        if config.hosts
        else httpx.HTTPTransport(verify=ssl_context, trust_env=False)
    )
    transport = wrap_sync_transport(
        base_transport,
        build_sync_middleware_chain(bool(config.http_log), middlewares),
    )
    return httpx.Client(
        timeout=timeout,
        headers=headers,
        trust_env=False,
        follow_redirects=False,
        transport=transport,
        event_hooks=build_filter_chain(bool(config.http_log), filters).sync_event_hooks(),
    )
