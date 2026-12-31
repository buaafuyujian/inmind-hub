"""真实 Gitea 文件级容错 e2e：部分/全部失败仍按正常成功语义发布或提交。

写入只发生在随机临时分支，结束由 REST 删除；失败用例仅在测试进程内对指定路径注入最终传输错误，
其余成功文件仍经真实 Gitea REST、raw、LFS Batch/对象存储完成。缺少真实环境变量时整个模块跳过。
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest

import inmind_hub
from inmind_hub.committer import GitattributesPolicy
from inmind_hub.config import HubConfig
from inmind_hub.downloader import Downloader
from inmind_hub.errors import DownloadError, InmindHubRetryExhausted, LfsUploadError
from inmind_hub.uploader import LfsUploader
from tests.e2e.support import branch_head, delete_branch, raw_file, rest_request

pytestmark = pytest.mark.e2e

REPO_ENV = 'INMIND_HUB_E2E_REPO'
LFS_REPO_ENV = 'INMIND_HUB_E2E_LFS_REPO'
AUTHOR = ('inmind-hub e2e', 'e2e@inmind-hub.local')
MESSAGE = 'continue on file error e2e'

pytest.skip(
    '需要真实 Gitea 环境：设置 INMIND_HUB_BASE_URL 与 INMIND_HUB_TOKEN',
    allow_module_level=True,
) if not (os.environ.get('INMIND_HUB_BASE_URL') and os.environ.get('INMIND_HUB_TOKEN')) else None


@pytest.fixture(scope='module')
def config() -> HubConfig:
    return HubConfig(
        base_url=os.environ['INMIND_HUB_BASE_URL'],
        token=os.environ['INMIND_HUB_TOKEN'],
    ).resolve()


@pytest.fixture(scope='module')
def repo() -> str:
    return os.environ.get(REPO_ENV, 'fyjuser/fyj-test')


@pytest.fixture(scope='module')
def lfs_repo() -> str:
    return os.environ.get(LFS_REPO_ENV, 'fyjuser/fyj-test-label-lfs')


@pytest.fixture()
def temp_branch(config: HubConfig, repo: str):
    branch = f'continue-error-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, repo, branch, missing_ok=True)


@pytest.fixture()
def temp_lfs_branch(config: HubConfig, lfs_repo: str):
    branch = f'continue-error-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, lfs_repo, branch, missing_ok=True)


def _seed(
    config: HubConfig,
    repo: str,
    branch: str,
    tmp_path: Path,
    contents: dict[str, bytes],
    *,
    mode: str = 'commit',
    policy: GitattributesPolicy = GitattributesPolicy.NONE,
) -> object:
    files = {}
    for index, (path, content) in enumerate(contents.items()):
        local = tmp_path / f'seed-{index}' / Path(path).name
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(content)
        files[path] = local
    return inmind_hub.upload(
        config,
        repo,
        branch,
        files,
        message=f'{MESSAGE} seed',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode=mode,
        policy=policy,
    )


def _commit_parents(config: HubConfig, repo: str, sha: str) -> list[str]:
    response = rest_request(config, 'GET', f'/api/v1/repos/{quote(repo, safe="/")}/git/commits/{quote(sha, safe="")}')
    response.raise_for_status()
    return [item['sha'] for item in response.json()['parents']]


def test_real_upload_commit_partial_failure_commits_success_subset(config, repo, temp_branch, tmp_path):
    baseline = _seed(config, repo, temp_branch, tmp_path, {'old.txt': b'old\n', 'keep.txt': b'old keep\n'})
    good = tmp_path / 'good.txt'
    good.write_bytes(b'new good\n')
    outcome = inmind_hub.upload(
        config,
        repo,
        temp_branch,
        {'good.txt': good, 'missing.txt': tmp_path / 'missing.txt'},
        message=f'{MESSAGE} partial',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
        policy=GitattributesPolicy.NONE,
        continue_on_file_error=True,
    )

    assert [(f.path, type(f.error)) for f in outcome.failures] == [('missing.txt', ValueError)]
    assert outcome.commit_sha != baseline.commit_sha
    assert outcome.base_commit == baseline.commit_sha
    assert outcome.branch_created is False
    assert branch_head(config, repo, temp_branch) == outcome.commit_sha
    assert raw_file(config, repo, temp_branch, 'good.txt').content == b'new good\n'
    assert raw_file(config, repo, temp_branch, 'missing.txt').status_code == 404
    assert raw_file(config, repo, temp_branch, 'old.txt').status_code == 404
    assert raw_file(config, repo, temp_branch, 'keep.txt').status_code == 404


def test_real_upload_commit_all_failed_commits_empty_tree(config, repo, temp_branch, tmp_path):
    baseline = _seed(config, repo, temp_branch, tmp_path, {'old.txt': b'old\n'})
    outcome = inmind_hub.upload(
        config,
        repo,
        temp_branch,
        {'a.txt': tmp_path / 'missing-a.txt', 'b.txt': tmp_path / 'missing-b.txt'},
        message=f'{MESSAGE} all failed commit',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
        continue_on_file_error=True,
    )

    assert [f.path for f in outcome.failures] == ['a.txt', 'b.txt']
    assert outcome.commit_sha != baseline.commit_sha
    assert outcome.base_commit == baseline.commit_sha
    assert branch_head(config, repo, temp_branch) == outcome.commit_sha
    assert raw_file(config, repo, temp_branch, 'old.txt').status_code == 404
    assert raw_file(config, repo, temp_branch, '.gitattributes').status_code == 404


def test_real_upload_overlay_all_failed_creates_unchanged_commit(config, repo, temp_branch, tmp_path):
    baseline = _seed(config, repo, temp_branch, tmp_path, {'old.txt': b'old\n'})
    outcome = inmind_hub.upload(
        config,
        repo,
        temp_branch,
        {'missing.txt': tmp_path / 'missing.txt'},
        message=f'{MESSAGE} all failed overlay',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='overlay',
        continue_on_file_error=True,
    )

    assert [f.path for f in outcome.failures] == ['missing.txt']
    assert outcome.commit_sha != baseline.commit_sha
    assert outcome.base_commit == baseline.commit_sha
    assert outcome.branch_created is False
    assert branch_head(config, repo, temp_branch) == outcome.commit_sha
    assert raw_file(config, repo, temp_branch, 'old.txt').content == b'old\n'


def test_real_upload_orphan_all_failed_creates_empty_root(config, repo, temp_branch, tmp_path):
    baseline = _seed(config, repo, temp_branch, tmp_path, {'old.txt': b'old\n'})
    outcome = inmind_hub.upload(
        config,
        repo,
        temp_branch,
        {'missing.txt': tmp_path / 'missing.txt'},
        message=f'{MESSAGE} all failed orphan',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='orphan',
        continue_on_file_error=True,
    )

    assert [f.path for f in outcome.failures] == ['missing.txt']
    assert outcome.commit_sha != baseline.commit_sha
    assert outcome.base_commit is None
    assert outcome.branch_created is False
    assert branch_head(config, repo, temp_branch) == outcome.commit_sha
    assert _commit_parents(config, repo, outcome.commit_sha) == []
    assert raw_file(config, repo, temp_branch, 'old.txt').status_code == 404


def test_real_download_full_partial_failure_publishes_success_and_cleans_failed_old(
    config, repo, temp_branch, tmp_path, monkeypatch
):
    _seed(config, repo, temp_branch, tmp_path, {'good.txt': b'good\n', 'bad.txt': b'bad-new\n'})
    target = tmp_path / 'target-partial'
    target.mkdir()
    (target / 'bad.txt').write_bytes(b'old-local-bad\n')
    (target / 'stale.txt').write_bytes(b'untracked\n')

    async def fail_bad(self, url, destination, path, size, **kwargs):
        if path == 'bad.txt':
            raise InmindHubRetryExhausted(cause=DownloadError('injected final failure', path=path))
        return await original_stream(self, url, destination, path, size, **kwargs)

    original_stream = Downloader._stream
    monkeypatch.setattr(Downloader, '_stream', fail_bad)
    result = inmind_hub.download(config, repo, temp_branch, target, continue_on_file_error=True)

    assert [item.path for item in result] == ['good.txt']
    assert [f.path for f in result.failures] == ['bad.txt']
    assert isinstance(result.failures[0].error, InmindHubRetryExhausted)
    assert result.failures[0].error.path == 'bad.txt'
    assert (target / 'good.txt').read_bytes() == b'good\n'
    assert not (target / 'bad.txt').exists()
    assert not (target / 'stale.txt').exists()
    manifest = json.loads((target / '.inmind_hub' / 'manifest.json').read_text(encoding='utf-8'))
    assert set(manifest['files']) == {'good.txt'}


def test_real_download_full_all_failed_is_empty_repo_success(config, repo, temp_branch, tmp_path, monkeypatch):
    _seed(config, repo, temp_branch, tmp_path, {'a.txt': b'a\n', 'b.txt': b'b\n'})
    target = tmp_path / 'target-all-fail'
    target.mkdir()
    (target / 'old.txt').write_bytes(b'old\n')

    async def fail_all(self, url, destination, path, size, **kwargs):
        raise DownloadError('injected final failure', path=path)

    monkeypatch.setattr(Downloader, '_stream', fail_all)
    result = inmind_hub.download(config, repo, temp_branch, target, continue_on_file_error=True)

    assert list(result) == []
    assert {f.path for f in result.failures} == {'a.txt', 'b.txt'}
    assert all(isinstance(f.error, DownloadError) for f in result.failures)
    assert [item.name for item in target.iterdir()] == ['.inmind_hub']
    manifest = json.loads((target / '.inmind_hub' / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['files'] == {}


def test_real_download_selected_paths_reports_missing_and_keeps_other_local(config, repo, temp_branch, tmp_path):
    _seed(config, repo, temp_branch, tmp_path, {'README.md': b'# real\n'})
    target = tmp_path / 'target-selected'
    target.mkdir()
    (target / 'keep-user.txt').write_bytes(b'keep\n')
    result = inmind_hub.download(
        config,
        repo,
        temp_branch,
        target,
        paths=['README.md', 'missing.md'],
        continue_on_file_error=True,
    )

    assert [item.path for item in result] == ['README.md']
    assert [(f.path, type(f.error).__name__) for f in result.failures] == [('missing.md', 'RepositoryFileNotFound')]
    assert (target / 'README.md').read_bytes() == b'# real\n'
    assert not (target / 'missing.md').exists()
    assert (target / 'keep-user.txt').read_bytes() == b'keep\n'
    manifest = json.loads((target / '.inmind_hub' / 'manifest.json').read_text(encoding='utf-8'))
    assert set(manifest['files']) == {'README.md'}


def test_real_lfs_upload_partial_failure_and_download(config, lfs_repo, temp_lfs_branch, tmp_path, monkeypatch):
    good_content = bytes(range(256)) * 3 + uuid.uuid4().hex.encode()
    bad_content = bytes(range(256)) * 4 + uuid.uuid4().hex.encode()
    good = tmp_path / 'good.png'
    bad = tmp_path / 'bad.png'
    good.write_bytes(good_content)
    bad.write_bytes(bad_content)
    good_oid = hashlib.sha256(good_content).hexdigest()
    original_transfer = LfsUploader._transfer_one

    async def fail_bad_transfer(self, item, actions, client):
        if item.path == 'images/bad.png':
            raise InmindHubRetryExhausted(cause=LfsUploadError('injected LFS PUT failure', path=item.path))
        return await original_transfer(self, item, actions, client)

    monkeypatch.setattr(LfsUploader, '_transfer_one', fail_bad_transfer)
    outcome = inmind_hub.upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        {'images/good.png': good, 'images/bad.png': bad},
        message=f'{MESSAGE} lfs partial',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
        continue_on_file_error=True,
    )

    assert outcome.uploaded == 1
    assert outcome.skipped == 0
    assert outcome.bytes_sent == len(good_content)
    assert [f.path for f in outcome.failures] == ['images/bad.png']
    assert isinstance(outcome.failures[0].error, InmindHubRetryExhausted)
    assert branch_head(config, lfs_repo, temp_lfs_branch) == outcome.commit_sha
    pointer = f'version https://git-lfs.github.com/spec/v1\noid sha256:{good_oid}\nsize {len(good_content)}\n'.encode()
    assert raw_file(config, lfs_repo, temp_lfs_branch, 'images/good.png').content == pointer
    assert raw_file(config, lfs_repo, temp_lfs_branch, 'images/bad.png').status_code == 404

    monkeypatch.setattr(LfsUploader, '_transfer_one', original_transfer)
    target = tmp_path / 'downloaded-lfs-partial'
    downloaded = inmind_hub.download(config, lfs_repo, temp_lfs_branch, target)
    by_path = {item.path: item for item in downloaded}
    assert set(by_path) == {'images/good.png', '.gitattributes'}
    assert by_path['images/good.png'].local.read_bytes() == good_content


def test_real_lfs_download_partial_failure_keeps_entity_success(
    config, lfs_repo, temp_lfs_branch, tmp_path, monkeypatch
):
    good_content = bytes(range(256)) * 2 + uuid.uuid4().hex.encode()
    bad_content = bytes(range(256)) * 5 + uuid.uuid4().hex.encode()
    good = tmp_path / 'good-dl.png'
    bad = tmp_path / 'bad-dl.png'
    good.write_bytes(good_content)
    bad.write_bytes(bad_content)
    _seed(
        config,
        lfs_repo,
        temp_lfs_branch,
        tmp_path,
        {'images/good.png': good_content, 'images/bad.png': bad_content},
        policy=GitattributesPolicy.AUTO,
    )
    target = tmp_path / 'target-lfs-partial'
    target.mkdir()
    (target / 'images').mkdir()
    (target / 'images' / 'bad.png').write_bytes(b'old-bad-local\n')
    original_stream = Downloader._stream

    async def fail_bad(self, url, destination, path, size, **kwargs):
        if path == 'images/bad.png':
            raise DownloadError('injected final failure', path=path)
        return await original_stream(self, url, destination, path, size, **kwargs)

    monkeypatch.setattr(Downloader, '_stream', fail_bad)
    result = inmind_hub.download(config, lfs_repo, temp_lfs_branch, target, continue_on_file_error=True)

    assert {item.path for item in result} == {'images/good.png', '.gitattributes'}
    assert [f.path for f in result.failures] == ['images/bad.png']
    assert (target / 'images' / 'good.png').read_bytes() == good_content
    assert not (target / 'images' / 'bad.png').exists()
    manifest = json.loads((target / '.inmind_hub' / 'manifest.json').read_text(encoding='utf-8'))
    assert set(manifest['files']) == {'images/good.png', '.gitattributes'}
