"""filters.py 过滤链契约：HttpFilter 协议、脱敏实现、链顺序、工厂接线。

安全不变量（与 errors.py 同源）：日志绝不出现查询串、userinfo、
Authorization/Cookie 等头值——LFS 签名 URL 的凭证在查询串里。
"""

from __future__ import annotations

import logging

import httpx

from inmind_hub.config import HubConfig
from inmind_hub.filters import (
    FilterChain,
    HttpFilter,
    RedactedLoggingFilter,
    build_filter_chain,
    redact_url,
)
from inmind_hub.http import create_async_client, create_sync_client

SECRET_QUERY = 'X-Amz-Signature=deadbeef&token=secret-token-123'
SECRET_HEADER = 'secret-header-value-456'


class RecordingFilter:
    """测试用 HttpFilter 实现：记录调用顺序与事件类型。"""

    def __init__(self, name: str, calls: list[str]) -> None:
        self._name = name
        self._calls = calls

    def on_request(self, request: httpx.Request) -> None:
        self._calls.append(f'{self._name}:request')

    def on_response(self, response: httpx.Response) -> None:
        self._calls.append(f'{self._name}:response:{response.status_code}')


def _our_logs(caplog) -> str:
    """只取本模块 logger 的记录（pytest-httpserver 的 werkzeug 访问日志会带原始查询串）。"""
    return '\n'.join(r.getMessage() for r in caplog.records if r.name == 'inmind_hub.filters')


def _make_request_response() -> tuple[httpx.Request, httpx.Response]:
    request = httpx.Request(
        'GET',
        f'https://gitea.example.com/owner/repo/raw/a.bin?{SECRET_QUERY}',
        headers={'Authorization': f'token {SECRET_HEADER}'},
    )
    return request, httpx.Response(200, request=request)


# --- redact_url 纯函数 ---


def test_redact_url_strips_query_userinfo_fragment():
    url = f'https://user:pw@gitea.example.com:8443/owner/dataset.git/info/lfs/objects/batch?{SECRET_QUERY}#frag'
    redacted = redact_url(url)
    assert redacted == 'https://gitea.example.com:8443/owner/dataset.git/info/lfs/objects/batch?***'
    assert 'secret' not in redacted
    assert 'pw' not in redacted
    assert 'frag' not in redacted


def test_redact_url_without_query_unchanged():
    assert redact_url('https://gitea.example.com/api/v1/version') == 'https://gitea.example.com/api/v1/version'


def test_redact_url_accepts_str_and_url():
    raw = 'http://127.0.0.1:8080/x?a=1'
    assert redact_url(httpx.URL(raw)) == redact_url(raw) == 'http://127.0.0.1:8080/x?***'


# --- HttpFilter 协议 ---


def test_builtin_filter_satisfies_protocol():
    assert isinstance(RedactedLoggingFilter(), HttpFilter)


def test_custom_filter_satisfies_protocol():
    assert isinstance(RecordingFilter('x', []), HttpFilter)


def test_incomplete_filter_fails_protocol():
    class OnlyRequest:
        def on_request(self, request: httpx.Request) -> None:
            pass

    assert not isinstance(OnlyRequest(), HttpFilter)


# --- RedactedLoggingFilter ---


def test_logging_filter_redacts(caplog):
    request, response = _make_request_response()
    f = RedactedLoggingFilter()
    with caplog.at_level(logging.DEBUG, logger='inmind_hub.filters'):
        f.on_request(request)
        f.on_response(response)
    assert 'HTTP request: GET https://gitea.example.com/owner/repo/raw/a.bin?***' in caplog.text
    assert 'HTTP response: GET https://gitea.example.com/owner/repo/raw/a.bin?*** -> 200 (' in caplog.text
    assert 'secret' not in caplog.text
    assert SECRET_HEADER not in caplog.text


def test_logging_filter_without_start_extension_no_crash(caplog):
    # 未经过 on_request 的响应（如手工构造）不应炸，耗时段省略
    _, response = _make_request_response()
    f = RedactedLoggingFilter()
    with caplog.at_level(logging.DEBUG, logger='inmind_hub.filters'):
        f.on_response(response)
    assert '-> 200' in caplog.text
    assert ' ms' not in caplog.text


