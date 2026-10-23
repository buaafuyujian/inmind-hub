"""httpx AsyncClient 工厂：固定 User-Agent、显式超时、显式凭据（trust_env=False）、不重定向。

trust_env=False 来自 Label Studio 的安全约定：requests/httpx 默认会读取
.netrc / 环境代理并自动携带凭据，凭据以明文形式转移到外部 LFS 地址时
重写默认行为（follow_redirects=False），需要跳转时由调用方显式处理。
"""

from __future__ import annotations

import ssl
import threading
from collections.abc import Iterable
from importlib import metadata

import httpx

from .config import HubConfig
from .filters import HttpFilter, build_filter_chain

try:
    __version__ = metadata.version('inmind-hub')
except metadata.PackageNotFoundError:  # 源码直跑、未安装元数据时的回退
    __version__ = '0.0.0'

DEFAULT_USER_AGENT = f'inmind-hub/{__version__}'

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


def create_async_client(config: HubConfig, *, user_agent: str | None = None,
                        filters: Iterable[HttpFilter] = ()) -> httpx.AsyncClient:
    """按 HubConfig 创建 AsyncClient。

    config 需先经 resolve()（connect_timeout / read_timeout 为 None 时抛错）。
    调用方负责用 ``async with`` 或 aclose() 关闭客户端。

    filters 为调用方追加的自定义过滤器（实现 HttpFilter 协议，观察型：
    日志/指标），与内建脱敏日志 filter（config.http_log 开启时）组成
    有序链，内建在前。
    """
    if config.connect_timeout is None or config.read_timeout is None:
        raise ValueError('config 需先 resolve() 再创建客户端')
    timeout = httpx.Timeout(
        connect=config.connect_timeout,
        read=config.read_timeout,
        write=config.read_timeout,
        pool=config.connect_timeout,
    )
    headers = {'User-Agent': user_agent or DEFAULT_USER_AGENT}
    return httpx.AsyncClient(
        timeout=timeout,
        headers=headers,
        trust_env=False,
        follow_redirects=False,
        verify=shared_ssl_context(),
        event_hooks=build_filter_chain(bool(config.http_log), filters).async_event_hooks(),
    )


def create_sync_client(config: HubConfig, *, user_agent: str | None = None,
                       filters: Iterable[HttpFilter] = ()) -> httpx.Client:
    """按 HubConfig 创建同步 Client（与 create_async_client 同一组约定）。

    供同步组件使用（提交器的 REST 快照等）；调用方负责用 with 或 close() 关闭。
    filters 语义同 create_async_client（同步钩子版本）。
    """
    if config.connect_timeout is None or config.read_timeout is None:
        raise ValueError('config 需先 resolve() 再创建客户端')
    timeout = httpx.Timeout(
        connect=config.connect_timeout,
        read=config.read_timeout,
        write=config.read_timeout,
        pool=config.connect_timeout,
    )
    headers = {'User-Agent': user_agent or DEFAULT_USER_AGENT}
    return httpx.Client(
        timeout=timeout,
        headers=headers,
        trust_env=False,
        follow_redirects=False,
        verify=shared_ssl_context(),
        event_hooks=build_filter_chain(bool(config.http_log), filters).sync_event_hooks(),
    )
