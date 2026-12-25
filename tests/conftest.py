"""tests 目录共享的 pytest fixture。"""

from __future__ import annotations

import pytest
from pytest_httpserver import HTTPServer


@pytest.fixture
def http_server_factory():
    """创建独立的 pytest-httpserver 实例，并在夹具结束时统一清理。"""
    servers: list[HTTPServer] = []

    def start(*, threaded: bool = False) -> HTTPServer:
        server = HTTPServer(host='127.0.0.1', port=0, threaded=threaded)
        server.start()
        servers.append(server)
        return server

    yield start
    for server in reversed(servers):
        server.clear()
        if server.is_running():
            server.stop()


@pytest.fixture
def threaded_server(http_server_factory):
    """threaded=True 的临时 HTTP 服务：每请求一线程，支持并发测试。

    pytest-httpserver 默认单线程模型无法支撑并发测试；oneshot/ordered
    在 threaded 模式下有消费竞争，需要永久 handler + 自行分发。
    """
    return http_server_factory(threaded=True)


@pytest.fixture
def object_server(http_server_factory):
    """非 threaded 的独立临时 HTTP 服务：模拟对象存储等第二服务。"""
    return http_server_factory(threaded=False)
