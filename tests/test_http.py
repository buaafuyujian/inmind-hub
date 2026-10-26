"""http.py 客户端工厂契约：UA 固定、trust_env 关闭、超时来自 HubConfig。"""

from __future__ import annotations

import pytest

from inmind_hub.config import HubConfig
from inmind_hub.http import DEFAULT_USER_AGENT, create_async_client


@pytest.fixture
def resolved():
    return HubConfig().resolve(env={})


async def test_user_agent_fixed(resolved):
    async with create_async_client(resolved) as client:
        assert client.headers['user-agent'] == DEFAULT_USER_AGENT
        # InMind 网关按 UA 分流：git/ 前缀才会被路由到 Gitea 后端
        assert client.headers['user-agent'].startswith('git/')
        assert 'inmind-hub/' in client.headers['user-agent']


async def test_user_agent_override(resolved):
    async with create_async_client(resolved, user_agent='custom-agent/9.9') as client:
        assert client.headers['user-agent'] == 'custom-agent/9.9'


async def test_trust_env_disabled(resolved):
    async with create_async_client(resolved) as client:
        assert client.trust_env is False


async def test_redirects_not_followed(resolved):
    async with create_async_client(resolved) as client:
        assert client.follow_redirects is False


async def test_timeout_from_config(resolved):
    cfg = HubConfig(connect_timeout=3.5, read_timeout=7.25).resolve(env={})
    async with create_async_client(cfg) as client:
        assert client.timeout.connect == 3.5
        assert client.timeout.read == 7.25
        assert client.timeout.write == 7.25
        assert client.timeout.pool == 3.5


async def test_env_timeout_applies():
    cfg = HubConfig().resolve(env={'INMIND_HUB_CONNECT_TIMEOUT': '1.5', 'INMIND_HUB_READ_TIMEOUT': '2.5'})
    async with create_async_client(cfg) as client:
        assert client.timeout.connect == 1.5
        assert client.timeout.read == 2.5


def test_unresolved_config_rejected():
    with pytest.raises(ValueError, match='resolve'):
        create_async_client(HubConfig())
