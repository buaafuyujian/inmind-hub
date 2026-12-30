"""真实 Gitea 上的 HF 风格分批上传：目标分支可见多提交、replace 清理与重跑跳过。"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import pytest

import inmind_hub.uploader.batched as batched
from inmind_hub.config import HubConfig
from inmind_hub.sync import download as sync_download
from inmind_hub.sync import upload as sync_upload
from tests.e2e.support import branch_head, delete_branch, rest_request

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
        return 'HubConfig(base_url=<redacted>, token=<redacted>)'


@pytest.fixture(scope='module')
def config() -> HubConfig:
    return _RedactedHubConfig(
        base_url=os.environ['INMIND_HUB_BASE_URL'],
        token=os.environ['INMIND_HUB_TOKEN'],
    ).resolve(env={})


@pytest.fixture(scope='module')
def repo() -> str:
    return os.environ.get(REPO_ENV, 'fyjuser/fyj-test')


@pytest.fixture(scope='module')
def lfs_repo() -> str:
    return os.environ.get(LFS_REPO_ENV, 'fyjuser/fyj-test-label-lfs')


@pytest.fixture()
def branch(config, repo):
    name = f'checkpointed-e2e/{uuid.uuid4().hex[:8]}'
    yield name
    delete_branch(config, repo, name, missing_ok=True)


@pytest.fixture()
def lfs_branch(config, lfs_repo):
    name = f'checkpointed-lfs-e2e/{uuid.uuid4().hex[:8]}'
    yield name
    delete_branch(config, lfs_repo, name, missing_ok=True)


def _sources(root: Path, names: list[str]) -> dict[str, Path]:
    files = {}
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'content of {name}\n', encoding='utf-8')
        files[name] = path
    return files


def test_real_optimized_replace_splits_commits_and_rerun_skips(config, repo, branch, tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    old = _sources(tmp_path / 'old', ['old-a.txt', 'old-b.txt'])
    sync_upload(config, repo, branch, old, message='baseline', author_name=AUTHOR[0], author_email=AUTHOR[1])
    baseline = branch_head(config, repo, branch)

    optimized = _RedactedHubConfig(
        base_url=config.base_url,
        token=config.token,
        hf_checkpointed_upload_optimization=True,
        backoff_base=0.05,
        backoff_cap=0.1,
    ).resolve(env={})
    new = _sources(tmp_path / 'new', ['new-a.txt', 'new-b.txt', 'new-c.txt'])
    outcome = sync_upload(
        optimized, repo, branch, new, message='optimized replace', author_name=AUTHOR[0], author_email=AUTHOR[1]
    )
    assert outcome.base_commit == baseline
    assert outcome.commit_sha == branch_head(config, repo, branch) != baseline
    assert outcome.branch_created is False

    commits = rest_request(config, 'GET', f'/api/v1/repos/{repo}/commits', params={'sha': branch, 'limit': 10}).json()
    titles = [item['commit']['message'].splitlines()[0] for item in commits[:2]]
    assert titles == ['optimized replace (part 2)', 'optimized replace']
    assert len(commits[0]['parents']) == 1 and commits[0]['parents'][0]['sha'] == commits[1]['sha']
    assert set(item.path for item in sync_download(config, repo, branch, tmp_path / 'download')) == {
        '.gitattributes',
        'new-a.txt',
        'new-b.txt',
        'new-c.txt',
    }
    assert not (tmp_path / 'download' / 'old-a.txt').exists()

    rerun = sync_upload(
        optimized, repo, branch, new, message='optimized replace', author_name=AUTHOR[0], author_email=AUTHOR[1]
    )
    assert rerun.commit_sha == outcome.commit_sha == branch_head(config, repo, branch)
    assert rerun.base_commit == outcome.commit_sha
    assert rerun.uploaded == rerun.skipped == rerun.bytes_sent == 0


def test_real_optimized_merge_preserves_unselected_files_across_batches(config, repo, branch, tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    old = _sources(tmp_path / 'old', ['keep.txt'])
    sync_upload(config, repo, branch, old, message='baseline merge', author_name=AUTHOR[0], author_email=AUTHOR[1])
    optimized = _RedactedHubConfig(
        base_url=config.base_url,
        token=config.token,
        hf_checkpointed_upload_optimization=True,
        backoff_base=0.05,
        backoff_cap=0.1,
    ).resolve(env={})
    added = _sources(tmp_path / 'added', ['a.txt', 'b.txt', 'c.txt'])
    outcome = sync_upload(
        optimized,
        repo,
        branch,
        added,
        message='optimized merge',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='overlay',
    )
    assert outcome.base_commit != outcome.commit_sha == branch_head(config, repo, branch)
    downloaded = sync_download(config, repo, branch, tmp_path / 'download')
    assert {'keep.txt', 'a.txt', 'b.txt', 'c.txt'} <= {item.path for item in downloaded}


def test_real_optimized_lfs_uploads_entities_by_batch_and_rerun_skips(
    config, lfs_repo, lfs_branch, tmp_path, monkeypatch
):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    optimized = _RedactedHubConfig(
        base_url=config.base_url,
        token=config.token,
        hf_checkpointed_upload_optimization=True,
        backoff_base=0.05,
        backoff_cap=0.1,
        max_workers=2,
    ).resolve(env={})
    sources = {}
    sizes = {}
    for index in range(3):
        relative = f'images/sample-{index}.png'
        path = tmp_path / 'lfs-source' / f'sample-{index}.png'
        path.parent.mkdir(parents=True, exist_ok=True)
        data = bytes(range(256)) * 1024 + uuid.uuid4().bytes
        path.write_bytes(data)
        sources[relative] = path
        sizes[str(path)] = len(data)
    first = sync_upload(
        optimized,
        lfs_repo,
        lfs_branch,
        sources,
        message='optimized lfs upload',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    assert first.uploaded == 3
    assert first.skipped == 0
    assert first.bytes_sent == sum(sizes.values())
    assert first.commit_sha == branch_head(config, lfs_repo, lfs_branch)

    commits = rest_request(
        config, 'GET', f'/api/v1/repos/{lfs_repo}/commits', params={'sha': lfs_branch, 'limit': 10}
    ).json()
    assert [item['commit']['message'].splitlines()[0] for item in commits[:2]] == [
        'optimized lfs upload (part 2)',
        'optimized lfs upload',
    ]
    downloaded = sync_download(config, lfs_repo, lfs_branch, tmp_path / 'lfs-download')
    resolved = {item.path: item.local.read_bytes() for item in downloaded}
    for relative, path in sources.items():
        assert resolved[relative] == path.read_bytes()

    rerun = sync_upload(
        optimized,
        lfs_repo,
        lfs_branch,
        sources,
        message='optimized lfs upload',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    assert rerun.commit_sha == first.commit_sha == branch_head(config, lfs_repo, lfs_branch)
    assert rerun.uploaded == rerun.skipped == rerun.bytes_sent == 0


def test_real_default_threshold_splits_300_files_and_rerun_creates_no_commit(config, repo, branch, tmp_path):
    """不降低任何内部阈值：300 个普通小文件按默认 250 上限自然分成 250 + 50。"""
    root = tmp_path / 'sources'
    files = {}
    expected = {}
    for index in range(300):
        relative = f'bulk/shard-{index:03d}.txt'
        path = root / f'shard-{index:03d}.txt'
        path.parent.mkdir(parents=True, exist_ok=True)
        content = f'entry-{index:03d}\n'.encode('ascii')
        path.write_bytes(content)
        files[relative] = path
        expected[relative] = content
    optimized = _RedactedHubConfig(
        base_url=config.base_url,
        token=config.token,
        hf_checkpointed_upload_optimization=True,
        backoff_base=0.05,
        backoff_cap=0.1,
    ).resolve(env={})

    started = time.monotonic()
    outcome = sync_upload(
        optimized,
        repo,
        branch,
        files,
        message='default threshold acceptance',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    first_elapsed = time.monotonic() - started
    assert outcome.commit_sha == branch_head(config, repo, branch)
    assert outcome.base_commit is None and outcome.branch_created is True
    commits = rest_request(config, 'GET', f'/api/v1/repos/{repo}/commits', params={'sha': branch, 'limit': 10}).json()
    assert [item['commit']['message'].splitlines()[0] for item in commits] == [
        'default threshold acceptance (part 2)',
        'default threshold acceptance',
    ]
    assert len(commits[0]['parents']) == 1 and commits[0]['parents'][0]['sha'] == commits[1]['sha']

    downloaded = sync_download(config, repo, branch, tmp_path / 'downloaded')
    actual = {item.path: item.local.read_bytes() for item in downloaded}
    assert actual == {**expected, '.gitattributes': actual['.gitattributes']}

    started = time.monotonic()
    rerun = sync_upload(
        optimized,
        repo,
        branch,
        files,
        message='default threshold acceptance',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    rerun_elapsed = time.monotonic() - started
    assert rerun.commit_sha == outcome.commit_sha == branch_head(config, repo, branch)
    assert rerun.base_commit == outcome.commit_sha
    assert rerun.branch_created is False
    assert rerun.uploaded == rerun.skipped == rerun.bytes_sent == 0
    after = rest_request(config, 'GET', f'/api/v1/repos/{repo}/commits', params={'sha': branch, 'limit': 10}).json()
    assert [item['sha'] for item in after] == [item['sha'] for item in commits]
    # 耗时只作本次验收记录，不作为跨网络环境的性能断言。
    print(f'default-threshold acceptance: first={first_elapsed:.3f}s rerun={rerun_elapsed:.3f}s')
