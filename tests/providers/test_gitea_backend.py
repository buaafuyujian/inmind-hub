"""Gitea 完整后端组合契约。"""

from inmind_hub.config import HubConfig
from inmind_hub.providers import GiteaBackend, HubBackend


async def test_gitea_backend_exposes_full_hub_capabilities(httpserver):
    backend = GiteaBackend(HubConfig(base_url=httpserver.url_for('/'), token='tk').resolve(env={}))
    try:
        assert isinstance(backend, HubBackend)
        assert backend.lfs_batch_url('owner/repo').endswith('/owner/repo.git/info/lfs/objects/batch')
        assert backend.lfs_auth_headers() == {'Authorization': 'token tk'}
    finally:
        await backend.aclose()