# --- FilterChain ---


def test_chain_preserves_registration_order():
    calls: list[str] = []
    chain = FilterChain([RecordingFilter('a', calls), RecordingFilter('b', calls)])
    request, response = _make_request_response()
    hooks = chain.sync_event_hooks()
    hooks['request'][0](request)
    hooks['response'][0](response)
    assert calls == ['a:request', 'b:request', 'a:response:200', 'b:response:200']


async def test_chain_async_hooks_same_order():
    calls: list[str] = []
    chain = FilterChain([RecordingFilter('a', calls), RecordingFilter('b', calls)])
    request, response = _make_request_response()
    hooks = chain.async_event_hooks()
    await hooks['request'][0](request)
    await hooks['response'][0](response)
    assert calls == ['a:request', 'b:request', 'a:response:200', 'b:response:200']


def test_empty_chain_compiles_to_none():
    assert FilterChain().async_event_hooks() is None
    assert FilterChain().sync_event_hooks() is None


def test_build_chain_disabled_without_extra_is_empty():
    chain = build_filter_chain(False)
    assert chain.filters == ()
    assert chain.sync_event_hooks() is None


def test_build_chain_builtin_comes_first():
    calls: list[str] = []
    user = RecordingFilter('user', calls)
    chain = build_filter_chain(True, [user])
    assert isinstance(chain.filters[0], RedactedLoggingFilter)
    assert chain.filters[1] is user


# --- HubConfig 开关 ---


def test_config_http_log_default_off():
    assert HubConfig().resolve(env={}).http_log is False


def test_config_http_log_from_env():
    cfg = HubConfig().resolve(env={'INMIND_HUB_HTTP_LOG': 'on'})
    assert cfg.http_log is True


def test_config_http_log_explicit_overrides_env():
    cfg = HubConfig(http_log=False).resolve(env={'INMIND_HUB_HTTP_LOG': '1'})
    assert cfg.http_log is False


# --- 工厂接线：走真实 HTTP 服务验证整链 ---


async def test_async_client_factory_wires_logging(threaded_server, caplog):
    threaded_server.expect_request('/data').respond_with_data('ok')
    cfg = HubConfig(http_log=True).resolve(env={})
    url = threaded_server.url_for('/data') + f'?{SECRET_QUERY}'
    with caplog.at_level(logging.DEBUG, logger='inmind_hub.filters'):
        async with create_async_client(cfg) as client:
            resp = await client.get(url, headers={'Authorization': f'token {SECRET_HEADER}'})
    assert resp.status_code == 200
    logs = _our_logs(caplog)
    assert f'GET {threaded_server.url_for("/data")}?*** -> 200' in logs
    assert 'secret' not in logs
    assert SECRET_HEADER not in logs


def test_sync_client_factory_wires_logging(threaded_server, caplog):
    threaded_server.expect_request('/data').respond_with_data('ok')
    cfg = HubConfig(http_log=True).resolve(env={})
    url = threaded_server.url_for('/data') + f'?{SECRET_QUERY}'
    with caplog.at_level(logging.DEBUG, logger='inmind_hub.filters'):
        with create_sync_client(cfg) as client:
            resp = client.get(url, headers={'Cookie': SECRET_HEADER})
    assert resp.status_code == 200
    logs = _our_logs(caplog)
    assert '-> 200' in logs
    assert 'secret' not in logs
    assert SECRET_HEADER not in logs


async def test_logging_disabled_by_default(threaded_server, caplog):
    threaded_server.expect_request('/data').respond_with_data('ok')
    cfg = HubConfig().resolve(env={})
    with caplog.at_level(logging.DEBUG, logger='inmind_hub.filters'):
        async with create_async_client(cfg) as client:
            await client.get(threaded_server.url_for('/data'))
    assert 'HTTP request' not in _our_logs(caplog)


async def test_user_filter_runs_alongside_builtin(threaded_server):
    threaded_server.expect_request('/data').respond_with_data('ok')
    calls: list[str] = []
    cfg = HubConfig(http_log=True).resolve(env={})
    async with create_async_client(cfg, filters=[RecordingFilter('user', calls)]) as client:
        await client.get(threaded_server.url_for('/data'))
    assert calls == ['user:request', 'user:response:200']
