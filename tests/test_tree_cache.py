"""不可变提交树缓存：原子读写、损坏回源、分支隔离与显式 cache_dir 开关。"""

from __future__ import annotations

import hashlib
import json

import inmind_hub
from inmind_hub.aio import download_async
from inmind_hub.config import HubConfig
from inmind_hub.downloader.tree_cache import read_tree_cache, tree_cache_path, write_tree_cache
from inmind_hub.providers import BranchInfo, FileEntry

COMMIT_A = 'a' * 40
COMMIT_B = 'b' * 40
PAYLOAD = b'cached-tree-payload'
BLOB = hashlib.sha1(f'blob {len(PAYLOAD)}\0'.encode() + PAYLOAD).hexdigest()


def _entry(path: str = 'data/a.txt', size: int = len(PAYLOAD)) -> FileEntry:
    return FileEntry(name=path.rsplit('/', 1)[-1], path=path, is_directory=False, size=size, git_sha=BLOB)


class _Provider:
    def __init__(self, server, payload: bytes = PAYLOAD):
        self.url = server.url_for('/raw/data/a.txt')
        self.tree_calls = 0
        self.current = COMMIT_A
        self.payload = payload

    async def get_branch(self, repo: str, branch: str) -> BranchInfo:
        return BranchInfo(branch, self.current)

    async def get_commit(self, repo: str, commit: str) -> str:
        return commit

    async def list_files_recursive(self, repo: str, ref: str) -> list[FileEntry]:
        self.tree_calls += 1
        return [_entry()]

    async def list_files(self, repo: str, ref: str, path: str = '') -> list[FileEntry]:
        raise AssertionError('离线缓存命中不应逐目录查询')

    def file_download_url(self, repo: str, commit: str, path: str):
        return self.url, {}

    async def aclose(self) -> None:
        pass


def _config(server, cache_dir):
    return HubConfig(base_url=server.url_for('/'), token='fake', cache_dir=cache_dir).resolve(env={})


def test_round_trip_and_atomic_write_without_temp_residue(tmp_path):
    path = tree_cache_path(tmp_path, base_url='http://git.example/', repo='owner/repo', commit=COMMIT_A)
    assert write_tree_cache(path, (_entry('b.txt'), _entry('data/a.txt'))) is True
    loaded = read_tree_cache(path)
    assert loaded is not None
    assert [entry.path for entry in loaded] == ['b.txt', 'data/a.txt']
    assert next(path.parent.glob('*.tmp'), None) is None
    payload = json.loads(path.read_text(encoding='utf-8'))
    assert payload['format_version'] == 1
    assert all('url' not in str(row).lower() and 'token' not in str(row).lower() for row in payload['files'])


def test_corrupt_or_invalid_cache_is_a_miss(tmp_path):
    path = tree_cache_path(tmp_path, base_url='http://git.example', repo='owner/repo', commit=COMMIT_A)
    path.parent.mkdir(parents=True)
    path.write_text('{not json', encoding='utf-8')
    assert read_tree_cache(path) is None
    path.write_text(json.dumps({'format_version': 999, 'files': []}), encoding='utf-8')
    assert read_tree_cache(path) is None
    path.write_text(
        json.dumps({'format_version': 1, 'files': [{'name': 'x', 'path': '../x', 'size': 1, 'git_sha': None}]})
    )
    assert read_tree_cache(path) is None
    assert read_tree_cache(tmp_path / 'missing.json') is None


def test_invalid_entries_are_not_written(tmp_path):
    path = tmp_path / 'trees' / 'bad.json'
    bad = FileEntry(name='wrong-name', path='data/a.txt', is_directory=False, size=1, git_sha=BLOB)
    assert write_tree_cache(path, (bad,)) is False
    assert not path.exists()


async def test_cache_dir_reuses_tree_for_pinned_commit_and_explicit_paths(httpserver, tmp_path):
    provider = _Provider(httpserver)
    httpserver.expect_request('/raw/data/a.txt').respond_with_data(PAYLOAD, content_type='application/octet-stream')
    config = _config(httpserver, tmp_path / 'cache')

    first = await inmind_hub.download_async(config, 'owner/repo', 'main', tmp_path / 'one', provider=provider)
    assert [item.path for item in first] == ['data/a.txt']
    assert provider.tree_calls == 1
    cache_file = tree_cache_path(config.cache_dir, base_url=config.base_url, repo='owner/repo', commit=COMMIT_A)
    assert read_tree_cache(cache_file) is not None

    # 新目录、同一提交：树从缓存取，文件内容仍走真实 raw 下载与 Git blob 校验。
    second = await download_async(config, 'owner/repo', directory=tmp_path / 'two', commit=COMMIT_A, provider=provider)
    assert [item.path for item in second] == ['data/a.txt']
    assert (tmp_path / 'two' / 'data' / 'a.txt').read_bytes() == PAYLOAD
    assert provider.tree_calls == 1

    selected = await inmind_hub.download_async(
        config, 'owner/repo', directory=tmp_path / 'three', paths=['data/a.txt'], commit=COMMIT_A, provider=provider
    )
    assert [item.path for item in selected] == ['data/a.txt']
    assert provider.tree_calls == 1


async def test_cache_disabled_when_cache_dir_absent(httpserver, tmp_path):
    provider = _Provider(httpserver)
    httpserver.expect_request('/raw/data/a.txt').respond_with_data(PAYLOAD, content_type='application/octet-stream')
    config = HubConfig(base_url=httpserver.url_for('/'), token='fake').resolve(env={})
    await inmind_hub.download_async(config, 'owner/repo', 'main', tmp_path / 'one', provider=provider)
    await inmind_hub.download_async(config, 'owner/repo', 'main', tmp_path / 'two', provider=provider)
    assert provider.tree_calls == 2
    assert not (tmp_path / 'trees').exists()


async def test_branch_move_uses_new_key_and_old_cache_remains(httpserver, tmp_path):
    provider = _Provider(httpserver)
    httpserver.expect_request('/raw/data/a.txt').respond_with_data(PAYLOAD, content_type='application/octet-stream')
    config = _config(httpserver, tmp_path / 'cache')
    await inmind_hub.download_async(config, 'owner/repo', 'main', tmp_path / 'one', provider=provider)
    provider.current = COMMIT_B
    await inmind_hub.download_async(config, 'owner/repo', 'main', tmp_path / 'two', provider=provider)
    assert provider.tree_calls == 2
    old = tree_cache_path(config.cache_dir, base_url=config.base_url, repo='owner/repo', commit=COMMIT_A)
    new = tree_cache_path(config.cache_dir, base_url=config.base_url, repo='owner/repo', commit=COMMIT_B)
    assert old != new
    assert read_tree_cache(old) is not None and read_tree_cache(new) is not None
    # 再固定旧提交仍能命中旧键，不请求最新分支树。
    await download_async(config, 'owner/repo', directory=tmp_path / 'three', commit=COMMIT_A, provider=provider)
    assert provider.tree_calls == 2
