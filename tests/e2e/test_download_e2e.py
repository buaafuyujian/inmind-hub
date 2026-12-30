"""真实 Gitea 下载 e2e：强制全量镜像、真实提交变化、部分保留、LFS 与空树。

所有写操作只发生在本次随机创建的 ``download-e2e/{uuid8}`` 分支，fixture 在测试
结束后删除分支；目标目录全部位于 pytest 的临时目录。删除分支不会删除 LFS
内容对象，这是服务端内容寻址存储的既有行为。

环境（缺失则整个模块 skip，不产生任何网络访问）::

    INMIND_HUB_BASE_URL   Gitea 地址
    INMIND_HUB_TOKEN      访问令牌

可选::

    INMIND_HUB_E2E_REPO       普通测试仓库（默认 fyjuser/fyj-test）
    INMIND_HUB_E2E_LFS_REPO   LFS 测试仓库（默认 fyjuser/fyj-test-label-lfs）
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

import inmind_hub
from inmind_hub.committer import (
    CommitMode,
    CommitOutcome,
    CommitRequest,
    DulwichCommitter,
    GitattributesPolicy,
    TreeFile,
)
from inmind_hub.config import HubConfig, SingleFileDownloadMode
from inmind_hub.downloader.tree_cache import read_tree_cache, tree_cache_path
from tests.e2e.support import delete_branch

pytestmark = pytest.mark.e2e

REPO_ENV = 'INMIND_HUB_E2E_REPO'
LFS_REPO_ENV = 'INMIND_HUB_E2E_LFS_REPO'
AUTHOR = ('inmind-hub e2e', 'e2e@inmind-hub.local')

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
    branch = f'download-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, repo, branch, missing_ok=True)


@pytest.fixture()
def temp_lfs_branch(config: HubConfig, lfs_repo: str):
    branch = f'download-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, lfs_repo, branch, missing_ok=True)


@pytest.fixture()
def recorded_requests(monkeypatch):
    """只记录请求方法/路径，不读取或输出请求头、查询串与响应正文。"""
    recorded: list[tuple[str, str]] = []
    original_send = httpx.AsyncClient.send

    async def recording_send(self, request, *args, **kwargs):
        response = await original_send(self, request, *args, **kwargs)
        recorded.append((request.method, urlsplit(str(request.url)).path))
        return response

    monkeypatch.setattr(httpx.AsyncClient, 'send', recording_send)
    return recorded


def _commit(
    config: HubConfig,
    repo: str,
    branch: str,
    files: dict[str, bytes],
    message: str,
    *,
    mode: CommitMode = 'replace',
) -> CommitOutcome:
    request = CommitRequest(
        repo=repo,
        branch=branch,
        files=tuple(TreeFile(path, content) for path, content in files.items()),
        message=message,
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        policy=GitattributesPolicy.NONE,
        mode=mode,
    )
    return DulwichCommitter(config).commit(request)


def _manifest(target: Path) -> dict:
    return json.loads((target / '.inmind_hub' / 'manifest.json').read_text(encoding='utf-8'))


def _payload_paths(target: Path) -> list[str]:
    return sorted(
        path.relative_to(target).as_posix()
        for path in target.rglob('*')
        if path.is_file() and '.inmind_hub' not in path.parts
    )


def _raw_paths(recorded: list[tuple[str, str]]) -> list[str]:
    return [path for method, path in recorded if method == 'GET' and '/raw/' in path]


def test_full_download_exact_sync_and_branch_advance(config, repo, temp_branch, tmp_path, recorded_requests):
    first = _commit(
        config,
        repo,
        temp_branch,
        {'README.md': b'# first\n', 'old/data.json': b'{"version": 1}\n'},
        'download e2e: first',
    )
    target = tmp_path / 'target'
    (target / '.git').mkdir(parents=True)
    (target / '.git' / 'config').write_text('temporary test data', encoding='utf-8')
    (target / 'local-only.tmp').write_bytes(b'user file')
    (target / 'README.md').write_text('wrong local bytes', encoding='utf-8')
    (target / 'old').mkdir()
    (target / 'old' / 'data.json').write_bytes(b'local stale bytes')

    first_result = inmind_hub.download(config, repo, temp_branch, target)

    assert {item.path: item.local.read_bytes() for item in first_result} == {
        'README.md': b'# first\n',
        'old/data.json': b'{"version": 1}\n',
    }
    assert _payload_paths(target) == ['README.md', 'old/data.json']
    assert not (target / '.git').exists()
    assert not (target / 'local-only.tmp').exists()
    assert not (target / '.inmind_hub' / 'sync').exists()
    first_manifest = _manifest(target)
    assert first_manifest['version'] == 3
    assert first_manifest['commit'] == first.commit_sha
    assert set(first_manifest['files']) == {'README.md', 'old/data.json'}
    assert set(_raw_paths(recorded_requests)) == {
        f'/api/v1/repos/{repo}/raw/README.md',
        f'/api/v1/repos/{repo}/raw/old/data.json',
    }

    # 同一 commit：被修改的 README 重下，未变的 old/data.json 只核验本地、不发 raw；
    # 强制全量仍清除新放入的未跟踪文件。
    (target / 'README.md').write_bytes(b'broken local content')
    (target / 'local-only.tmp').write_bytes(b'new untracked file')
    recorded_requests.clear()
    second_result = inmind_hub.download(config, repo, temp_branch, target)
    assert {item.path: item.local.read_bytes() for item in second_result} == {
        'README.md': b'# first\n',
        'old/data.json': b'{"version": 1}\n',
    }
    assert _raw_paths(recorded_requests) == [f'/api/v1/repos/{repo}/raw/README.md']
    assert not (target / 'local-only.tmp').exists()

    # 真实仓库追加新提交：旧路径被删除，新路径落位；target 与 manifest 跟随新 commit。
    second = _commit(
        config,
        repo,
        temp_branch,
        {'README.md': b'# second\n', 'new/current.json': b'{"version": 2}\n'},
        'download e2e: second',
    )
    recorded_requests.clear()
    third_result = inmind_hub.download(config, repo, temp_branch, target)
    assert {item.path: item.local.read_bytes() for item in third_result} == {
        'README.md': b'# second\n',
        'new/current.json': b'{"version": 2}\n',
    }
    assert _payload_paths(target) == ['README.md', 'new/current.json']
    assert not (target / 'old').exists()
    assert set(_raw_paths(recorded_requests)) == {
        f'/api/v1/repos/{repo}/raw/README.md',
        f'/api/v1/repos/{repo}/raw/new/current.json',
    }
    updated_manifest = _manifest(target)
    assert updated_manifest['commit'] == second.commit_sha
    assert set(updated_manifest['files']) == {'README.md', 'new/current.json'}
    assert not (target / '.inmind_hub' / 'sync').exists()


def test_selected_paths_download_preserves_other_files_and_manifest(
    config, repo, temp_branch, tmp_path, recorded_requests
):
    committed = _commit(
        config,
        repo,
        temp_branch,
        {'README.md': b'# remote\n', 'other/data.bin': b'ordinary remote bytes'},
        'download e2e: partial baseline',
    )
    target = tmp_path / 'target'
    inmind_hub.download(config, repo, temp_branch, target)
    (target / 'local-only.tmp').write_bytes(b'must survive partial download')
    (target / 'README.md').write_bytes(b'broken selected file')
    recorded_requests.clear()

    result = inmind_hub.download(config, repo, temp_branch, target, paths=['README.md'])

    assert [item.path for item in result] == ['README.md']
    assert (target / 'README.md').read_bytes() == b'# remote\n'
    assert (target / 'other' / 'data.bin').read_bytes() == b'ordinary remote bytes'
    assert (target / 'local-only.tmp').read_bytes() == b'must survive partial download'
    assert _raw_paths(recorded_requests) == [f'/api/v1/repos/{repo}/raw/README.md']
    manifest = _manifest(target)
    assert manifest['commit'] == committed.commit_sha
    assert set(manifest['files']) == {'README.md', 'other/data.bin'}


def test_lfs_full_download_materializes_entity_and_reuses_manifest(
    config, lfs_repo, temp_lfs_branch, tmp_path, recorded_requests
):
    content = bytes(range(256)) * 128 + uuid.uuid4().hex.encode()
    oid = hashlib.sha256(content).hexdigest()
    source = tmp_path / 'source' / 'sample.png'
    source.parent.mkdir()
    source.write_bytes(content)
    outcome = inmind_hub.upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        {'images/sample.png': source},
        message='download e2e: lfs baseline',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    target = tmp_path / 'target'
    recorded_requests.clear()

    first = inmind_hub.download(config, lfs_repo, temp_lfs_branch, target)

    assert {item.path for item in first} == {'.gitattributes', 'images/sample.png'}
    assert (target / 'images' / 'sample.png').read_bytes() == content
    assert _payload_paths(target) == ['.gitattributes', 'images/sample.png']
    manifest = _manifest(target)
    assert manifest['commit'] == outcome.commit_sha
    assert set(manifest['files']) == {'.gitattributes', 'images/sample.png'}
    assert manifest['files']['.gitattributes']['lfs'] is False
    record = manifest['files']['images/sample.png']
    assert record['lfs'] is True
    assert record['size'] == len(content)
    assert record['sha256'] == oid
    assert f'oid sha256:{oid}' in record['pointer']
    raw_paths = _raw_paths(recorded_requests)
    assert set(raw_paths) == {
        f'/api/v1/repos/{lfs_repo}/raw/.gitattributes',
        f'/api/v1/repos/{lfs_repo}/raw/images/sample.png',
    }
    assert raw_paths.count(f'/api/v1/repos/{lfs_repo}/raw/images/sample.png') == 1
    assert any('/info/lfs/objects/batch' in path for _, path in recorded_requests)
    assert not (target / '.inmind_hub' / 'sync').exists()

    # 同 commit 未修改：raw pointer、Batch 与实体均不再请求，但强制全量清理未跟踪内容。
    (target / 'local-only.tmp').write_bytes(b'untracked')
    recorded_requests.clear()
    second = inmind_hub.download(config, lfs_repo, temp_lfs_branch, target)
    assert {item.path for item in second} == {'.gitattributes', 'images/sample.png'}
    assert (target / 'images' / 'sample.png').read_bytes() == content
    assert not _raw_paths(recorded_requests)
    assert not any('/info/lfs/' in path for _, path in recorded_requests)
    assert not (target / 'local-only.tmp').exists()

    # 本地实体损坏时重新走真实 LFS 链路并恢复，不能保留损坏文件或把它当缓存命中。
    (target / 'images' / 'sample.png').write_bytes(b'corrupt local entity')
    recorded_requests.clear()
    third = inmind_hub.download(config, lfs_repo, temp_lfs_branch, target)
    assert {item.path for item in third} == {'.gitattributes', 'images/sample.png'}
    assert (target / 'images' / 'sample.png').read_bytes() == content
    assert _raw_paths(recorded_requests) == [f'/api/v1/repos/{lfs_repo}/raw/images/sample.png']
    assert any('/info/lfs/objects/batch' in path for _, path in recorded_requests)


def test_isolated_mode_downloads_regular_and_lfs_without_scratch_leftovers(
    config, repo, lfs_repo, temp_branch, temp_lfs_branch, tmp_path, recorded_requests
):
    isolated = replace(config, single_file_download_mode=SingleFileDownloadMode.ISOLATED)
    ordinary = b'ordinary isolated download\n'
    _commit(config, repo, temp_branch, {'notes/plain.txt': ordinary}, 'download e2e: isolated regular')
    regular_target = tmp_path / 'isolated-regular'
    regular = inmind_hub.download(isolated, repo, temp_branch, regular_target)

    assert {item.path for item in regular} == {'notes/plain.txt'}
    assert _payload_paths(regular_target) == ['notes/plain.txt']
    assert (regular_target / 'notes' / 'plain.txt').read_bytes() == ordinary
    assert not list(regular_target.rglob('*.part*'))

    content = bytes(range(128)) * 256 + uuid.uuid4().hex.encode()
    oid = hashlib.sha256(content).hexdigest()
    source = tmp_path / 'isolated-source' / 'weights.bin'
    source.parent.mkdir()
    source.write_bytes(content)
    outcome = inmind_hub.upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        {'large/weights.bin': source},
        message='download e2e: isolated lfs',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    lfs_target = tmp_path / 'isolated-lfs'
    recorded_requests.clear()
    result = inmind_hub.download(isolated, lfs_repo, temp_lfs_branch, lfs_target)

    assert {item.path for item in result} == {'.gitattributes', 'large/weights.bin'}
    assert _payload_paths(lfs_target) == ['.gitattributes', 'large/weights.bin']
    assert (lfs_target / 'large' / 'weights.bin').read_bytes() == content
    manifest = _manifest(lfs_target)
    assert manifest['commit'] == outcome.commit_sha
    assert manifest['files']['large/weights.bin']['sha256'] == oid
    assert any('/info/lfs/objects/batch' in path for _, path in recorded_requests)
    assert not list(lfs_target.rglob('*.part*'))


def test_full_download_empty_remote_tree_clears_existing_payload(
    config, repo, temp_branch, tmp_path, recorded_requests
):
    empty = _commit(config, repo, temp_branch, {}, 'download e2e: empty tree')
    target = tmp_path / 'target'
    (target / 'nested').mkdir(parents=True)
    (target / 'nested' / 'old.txt').write_bytes(b'old')
    (target / '.git').mkdir()
    (target / '.git' / 'config').write_text('temporary test data', encoding='utf-8')
    recorded_requests.clear()

    result = inmind_hub.download(config, repo, temp_branch, target)

    assert result == []
    assert [path.name for path in target.iterdir()] == ['.inmind_hub']
    assert not _raw_paths(recorded_requests)
    manifest = _manifest(target)
    assert manifest['commit'] == empty.commit_sha
    assert manifest['files'] == {}
    assert not (target / '.inmind_hub' / 'sync').exists()


def test_real_tree_cache_reused_for_immutable_commit_and_branch_move_uses_new_key(
    config, repo, temp_branch, tmp_path, recorded_requests
):
    first_file = tmp_path / 'one.txt'
    first_file.write_text('tree cache one\n', encoding='utf-8')
    first = inmind_hub.upload(
        config,
        repo,
        temp_branch,
        {'data/one.txt': first_file},
        message='tree cache e2e: first',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    cached = HubConfig(base_url=config.base_url, token=config.token, cache_dir=tmp_path / 'cache').resolve(env={})
    recorded_requests.clear()
    inmind_hub.download(cached, repo, temp_branch, tmp_path / 'target-one')
    first_tree_calls = [path for method, path in recorded_requests if method == 'GET' and '/git/trees/' in path]
    assert len(first_tree_calls) == 1
    cache_file = tree_cache_path(cached.cache_dir, base_url=cached.base_url, repo=repo, commit=first.commit_sha)
    assert read_tree_cache(cache_file) is not None

    recorded_requests.clear()
    inmind_hub.download(cached, repo, directory=tmp_path / 'target-two', commit=first.commit_sha)
    assert not [path for method, path in recorded_requests if '/git/trees/' in path or '/contents' in path]
    assert set(_raw_paths(recorded_requests)) == {
        f'/api/v1/repos/{repo}/raw/.gitattributes',
        f'/api/v1/repos/{repo}/raw/data/one.txt',
    }
    assert (tmp_path / 'target-two' / 'data' / 'one.txt').read_text(encoding='utf-8') == 'tree cache one\n'

    recorded_requests.clear()
    inmind_hub.download(
        cached, repo, directory=tmp_path / 'target-selected', commit=first.commit_sha, paths=['data/one.txt']
    )
    assert not [path for method, path in recorded_requests if '/git/trees/' in path or '/contents' in path]

    second_file = tmp_path / 'two.txt'
    second_file.write_text('tree cache two\n', encoding='utf-8')
    second = inmind_hub.upload(
        config,
        repo,
        temp_branch,
        {'data/two.txt': second_file},
        message='tree cache e2e: second',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    recorded_requests.clear()
    inmind_hub.download(cached, repo, temp_branch, tmp_path / 'target-three')
    assert len([path for method, path in recorded_requests if '/git/trees/' in path]) == 1
    second_cache = tree_cache_path(cached.cache_dir, base_url=cached.base_url, repo=repo, commit=second.commit_sha)
    assert first.commit_sha != second.commit_sha
    assert read_tree_cache(cache_file) is not None and read_tree_cache(second_cache) is not None
    assert (tmp_path / 'target-three' / 'data' / 'two.txt').read_text(encoding='utf-8') == 'tree cache two\n'
