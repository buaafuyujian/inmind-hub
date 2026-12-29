"""四档远端核验的真实 Gitea/Git LFS 联调（只写随机临时分支并删除）。"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from inmind_hub._composition import create_remote_verifier
from inmind_hub.committer import CommitRequest, DulwichCommitter, GitattributesPolicy, TreeFile
from inmind_hub.config import HubConfig, RemoteVerifyLevel
from inmind_hub.errors import BranchChanged
from inmind_hub.providers import GiteaBackend
from inmind_hub.sync import upload as sync_upload
from inmind_hub.uploader.verification import ExpectedFile, VerificationContext
from tests.e2e.support import delete_branch

pytestmark = pytest.mark.e2e

REPO_ENV = 'INMIND_HUB_E2E_REPO'
LFS_REPO_ENV = 'INMIND_HUB_E2E_LFS_REPO'
AUTHOR = ('inmind-hub e2e', 'e2e@inmind-hub.local')

pytest.skip(
    '需要真实 Gitea 环境：设置 INMIND_HUB_BASE_URL 与 INMIND_HUB_TOKEN',
    allow_module_level=True,
) if not (os.environ.get('INMIND_HUB_BASE_URL') and os.environ.get('INMIND_HUB_TOKEN')) else None


class _RedactedHubConfig(HubConfig):
    def __repr__(self) -> str:
        return f'HubConfig(base_url={self.base_url!r}, token=<redacted>)'


@pytest.fixture(scope='module')
def base_url() -> str:
    return os.environ['INMIND_HUB_BASE_URL']


@pytest.fixture(scope='module')
def token() -> str:
    return os.environ['INMIND_HUB_TOKEN']


@pytest.fixture(scope='module')
def repo() -> str:
    return os.environ.get(REPO_ENV, 'fyjuser/fyj-test')


@pytest.fixture(scope='module')
def lfs_repo() -> str:
    return os.environ.get(LFS_REPO_ENV, 'fyjuser/fyj-test-label-lfs')


def _config(base_url: str, token: str, level: RemoteVerifyLevel = RemoteVerifyLevel.OFF) -> HubConfig:
    return _RedactedHubConfig(
        base_url=base_url,
        token=token,
        verify_remote=level,
        connect_timeout=10.0,
        read_timeout=60.0,
    ).resolve(env={})


@pytest.fixture()
def cleanup(base_url: str, token: str):
    config = _config(base_url, token)
    created: list[tuple[str, str]] = []

    def track(target_repo: str, prefix: str) -> str:
        branch = f'{prefix}/{uuid.uuid4().hex[:8]}'
        created.append((target_repo, branch))
        return branch

    yield track
    for target_repo, branch in created:
        delete_branch(config, target_repo, branch, missing_ok=True)


def _commit(config: HubConfig, repo: str, branch: str, content: bytes, message: str):
    return DulwichCommitter(config).commit(
        CommitRequest(
            repo=repo,
            branch=branch,
            files=(TreeFile('note.txt', content),),
            message=message,
            author_name=AUTHOR[0],
            author_email=AUTHOR[1],
            policy=GitattributesPolicy.AUTO,
        )
    )


def test_metadata_and_blob_content_verify_immutable_candidate_after_descendant(base_url, token, repo, cleanup):
    """后代删了文件也不否定 C；C 的实际 Git blob 仍可按不可变提交读取，另一分支不认。"""
    config = _config(base_url, token)
    branch = cleanup(repo, 'verify-e2e')
    other_branch = cleanup(repo, 'verify-e2e-other')
    candidate = _commit(config, repo, branch, b'candidate bytes\n', 'verify e2e candidate')
    descendant = _commit(config, repo, branch, b'later replacement\n', 'verify e2e descendant')
    assert descendant.base_commit == candidate.commit_sha
    _commit(config, repo, other_branch, b'unrelated history\n', 'verify e2e other')

    expected = tuple(ExpectedFile(path, sha) for path, sha in candidate.expected_blobs)
    context = VerificationContext(
        repo=repo,
        branch=branch,
        candidate_commit=candidate.commit_sha,
        expected_tree=expected,
        expected_files=expected,
    )

    async def verify():
        metadata_config = _config(base_url, token, RemoteVerifyLevel.METADATA)
        metadata_backend = GiteaBackend(metadata_config)
        blob_config = _config(base_url, token, RemoteVerifyLevel.BLOB_CONTENT)
        blob_backend = GiteaBackend(blob_config)
        try:
            await create_remote_verifier(metadata_config, backend=metadata_backend).verify(context)
            await create_remote_verifier(blob_config, backend=blob_backend).verify(context)
            with pytest.raises(BranchChanged):
                await create_remote_verifier(metadata_config, backend=metadata_backend).verify(
                    VerificationContext(
                        repo=repo,
                        branch=other_branch,
                        candidate_commit=candidate.commit_sha,
                        expected_tree=expected,
                        expected_files=expected,
                    )
                )
        finally:
            await metadata_backend.aclose()
            await blob_backend.aclose()

    asyncio.run(verify())


def test_full_reads_back_all_unique_lfs_objects_and_real_git_blob(base_url, token, lfs_repo, cleanup, tmp_path):
    """服务端去重不跳过 FULL：两个不重复 OID 对应三个指针，README 为普通 Git blob。"""
    branch = cleanup(lfs_repo, 'verify-e2e-full')
    source = tmp_path / 'source'
    source.mkdir()
    first = bytes(range(256)) * 4 + uuid.uuid4().bytes
    second = bytes(reversed(range(256))) * 4 + uuid.uuid4().bytes
    (source / 'first.bin').write_bytes(first)
    (source / 'second.bin').write_bytes(second)
    readme = source / 'README.md'
    readme.write_bytes(b'full verification ordinary blob\n')
    config = _config(base_url, token, RemoteVerifyLevel.FULL)

    outcome = sync_upload(
        config,
        lfs_repo,
        branch,
        {
            'data/first.bin': source / 'first.bin',
            'data/copy.bin': source / 'first.bin',
            'data/second.bin': source / 'second.bin',
            'README.md': readme,
        },
        message='verify e2e full',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )

    assert outcome.uploaded == 2
    assert outcome.bytes_sent == len(first) + len(second)
