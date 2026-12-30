"""普通大文件与 LFS 共享缓存的真实 Gitea 验证（仅写随机临时分支，随后删除）。"""

from __future__ import annotations

import hashlib
import os
import uuid
from urllib.parse import urlsplit

import httpx
import pytest

import inmind_hub
from inmind_hub.config import HubConfig
from inmind_hub.downloader.cache import RegularFileCache
from inmind_hub.sync import upload as sync_upload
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


@pytest.fixture()
def cleanup(base_url: str, token: str):
    config = _RedactedHubConfig(base_url=base_url, token=token).resolve(env={})
    created: list[tuple[str, str]] = []

    def track(target_repo: str, prefix: str) -> str:
        branch = f'{prefix}/{uuid.uuid4().hex[:8]}'
        created.append((target_repo, branch))
        return branch

    yield track
    for target_repo, branch in created:
        delete_branch(config, target_repo, branch, missing_ok=True)


def _config(base_url: str, token: str, **kwargs) -> HubConfig:
    return _RedactedHubConfig(
        base_url=base_url, token=token, connect_timeout=10.0, read_timeout=60.0, **kwargs
    ).resolve(env={})


@pytest.fixture()
def recorded(monkeypatch):
    """只记录方法与路径，不读取或输出请求头、查询串、响应正文。"""
    paths: list[tuple[str, str]] = []
    original = httpx.AsyncClient.send

    async def observe(self, request, *args, **kwargs):
        response = await original(self, request, *args, **kwargs)
        paths.append((request.method, urlsplit(str(request.url)).path))
        return response

    monkeypatch.setattr(httpx.AsyncClient, 'send', observe)
    return paths


def test_real_large_regular_blob_cache_hits_second_target_and_lfs_dir_alone_does_not(
    base_url, token, repo, cleanup, tmp_path, recorded
):
    branch = cleanup(repo, 'cache-e2e')
    content = b'0123456789abcdef' * (128 * 1024 + 1)  # 2 MiB + 16 bytes：> 1 MiB 且 < 10 MiB
    assert 1024 * 1024 < len(content) < 10 * 1024 * 1024
    source = tmp_path / 'large.txt'
    source.write_bytes(content)
    uploaded = sync_upload(
        _config(base_url, token),
        repo,
        branch,
        {'data/large.txt': source},
        message='cache e2e: regular large blob',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    assert uploaded.uploaded == 0 and uploaded.bytes_sent == 0

    cache_dir = tmp_path / 'cache'
    shared = _config(base_url, token, cache_dir=cache_dir)
    first = tmp_path / 'first'
    recorded.clear()
    inmind_hub.download(shared, repo, branch, first)
    raw_path = f'/api/v1/repos/{repo}/raw/data/large.txt'
    assert [path for method, path in recorded if method == 'GET' and path == raw_path] == [raw_path]
    assert (first / 'data' / 'large.txt').read_bytes() == content
    blob_sha = hashlib.sha1(f'blob {len(content)}\0'.encode() + content).hexdigest()
    cached = RegularFileCache(cache_dir, 1, 1).object_path(blob_sha)
    assert cached.read_bytes() == content

    recorded.clear()
    second = tmp_path / 'second'
    inmind_hub.download(shared, repo, branch, second)
    assert not [path for method, path in recorded if method == 'GET' and path == raw_path]
    assert (second / 'data' / 'large.txt').read_bytes() == content
    assert cached.read_bytes() == content
    assert not os.path.samefile(cached, second / 'data' / 'large.txt')

    # 只填 cache_lfs_dir、不填 cache_dir：不启用普通文件缓存，仍真实请求 raw。
    lfs_only_dir = tmp_path / 'lfs-only'
    lfs_only = _config(base_url, token, cache_lfs_dir=lfs_only_dir)
    third = tmp_path / 'third'
    recorded.clear()
    inmind_hub.download(lfs_only, repo, branch, third)
    assert [path for method, path in recorded if method == 'GET' and path == raw_path] == [raw_path]
    assert (third / 'data' / 'large.txt').read_bytes() == content
    assert not lfs_only_dir.exists()


def test_real_lfs_cache_dir_isolated_and_lfs_entity_hits_second_target(
    base_url, token, lfs_repo, cleanup, tmp_path, recorded
):
    branch = cleanup(lfs_repo, 'cache-e2e-lfs')
    content = bytes(range(256)) * 256 + uuid.uuid4().bytes
    source = tmp_path / 'sample.png'
    source.write_bytes(content)
    uploaded = sync_upload(
        _config(base_url, token),
        lfs_repo,
        branch,
        {'images/sample.png': source},
        message='cache e2e: lfs entity',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    assert uploaded.uploaded == 1

    general_dir = tmp_path / 'general'
    lfs_dir = tmp_path / 'lfs-cache'
    config = _config(base_url, token, cache_dir=general_dir, cache_lfs_dir=lfs_dir)
    oid = hashlib.sha256(content).hexdigest()
    raw_path = f'/api/v1/repos/{lfs_repo}/raw/images/sample.png'
    batch_path = f'/{lfs_repo}.git/info/lfs/objects/batch'

    recorded.clear()
    first = tmp_path / 'first'
    inmind_hub.download(config, lfs_repo, branch, first)
    assert (first / 'images' / 'sample.png').read_bytes() == content
    cached = lfs_dir / 'objects' / oid[:2] / oid
    assert cached.read_bytes() == content
    assert not (general_dir / 'objects' / oid[:2] / oid).exists()
    assert not (lfs_dir / 'regular').exists()
    assert any(method == 'POST' and path == batch_path for method, path in recorded)
    first_entity_gets = [path for method, path in recorded if method == 'GET' and not path.startswith('/api/v1/')]
    assert first_entity_gets  # 首次真实下载 LFS 实体（可能是签名存储路径）

    recorded.clear()
    second = tmp_path / 'second'
    inmind_hub.download(config, lfs_repo, branch, second)
    assert (second / 'images' / 'sample.png').read_bytes() == content
    assert not os.path.samefile(cached, second / 'images' / 'sample.png')
    # 每个新目标仍需解析元数据/Batch 并取小 pointer，但不再 GET LFS 实体，直接命中独立 LFS 目录。
    assert any(method == 'GET' and path == raw_path for method, path in recorded)
    assert [path for method, path in recorded if method == 'GET' and not path.startswith('/api/v1/')] == []
    # 树元数据缓存允许落在显式配置的 cache_dir；LFS 实体和普通对象缓存仍不得混入该目录。
    assert not (general_dir / 'objects').exists()
    assert not (general_dir / 'regular').exists()
    assert (general_dir / 'trees').is_dir()
