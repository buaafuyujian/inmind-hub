"""SDK 内置 hosts：只替换 TCP 连接地址，保留 URL、Host 与 TLS 域名。"""

from __future__ import annotations

import ssl
from collections.abc import Mapping
from ipaddress import ip_address
from typing import Any

import httpcore
import httpx
import urllib3
from httpcore._backends.anyio import AnyIOBackend
from httpcore._backends.sync import SyncBackend
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool


def parse_hosts(value: object) -> dict[str, str]:
    """解析 ``{域名: IP}`` 或环境变量 ``域名=IP,...``，并规范化域名。"""
    if value is None:
        return {}
    if isinstance(value, str):
        items = []
        for entry in value.split(','):
            if not entry.strip():
                continue
            host, separator, address = entry.partition('=')
            if not separator:
                raise ValueError('hosts 环境变量必须使用 域名=IP,... 格式')
            items.append((host, address))
    elif isinstance(value, Mapping):
        items = list(value.items())
    else:
        raise ValueError('hosts 必须是域名到 IP 的映射')

    result: dict[str, str] = {}
    for host, address in items:
        if not isinstance(host, str) or not isinstance(address, str):
            raise ValueError('hosts 的域名和 IP 都必须是字符串')
        host = host.strip().lower().rstrip('.')
        address = address.strip()
        if not host or any(char.isspace() for char in host) or any(char in host for char in '/:@[]'):
            raise ValueError(f'hosts 包含无效域名: {host!r}')
        try:
            ip_address(address)
        except ValueError:
            raise ValueError(f'hosts 中 {host!r} 的目标不是有效 IP: {address!r}') from None
        result[host] = address
    return result


def _target(hosts: Mapping[str, str], host: str) -> str:
    return hosts.get(host.lower().rstrip('.'), host)


class _AsyncHostsBackend(AnyIOBackend):
    def __init__(self, hosts: Mapping[str, str]):
        self._hosts = hosts

    async def connect_tcp(self, host: str, port: int, *args: Any, **kwargs: Any):
        return await super().connect_tcp(_target(self._hosts, host), port, *args, **kwargs)


class _SyncHostsBackend(SyncBackend):
    def __init__(self, hosts: Mapping[str, str]):
        self._hosts = hosts

    def connect_tcp(self, host: str, port: int, *args: Any, **kwargs: Any):
        return super().connect_tcp(_target(self._hosts, host), port, *args, **kwargs)


class HostsAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """异步 HTTP 连接拦截器；连接池仍按原域名隔离，TLS SNI 不变。"""

    def __init__(self, hosts: Mapping[str, str], verify: ssl.SSLContext):
        super().__init__(verify=verify, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=verify,
            network_backend=_AsyncHostsBackend(hosts),
        )


class HostsHTTPTransport(httpx.HTTPTransport):
    """同步 HTTP 连接拦截器；语义与 HostsAsyncHTTPTransport 相同。"""

    def __init__(self, hosts: Mapping[str, str], verify: ssl.SSLContext):
        super().__init__(verify=verify, trust_env=False)
        self._pool = httpcore.ConnectionPool(
            ssl_context=verify,
            network_backend=_SyncHostsBackend(hosts),
        )


class _HostsHTTPConnection(HTTPConnection):
    def __init__(self, *args: Any, host_map: Mapping[str, str], **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._host_map = host_map

    def _new_conn(self):
        original_host = self._dns_host
        self._dns_host = _target(self._host_map, original_host)
        try:
            return super()._new_conn()
        finally:
            self._dns_host = original_host


class _HostsHTTPSConnection(HTTPSConnection):
    def __init__(self, *args: Any, host_map: Mapping[str, str], **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._host_map = host_map

    def _new_conn(self):
        original_host = self._dns_host
        self._dns_host = _target(self._host_map, original_host)
        try:
            return super()._new_conn()
        finally:
            self._dns_host = original_host


class _HostsHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _HostsHTTPConnection


class _HostsHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _HostsHTTPSConnection


class HostsPoolManager(urllib3.PoolManager):
    """Git/urllib3 连接拦截器；原 host 继续用于 Host、SNI 和证书校验。"""

    def __init__(self, hosts: Mapping[str, str], **kwargs: Any):
        self._hosts = hosts
        super().__init__(**kwargs)
        self.pool_classes_by_scheme = {
            'http': _HostsHTTPConnectionPool,
            'https': _HostsHTTPSConnectionPool,
        }

    def _new_pool(self, scheme: str, host: str, port: int, request_context: dict[str, Any] | None = None):
        pool = super()._new_pool(scheme, host, port, request_context)
        pool.conn_kw['host_map'] = self._hosts
        return pool
