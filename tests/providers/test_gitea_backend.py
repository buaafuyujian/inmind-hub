"""Gitea 完整后端组合契约。"""

import importlib

import pytest

import inmind_hub
import inmind_hub.providers as providers
import inmind_hub.providers.gitea as gitea_package
import inmind_hub.providers.gitea.backend as backend_module
import inmind_hub.providers.gitea.commit as commit_module
import inmind_hub.providers.gitea.provider as provider_module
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


def test_gitea_package_exports_and_old_deep_paths_removed():
    assert (
        inmind_hub.GiteaBackend is providers.GiteaBackend is gitea_package.GiteaBackend is backend_module.GiteaBackend
    )
    assert providers.GiteaCommitBackend is gitea_package.GiteaCommitBackend is commit_module.GiteaCommitBackend
    assert providers.GiteaProvider is gitea_package.GiteaProvider is provider_module.GiteaProvider
    for removed_path in ('inmind_hub.providers.gitea_commit', 'inmind_hub.providers.gitea_backend'):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(removed_path)
