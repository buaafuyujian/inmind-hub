from __future__ import annotations

import urllib3

from inmind_hub.config import HubConfig
from inmind_hub.git_transport import create_git_transport


def test_git_transport_uses_connect_and_read_timeouts():
    config = HubConfig(
        base_url='https://gitea.example/root/',
        token='secret',
        connect_timeout=3.5,
        read_timeout=7.25,
    ).resolve(env={})
    client, path = create_git_transport(config, 'owner/repo')

    assert path == '/root/owner/repo'
    timeout = client.pool_manager.connection_pool_kw['timeout']
    assert isinstance(timeout, urllib3.Timeout)
    assert timeout.connect_timeout == 3.5
    assert timeout.read_timeout == 7.25
