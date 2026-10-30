"""Dulwich 智能 HTTP 传输工厂：显式认证与连接/读取超时。"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import urllib3
from dulwich.client import HttpGitClient

from .config import HubConfig
from .hosts import HostsPoolManager
from .http import DEFAULT_USER_AGENT


def create_git_transport(config: HubConfig, repo: str) -> tuple[Any, str]:
    """创建认证客户端；不读取本机 Git 配置，超时来自 HubConfig。"""
    if not config.base_url or config.connect_timeout is None or config.read_timeout is None:
        raise ValueError('config 需先 resolve() 再创建 Git 传输')
    url = f'{config.base_url.rstrip("/")}/{repo}'
    # Dulwich 声明为 float，但其 default_urllib3_manager 会原样交给 urllib3；
    # Timeout 对象可同时保留连接/读取配置，并沿用 Dulwich 的认证与代理路径。
    timeout: Any = urllib3.Timeout(connect=config.connect_timeout, read=config.read_timeout)
    pool_manager = (
        HostsPoolManager(config.hosts, timeout=timeout, headers={'User-Agent': DEFAULT_USER_AGENT})
        if config.hosts
        else None
    )
    client = HttpGitClient(
        url,
        pool_manager=pool_manager,
        username='inmind-hub',
        password=config.token or '',
        timeout=timeout,
    )
    return client, urlsplit(url).path
