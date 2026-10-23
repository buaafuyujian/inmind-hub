"""middlewares.py 中间件层契约：协议、链顺序（洋葱模型）、短路、异常日志脱敏、工厂接线。

安全不变量（与 filters.py 同源）：异常日志只含异常类型名 + 脱敏 URL，
异常 message（可能带原始查询串）不落日志。
"""

from __future__ import annotations

import logging

import httpx
import pytest

from inmind_hub.config import HubConfig
from inmind_hub.http import create_async_client, create_sync_client
from inmind_hub.middlewares import (
    AsyncHttpMiddleware,
    AsyncRedactedErrorLogger,
    SyncHttpMiddleware,
    SyncRedactedErrorLogger,
    build_async_middleware_chain,
    build_sync_middleware_chain,
    wrap_async_transport,
    wrap_sync_transport,
)

SECRET_QUERY = 'X-Amz-Signature=deadbeef&token=secret-token-123'


def _our_logs(caplog) -> str:
    """只取本模块 logger 的记录（werkzeug 访问日志会带原始查询串）。"""
    return '\n'.join(r.getMessage() for r in caplog.records if r.name == 'inmind_hub.middlewares')


class AsyncRecordingMiddleware:
    """测试用异步中间件：记录进出顺序（洋葱模型验证）。"""

    def __init__(self, name: str, calls: list[str]) -> None:
        self._name = name
        self._calls = calls

    async def handle(self, request, call_next):
        self._calls.append(f'{self._name}:in')
        response = await call_next(request)
        self._calls.append(f'{self._name}:out')
        return response


class SyncRecordingMiddleware:
    def __init__(self, name: str, calls: list[str]) -> None:
        self._name = name
        self._calls = calls

    def handle(self, request, call_next):
        self._calls.append(f'{self._name}:in')
        response = call_next(request)
        self._calls.append(f'{self._name}:out')
        return response


# --- 协议 ---


def test_builtin_middlewares_satisfy_protocols():
    assert isinstance(AsyncRedactedErrorLogger(), AsyncHttpMiddleware)
    assert isinstance(SyncRedactedErrorLogger(), SyncHttpMiddleware)


def test_incomplete_middleware_fails_protocol():
    class NoHandle:
        pass

    assert not isinstance(NoHandle(), AsyncHttpMiddleware)
    assert not isinstance(NoHandle(), SyncHttpMiddleware)


# --- 链语义（洋葱模型 + 短路），不依赖网络，用桩 transport ---


class _StubAsyncTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request)


class _StubSyncTransport(httpx.BaseTransport):
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request)


async def test_async_chain_onion_order():
    calls: list[str] = []
    transport = wrap_async_transport(
        _StubAsyncTransport(),
        [AsyncRecordingMiddleware('a', calls), AsyncRecordingMiddleware('b', calls)],
    )
    request = httpx.Request('GET', 'https://gitea.example.com/x')
    response = await transport.handle_async_request(request)
    assert response.status_code == 200
    assert calls == ['a:in', 'b:in', 'b:out', 'a:out']


def test_sync_chain_onion_order():
    calls: list[str] = []
    transport = wrap_sync_transport(
        _StubSyncTransport(),
        [SyncRecordingMiddleware('a', calls), SyncRecordingMiddleware('b', calls)],
    )
    request = httpx.Request('GET', 'https://gitea.example.com/x')
    response = transport.handle_request(request)
    assert response.status_code == 200
    assert calls == ['a:in', 'b:in', 'b:out', 'a:out']


class _AsyncShortCircuit:
    async def handle(self, request, call_next):
        return httpx.Response(599, request=request)


async def test_async_middleware_can_short_circuit():
    calls: list[str] = []
    transport = wrap_async_transport(
        _StubAsyncTransport(),
        [_AsyncShortCircuit(), AsyncRecordingMiddleware('never', calls)],
    )
    request = httpx.Request('GET', 'https://gitea.example.com/x')
    response = await transport.handle_async_request(request)
    assert response.status_code == 599
    assert calls == []  # 短路后内层不再执行


def test_empty_chain_returns_inner_transport():
    inner = _StubAsyncTransport()
    assert wrap_async_transport(inner, []) is inner
    sync_inner = _StubSyncTransport()
    assert wrap_sync_transport(sync_inner, []) is sync_inner


