"""包级公开面（C16）测试：同步/异步双入口、sync shim 兼容、事件循环守卫。

计划 C16 验收：同步/异步双入口各跑通完整下载 + 上传；事件循环嵌套
给出明确错误。下载双入口经真实 HTTP 服务（pytest-httpserver）跑通，
上传双入口注入 FakeCommitter 离线跑通（提交阶段决策已有
test_upload_orchestrate.py 全覆盖，这里只验证门面接线）。
"""

from __future__ import annotations

import re

import pytest
from pytest_httpserver import HTTPServer

import inmind_hub
from inmind_hub import aio, api
from inmind_hub.committer.base import CommitOutcome
from inmind_hub.config import HubConfig
from inmind_hub.providers import FileEntry, GiteaProvider

COMMIT = 'a' * 40
TOKEN = 'fake-gitea-secret'
RAW_RE = re.compile(r'/api/v1/repos/owner/repo/raw/')
PAYLOAD = b'x' * 64
AUTHOR = ('inmind-hub test', 'test@inmind-hub.local')


def make_config(server: HTTPServer, **kwargs: object) -> HubConfig:
    return HubConfig(base_url=server.url_for('/'), token=TOKEN, **kwargs).resolve(env={})  # type: ignore[arg-type]


def entry(path: str, size: int) -> FileEntry:
    return FileEntry(name=path.rsplit('/', 1)[-1], path=path, is_directory=False, size=size)


class FakeCommitter:
    """离线提交缝：直接返回成功结果，不经任何网络。"""

    def __init__(self) -> None:
        self.requests: list = []

    def commit(self, request):
        self.requests.append(request)
        return CommitOutcome(commit_sha='c' * 40, base_commit='b' * 40, created=True)


# ---------------------------------------------------------------------------
# 公开面冻结：包级导出与实现同对象（薄门面，不是包装副本）
# ---------------------------------------------------------------------------


def test_public_surface_frozen():
    """__all__ 内每个名字都可导入，且包级入口就是 api/aio 里的原函数。"""
    for name in inmind_hub.__all__:
        assert hasattr(inmind_hub, name), f'公开面缺少: {name}'
    assert inmind_hub.upload is api.upload
    assert inmind_hub.download is api.download
    assert inmind_hub.upload_async is aio.upload_async
    assert inmind_hub.download_async is aio.download_async


def test_sync_module_shim_keeps_working():
    """C15 的 inmind_hub.sync 调用方不断链（e2e 仍在用这条路径）。"""
    from inmind_hub import sync

    assert sync.upload is inmind_hub.upload
    assert sync.download is inmind_hub.download


# ---------------------------------------------------------------------------
# 下载：同步 / 异步双入口各跑通（计划 C16 验收线）
# ---------------------------------------------------------------------------


def test_sync_download_via_package_facade(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(6)]

    results = inmind_hub.download(make_config(httpserver), 'owner/repo', COMMIT, tmp_path, files=files)

    assert [r.path for r in results] == [f'dir/f{i}.json' for i in range(6)]
    for i in range(6):
        assert (tmp_path / 'dir' / f'f{i}.json').read_bytes() == PAYLOAD


async def test_async_download_via_package_facade(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(6)]

    results = await inmind_hub.download_async(make_config(httpserver), 'owner/repo', COMMIT, tmp_path, files=files)

    assert [r.path for r in results] == [f'dir/f{i}.json' for i in range(6)]
    for i in range(6):
        assert (tmp_path / 'dir' / f'f{i}.json').read_bytes() == PAYLOAD


# ---------------------------------------------------------------------------
# 上传：同步 / 异步双入口各跑通（注入 FakeCommitter，离线）
# ---------------------------------------------------------------------------


