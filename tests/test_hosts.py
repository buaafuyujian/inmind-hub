"""内置 hosts 的配置、HTTPX 与 Git/urllib3 全链路契约。"""

from __future__ import annotations

import pytest
from httpcore._backends.sync import SyncBackend
from werkzeug import Response

from inmind_hub.config import HubConfig
from inmind_hub.git_transport import create_git_transport
from inmind_hub.hosts import _SyncHostsBackend
from inmind_hub.http import create_async_client, create_sync_client


def _mapped_url(server, path: str) -> str:
    return server.url_for(path).replace('127.0.0.1', 'gitea.test')


def _config(server) -> HubConfig:
    return HubConfig(
        base_url=_mapped_url(server, '/'),
        hosts={'Gitea.Test.': '127.0.0.1'},
    ).resolve(env={})


def test_hosts_explicit_and_env_config():
    expected = {'gitea.test': '127.0.0.1', 'storage.test': '::1'}
    explicit = HubConfig(hosts={'Gitea.Test.': '127.0.0.1', 'storage.test': '::1'}).resolve(env={})
    from_env = HubConfig().resolve(env={'INMIND_HUB_HOSTS': 'gitea.test=127.0.0.1, storage.test=::1'})
    assert explicit.hosts == expected
    assert from_env.hosts == expected


@pytest.mark.parametrize('value', ['gitea.test', 'gitea.test=localhost', 'https://gitea.test=127.0.0.1'])
def test_invalid_hosts_rejected(value):
    with pytest.raises(ValueError, match='hosts'):
        HubConfig().resolve(env={'INMIND_HUB_HOSTS': value})


@pytest.mark.parametrize('port', [80, 443])
def test_hosts_preserves_default_port(monkeypatch, port):
    seen = []

    def connect(self, host, port, *args, **kwargs):
        seen.append((host, port))
        return object()

    monkeypatch.setattr(SyncBackend, 'connect_tcp', connect)
    backend = _SyncHostsBackend({'gitea.test': '127.0.0.1'})
    backend.connect_tcp('Gitea.Test.', port)
    assert seen == [('127.0.0.1', port)]


async def test_async_http_uses_hosts_and_preserves_url_and_host(threaded_server):
    seen = []

    def handler(request):
        seen.append((request.headers['Host'], request.full_path))
        return Response(b'ok')

    threaded_server.expect_request('/lfs/object').respond_with_handler(handler)
    async with create_async_client(_config(threaded_server)) as client:
        response = await client.get(_mapped_url(threaded_server, '/lfs/object?signature=abc'))
    assert response.status_code == 200
    assert seen == [(f'gitea.test:{threaded_server.port}', '/lfs/object?signature=abc')]


def test_sync_http_uses_hosts(threaded_server):
    threaded_server.expect_request('/api/v1/version').respond_with_data('ok')
    with create_sync_client(_config(threaded_server)) as client:
        response = client.get(_mapped_url(threaded_server, '/api/v1/version'))
    assert response.status_code == 200


def test_git_transport_uses_same_hosts(threaded_server):
    seen = []

    def handler(request):
        seen.append((request.headers['Host'], request.headers['User-Agent']))
        return Response(b'ok')

    threaded_server.expect_request('/root/owner/repo/info/refs').respond_with_handler(handler)
    client, _ = create_git_transport(_config(threaded_server), 'owner/repo')
    response = client.pool_manager.request('GET', _mapped_url(threaded_server, '/root/owner/repo/info/refs'))
    assert response.status == 200
    host, user_agent = seen[0]
    assert host == f'gitea.test:{threaded_server.port}'
    assert user_agent.startswith('git/')