# --- 内建异常日志：脱敏 + re-raise ---


async def test_async_error_logger_redacts_and_reraises(caplog):
    middleware = AsyncRedactedErrorLogger()

    async def boom(request):
        raise httpx.ConnectError(f'connect failed: {request.url}')

    request = httpx.Request('GET', f'https://gitea.example.com/lfs/objects?{SECRET_QUERY}')
    with caplog.at_level(logging.DEBUG, logger='inmind_hub.middlewares'):
        with pytest.raises(httpx.ConnectError):
            await middleware.handle(request, boom)
    logs = _our_logs(caplog)
    assert 'HTTP error: GET https://gitea.example.com/lfs/objects?*** -> ConnectError' in logs
    assert 'secret' not in logs


def test_sync_error_logger_redacts_and_reraises(caplog):
    middleware = SyncRedactedErrorLogger()

    def boom(request):
        raise httpx.ConnectError(f'connect failed: {request.url}')

    request = httpx.Request('GET', f'https://gitea.example.com/lfs/objects?{SECRET_QUERY}')
    with caplog.at_level(logging.DEBUG, logger='inmind_hub.middlewares'):
        with pytest.raises(httpx.ConnectError):
            middleware.handle(request, boom)
    assert 'secret' not in _our_logs(caplog)


async def test_error_logger_passes_through_on_success():
    middleware = AsyncRedactedErrorLogger()

    async def ok(request):
        return httpx.Response(200, request=request)

    request = httpx.Request('GET', 'https://gitea.example.com/x')
    response = await middleware.handle(request, ok)
    assert response.status_code == 200


def test_build_chain_builtin_first():
    user = AsyncRecordingMiddleware('user', [])
    chain = build_async_middleware_chain(True, [user])
    assert isinstance(chain[0], AsyncRedactedErrorLogger)
    assert chain[1] is user
    assert build_async_middleware_chain(False) == ()
    assert isinstance(build_sync_middleware_chain(True)[0], SyncRedactedErrorLogger)


# --- 工厂接线：走真实 HTTP 服务 / 真实连接失败 ---


async def test_async_factory_wires_middlewares(threaded_server):
    threaded_server.expect_request('/data').respond_with_data('ok')
    calls: list[str] = []
    cfg = HubConfig().resolve(env={})
    async with create_async_client(cfg, middlewares=[AsyncRecordingMiddleware('user', calls)]) as client:
        resp = await client.get(threaded_server.url_for('/data'))
    assert resp.status_code == 200
    assert calls == ['user:in', 'user:out']


def test_sync_factory_wires_middlewares(threaded_server):
    threaded_server.expect_request('/data').respond_with_data('ok')
    calls: list[str] = []
    cfg = HubConfig().resolve(env={})
    with create_sync_client(cfg, middlewares=[SyncRecordingMiddleware('user', calls)]) as client:
        resp = client.get(threaded_server.url_for('/data'))
    assert resp.status_code == 200
    assert calls == ['user:in', 'user:out']


async def test_builtin_error_logger_on_connect_failure(caplog):
    """http_log 开启时，传输异常经内建中间件落脱敏日志后 re-raise。"""
    cfg = HubConfig(http_log=True).resolve(env={})
    # 127.0.0.1:9 为 discard 端口，无监听 → ConnectError；URL 带秘密查询串验证脱敏
    with caplog.at_level(logging.DEBUG, logger='inmind_hub.middlewares'):
        async with create_async_client(cfg) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get(f'http://127.0.0.1:9/x?{SECRET_QUERY}')
    logs = _our_logs(caplog)
    assert 'HTTP error: GET http://127.0.0.1:9/x?*** -> ConnectError' in logs
    assert 'secret' not in logs


async def test_builtin_error_logger_off_by_default(caplog):
    cfg = HubConfig().resolve(env={})
    with caplog.at_level(logging.DEBUG, logger='inmind_hub.middlewares'):
        async with create_async_client(cfg) as client:
            with pytest.raises(httpx.ConnectError):
                await client.get('http://127.0.0.1:9/x')
    assert 'HTTP error' not in _our_logs(caplog)
