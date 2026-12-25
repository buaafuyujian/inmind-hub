"""私有组合根的默认装配与内置实现判断契约。"""

from __future__ import annotations

import inmind_hub._composition as composition
import inmind_hub.committer.dulwich_git as dulwich_git
from inmind_hub.committer.dulwich_git import DulwichCommitter
from inmind_hub.config import HubConfig


def test_create_backend_uses_gitea_backend(monkeypatch):
    sentinel = object()
    seen = []

    def fake_gitea_backend(config):
        seen.append(config)
        return sentinel

    monkeypatch.setattr(composition, 'GiteaBackend', fake_gitea_backend)
    config = HubConfig(base_url='https://gitea.example')
    assert composition.create_backend(config) is sentinel
    assert seen == [config]


def test_create_default_repo_api_uses_gitea_commit_backend(monkeypatch):
    sentinel = object()
    seen = []

    def fake_commit_backend(config):
        seen.append(config)
        return sentinel

    monkeypatch.setattr(composition, 'GiteaCommitBackend', fake_commit_backend)
    config = HubConfig(base_url='https://gitea.example')
    assert composition.create_default_repo_api(config) is sentinel
    assert seen == [config]


def test_create_committer_injects_backend(monkeypatch):
    seen = {}

    class FakeCommitter:
        def __init__(self, config, api=None, transport_factory=None):
            seen.update(config=config, api=api, transport_factory=transport_factory)

    class Backend:
        def git_transport(self, repo):
            return ('client', f'/{repo}')

    monkeypatch.setattr(dulwich_git, 'DulwichCommitter', FakeCommitter)
    config = HubConfig(base_url='https://gitea.example')
    backend = Backend()
    result = composition.create_committer(config, backend=backend)
    assert isinstance(result, FakeCommitter)
    assert seen['config'] is config
    assert seen['api'] is backend
    transport_factory = seen['transport_factory']
    assert transport_factory.__self__ is backend
    assert transport_factory.__func__ is Backend.git_transport


def test_is_builtin_committer_keeps_subclass_semantics():
    class CustomCommitter:
        def commit(self, request):
            raise AssertionError('not called')

    class SubclassCommitter(DulwichCommitter):
        pass

    assert composition.is_builtin_committer(object.__new__(DulwichCommitter)) is True
    assert composition.is_builtin_committer(object.__new__(SubclassCommitter)) is True
    assert composition.is_builtin_committer(CustomCommitter()) is False


def test_default_dulwich_committer_uses_composition_api(monkeypatch):
    sentinel = object()
    seen = []

    def fake_default_api(config):
        seen.append(config)
        return sentinel

    monkeypatch.setattr(composition, 'create_default_repo_api', fake_default_api)
    config = HubConfig(base_url='https://gitea.example', connect_timeout=1.0, read_timeout=1.0)
    committer = DulwichCommitter(config)
    assert committer._api is sentinel
    assert seen == [config]

    explicit_api = object()
    monkeypatch.setattr(composition, 'create_default_repo_api', lambda _config: 1 / 0)
    injected = DulwichCommitter(config, api=explicit_api)
    assert injected._api is explicit_api
    assert seen == [config]
