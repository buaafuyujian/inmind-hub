"""相同最终树复用已有提交的真实 Gitea 验证（只写随机临时分支并清理）。"""

from __future__ import annotations

import os
import uuid

import pytest

from inmind_hub.config import HubConfig, RemoteVerifyLevel
from inmind_hub.sync import upload as sync_upload
from tests.e2e.support import branch_head, delete_branch, raw_file

pytestmark = pytest.mark.e2e

REPO_ENV = 'INMIND_HUB_E2E_REPO'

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
        reuse_identical_commit=True,
        verify_remote=RemoteVerifyLevel.BLOB_CONTENT,
    ).resolve(env={})


@pytest.fixture(scope='module')
def repo() -> str:
    return os.environ.get(REPO_ENV, 'fyjuser/fyj-test')


@pytest.fixture()
def temp_branch(config: HubConfig, repo: str):
    branch = f'reuse-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, repo, branch, missing_ok=True)


def test_identical_tree_returns_existing_head_and_changed_tree_creates_next_commit(config, repo, temp_branch, tmp_path):
    source = tmp_path / 'source'
    (source / 'sub').mkdir(parents=True)
    note = source / 'note.txt'
    data = source / 'sub' / 'data.txt'
    note.write_bytes(b'first stable content\n')
    data.write_bytes(b'subdirectory content\n')
    files = {'note.txt': note, 'sub/data.txt': data}

    first = sync_upload(
        config,
        repo,
        temp_branch,
        files,
        message='reuse e2e: first commit',
        author_name='first author',
        author_email='first@example.invalid',
    )

    assert first.branch_created is True
    assert first.base_commit is None
    assert first.commit_sha != first.base_commit
    assert branch_head(config, repo, temp_branch) == first.commit_sha

    # 树完全相同，即使说明、作者都不同也复用已有 HEAD；核验按配置跳过。
    reused = sync_upload(
        config,
        repo,
        temp_branch,
        files,
        message='different message must not create a new commit',
        author_name='different author',
        author_email='different@example.invalid',
    )

    assert reused.commit_sha == reused.base_commit == first.commit_sha
    assert reused.branch_created is False
    assert reused.uploaded == 0 and reused.bytes_sent == 0
    assert branch_head(config, repo, temp_branch) == first.commit_sha
    assert raw_file(config, repo, temp_branch, 'note.txt').content == b'first stable content\n'

    # 任一内容变化使完整树不同，正常创建新提交并推进分支。
    note.write_bytes(b'changed content\n')
    changed = sync_upload(
        config,
        repo,
        temp_branch,
        files,
        message='reuse e2e: changed tree',
        author_name='first author',
        author_email='first@example.invalid',
    )

    assert changed.base_commit == first.commit_sha
    assert changed.commit_sha != first.commit_sha
    assert changed.commit_sha != changed.base_commit
    assert changed.branch_created is False
    assert branch_head(config, repo, temp_branch) == changed.commit_sha
    assert raw_file(config, repo, temp_branch, 'note.txt').content == b'changed content\n'
