"""sync.py 同步薄封装的测试：asyncio.run 驱动异步实现，不复制逻辑。

覆盖：
- 同步串行（max_workers=1）与同步并发（max_workers>1）端到端；
- files=None 时递归遍历仓库（list_files 单级，封装内逐层展开）；
- 未 resolve 的 config 自动 resolve；
- 已在事件循环中调用时抛 RuntimeError（引导改用异步 API）。
"""

from __future__ import annotations

import re

import pytest
from pytest_httpserver import HTTPServer

from inmind_hub import sync
from inmind_hub.config import HubConfig
from inmind_hub.providers import FileEntry

COMMIT = 'a' * 40
TOKEN = 'fake-gitea-secret'
API = '/api/v1/repos/owner/repo'
RAW_RE = re.compile(r'/api/v1/repos/owner/repo/raw/')
PAYLOAD = b'x' * 64


def entry(path, size):
    return FileEntry(name=path.rsplit('/', 1)[-1], path=path, is_directory=False, size=size)


def make_config(server: HTTPServer, *, max_workers: int) -> HubConfig:
    # 故意不 resolve：sync.download 应自动 resolve（含环境变量合并）
    return HubConfig(base_url=server.url_for('/'), token=TOKEN, max_workers=max_workers)


def test_sync_download_serial(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(6)]
    results = sync.download(make_config(httpserver, max_workers=1), 'owner/repo', COMMIT, tmp_path, files=files)
    assert [r.path for r in results] == [f'dir/f{i}.json' for i in range(6)]
    for i in range(6):
        assert (tmp_path / 'dir' / f'f{i}.json').read_bytes() == PAYLOAD


def test_sync_download_resolves_partial_config(httpserver, tmp_path, monkeypatch):
    """只显式设置连接超时时，其余字段仍从环境与默认值补全。"""
    monkeypatch.setenv('INMIND_HUB_READ_TIMEOUT', '7')
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    cfg = HubConfig(
        base_url=httpserver.url_for('/'),
        token=TOKEN,
        connect_timeout=5,
        max_workers=1,
    )

    results = sync.download(cfg, 'owner/repo', COMMIT, tmp_path, files=[entry('a.txt', len(PAYLOAD))])

    assert [result.path for result in results] == ['a.txt']
    assert (tmp_path / 'a.txt').read_bytes() == PAYLOAD


def test_sync_download_concurrent(threaded_server, tmp_path):
    threaded_server.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(30)]
    results = sync.download(make_config(threaded_server, max_workers=8), 'owner/repo', COMMIT, tmp_path, files=files)
    assert len(results) == 30
    for i in range(30):
        assert (tmp_path / 'dir' / f'f{i}.json').read_bytes() == PAYLOAD


def test_sync_download_walks_tree_when_files_none(httpserver, tmp_path):
    httpserver.expect_request(f'{API}/git/trees/{COMMIT}', query_string={'recursive': 'true'}).respond_with_json(
        {'sha': COMMIT, 'tree': [], 'truncated': True}
    )
    httpserver.expect_request(f'{API}/contents', query_string={'ref': COMMIT}).respond_with_json(
        [
            {'name': 'images', 'path': 'images', 'type': 'dir'},
            {'name': 'a.txt', 'path': 'a.txt', 'type': 'file', 'size': len(PAYLOAD)},
        ]
    )
    httpserver.expect_request(f'{API}/contents/images', query_string={'ref': COMMIT}).respond_with_json(
        [{'name': 'b.txt', 'path': 'images/b.txt', 'type': 'file', 'size': len(PAYLOAD)}]
    )
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)

    results = sync.download(make_config(httpserver, max_workers=1), 'owner/repo', COMMIT, tmp_path)
    assert {r.path for r in results} == {'a.txt', 'images/b.txt'}
    assert (tmp_path / 'a.txt').exists()
    assert (tmp_path / 'images' / 'b.txt').exists()


async def test_sync_download_rejects_running_loop(httpserver, tmp_path):
    cfg = make_config(httpserver, max_workers=1)
    with pytest.raises(RuntimeError, match='事件循环'):
        sync.download(cfg, 'owner/repo', COMMIT, tmp_path, files=[])