def test_sync_upload_via_package_facade(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    fake = FakeCommitter()

    outcome = inmind_hub.upload(
        make_config(httpserver),
        'owner/repo',
        'out',
        'publish',
        AUTHOR[0],
        AUTHOR[1],
        {'note.txt': local},
        committer=fake,
    )

    assert outcome.commit_sha == 'c' * 40
    assert outcome.uploaded == 0  # 非 LFS 小文件无实体传输
    assert len(fake.requests) == 1


async def test_async_upload_via_package_facade(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    fake = FakeCommitter()

    outcome = await inmind_hub.upload_async(
        make_config(httpserver),
        'owner/repo',
        'out',
        'publish',
        AUTHOR[0],
        AUTHOR[1],
        {'note.txt': local},
        committer=fake,
    )

    assert outcome.commit_sha == 'c' * 40
    assert len(fake.requests) == 1


# ---------------------------------------------------------------------------
# 事件循环守卫：同步入口在运行中的事件循环里调用给出明确错误
# ---------------------------------------------------------------------------


async def test_sync_facade_rejects_running_loop(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    cfg = make_config(httpserver)
    with pytest.raises(RuntimeError, match='事件循环'):
        inmind_hub.upload(cfg, 'owner/repo', 'out', 'msg', AUTHOR[0], AUTHOR[1], {'note.txt': local})
    with pytest.raises(RuntimeError, match='事件循环'):
        inmind_hub.download(cfg, 'owner/repo', COMMIT, tmp_path)


# ---------------------------------------------------------------------------
# Provider 注入点与生命周期（RepoProvider 协议；缺省 GiteaProvider 由门面关闭）
# ---------------------------------------------------------------------------


class CloseSpyProvider(GiteaProvider):
    def __init__(self, config: HubConfig) -> None:
        super().__init__(config)
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True
        await super().aclose()


async def test_default_provider_created_and_closed(httpserver, tmp_path, monkeypatch):
    """缺省路径：门面自建 GiteaProvider，结束时负责关闭（防连接池泄漏回归）。"""
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    created: list[CloseSpyProvider] = []

    def factory(config: HubConfig) -> CloseSpyProvider:
        provider = CloseSpyProvider(config)
        created.append(provider)
        return provider

    monkeypatch.setattr(aio, 'GiteaBackend', factory)

    results = await inmind_hub.download_async(
        make_config(httpserver), 'owner/repo', COMMIT, tmp_path, files=[entry('f.json', len(PAYLOAD))]
    )

    assert len(created) == 1
    assert created[0].closed is True
    assert results[0].path == 'f.json'


async def test_injected_provider_used_and_not_closed(httpserver, tmp_path):
    """注入路径：调用方持有 provider 生命周期，门面不得关闭。"""
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    provider = CloseSpyProvider(make_config(httpserver))

    results = await inmind_hub.download_async(
        make_config(httpserver),
        'owner/repo',
        COMMIT,
        tmp_path,
        files=[entry('f.json', len(PAYLOAD))],
        provider=provider,
    )

    assert results[0].path == 'f.json'
    assert provider.closed is False
    await provider.aclose()  # 调用方自行收尾
    assert provider.closed is True


def test_sync_facade_accepts_provider(httpserver, tmp_path):
    """同步门面透传 provider 注入点。"""
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    provider = CloseSpyProvider(make_config(httpserver))

    results = inmind_hub.download(
        make_config(httpserver),
        'owner/repo',
        COMMIT,
        tmp_path,
        files=[entry('f.json', len(PAYLOAD))],
        provider=provider,
    )

    assert results[0].path == 'f.json'
    assert provider.closed is False
    import asyncio

    asyncio.run(provider.aclose())


async def test_walk_files_handles_deep_trees_without_python_recursion():
    depth = 1050

    class DeepProvider:
        async def list_files(self, repo, ref, path=''):
            current = 0 if not path else len(path.split('/'))
            if current < depth:
                child = f'd{current}'
                child_path = f'{path}/{child}' if path else child
                return [FileEntry(name=child, path=child_path, is_directory=True)]
            return [FileEntry(name='leaf.txt', path=f'{path}/leaf.txt', is_directory=False, size=1)]

    entries = await aio._walk_files(DeepProvider(), 'owner/repo', COMMIT)
    assert len(entries) == 1
    assert entries[0].path.endswith('/leaf.txt')
    assert len(entries[0].path.split('/')) == depth + 1
