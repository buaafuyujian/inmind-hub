"""按完整提交与默认分支下载的真实 Gitea 验证（仅写随机临时分支并清理）。"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

import inmind_hub
from inmind_hub.config import HubConfig
from inmind_hub.errors import CommitNotFound
from inmind_hub.providers import GiteaBackend
from inmind_hub.sync import upload as sync_upload
from tests.e2e.support import branch_head, delete_branch

pytestmark = pytest.mark.e2e

REPO_ENV = 'INMIND_HUB_E2E_REPO'
AUTHOR = ('inmind-hub e2e', 'e2e@inmind-hub.local')

pytest.skip(
    '需要真实 Gitea 环境：设置 INMIND_HUB_BASE_URL 与 INMIND_HUB_TOKEN',
    allow_module_level=True,
) if not (os.environ.get('INMIND_HUB_BASE_URL') and os.environ.get('INMIND_HUB_TOKEN')) else None


class _RedactedHubConfig(HubConfig):
    def __repr__(self) -> str:
        return f'HubConfig(base_url={self.base_url!r}, token=<redacted>)'


@pytest.fixture(scope='module')
def config() -> HubConfig:
    return _RedactedHubConfig(
        base_url=os.environ['INMIND_HUB_BASE_URL'],
        token=os.environ['INMIND_HUB_TOKEN'],
        connect_timeout=10.0,
        read_timeout=60.0,
    ).resolve(env={})


@pytest.fixture(scope='module')
def repo() -> str:
    return os.environ.get(REPO_ENV, 'fyjuser/fyj-test')


@pytest.fixture()
def temp_branch(config: HubConfig, repo: str):
    branch = f'download-version-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, repo, branch, missing_ok=True)


def test_real_download_by_historical_commit_and_missing_commit_error(config, repo, temp_branch, tmp_path):
    first_file = tmp_path / 'first-note.txt'
    first_file.write_bytes(b'historical version C\n')
    first = sync_upload(
        config,
        repo,
        temp_branch,
        {'data/note.txt': first_file},
        message='download version e2e: C',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    second_file = tmp_path / 'second-note.txt'
    second_file.write_bytes(b'newer version D on branch\n')
    second = sync_upload(
        config,
        repo,
        temp_branch,
        {'data/note.txt': second_file},
        message='download version e2e: D',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    assert second.base_commit == first.commit_sha
    assert branch_head(config, repo, temp_branch) == second.commit_sha

    historical = tmp_path / 'historical'
    result = inmind_hub.download(config, repo, directory=historical, commit=first.commit_sha.upper())
    assert {item.path for item in result} == {'.gitattributes', 'data/note.txt'}
    assert (historical / 'data' / 'note.txt').read_bytes() == b'historical version C\n'
    assert not (historical / '.inmind_hub' / 'sync').exists()

    latest = tmp_path / 'latest'
    inmind_hub.download(config, repo, temp_branch, latest)
    assert (latest / 'data' / 'note.txt').read_bytes() == b'newer version D on branch\n'

    missing = 'f' * 40
    with pytest.raises(CommitNotFound):
        inmind_hub.download(config, repo, directory=tmp_path / 'missing', commit=missing)


def test_real_default_branch_provider_and_download_without_branch_or_commit(config, repo, tmp_path):
    async def resolve():
        backend = GiteaBackend(config)
        try:
            info = await backend.get_default_branch(repo)
            return info.name, info.commit, await backend.get_branch(repo, info.name)
        finally:
            await backend.aclose()

    branch_name, commit, same_branch = asyncio.run(resolve())
    assert same_branch.name == branch_name
    assert same_branch.commit == commit

    target = tmp_path / 'default-branch'
    result = inmind_hub.download(config, repo, directory=target)
    assert isinstance(result, list)
    for item in result:
        assert item.local.is_file()
        assert item.local.is_relative_to(target)
    manifest = target / '.inmind_hub' / 'manifest.json'
    assert manifest.is_file()
