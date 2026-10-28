"""tests 目录共享的 pytest fixture。"""

from __future__ import annotations

import pytest
from pytest_httpserver import HTTPServer


@pytest.fixture
def threaded_server():
    """threaded=True 的临时 HTTP 服务：每请求一线程，支持并发测试。

    pytest-httpserver 默认单线程模型无法支撑并发测试；oneshot/ordered
    在 threaded 模式下有消费竞争，需要永久 handler + 自行分发。
    """
    server = HTTPServer(host='127.0.0.1', port=0, threaded=True)
    server.start()
    yield server
    server.clear()
    if server.is_running():
        server.stop()
