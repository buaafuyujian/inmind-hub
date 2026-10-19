"""httpx AsyncClient 工厂：固定 User-Agent、显式超时、禁用隐式凭证（trust_env=False）。

trust_env=False 沿用 Label Studio 的安全约束：requests/httpx 不会从宿主机
.netrc / 环境变量代理设置自动附加凭证，避免凭证被隐式转发到外部 LFS 地址。
重定向默认禁止跟随（follow_redirects=False），传输层需要逐跳控制时显式处理。
"""

from __future__ import annotations

from importlib import metadata

import httpx

from .config import HubConfig

try:
    __version__ = metadata.version('inmind-hub')
except metadata.PackageNotFoundError:  # 源码直跑、无安装元数据时兜底
    __version__ = '0.0.0'

DEFAULT_USER_AGENT = f'inmind-hub/{__version__}'


def create_async_client(config: HubConfig, *, user_agent: str | None = None) -> httpx.AsyncClient:
    """按 HubConfig 创建 AsyncClient。

    config 必须先经过 resolve() 填充（connect_timeout / read_timeout 为 None 时抛错）。
    调用方负责用 ``async with`` 管理生命周期。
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
    )
