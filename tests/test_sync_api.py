"""同步下载薄封装测试。"""

from __future__ import annotations

import re

import pytest
from pytest_httpserver import HTTPServer

from inmind_hub import sync
from inmind_hub.config import HubConfig

COMMIT = 'a' * 40
TOKEN = 'fake-gitea-secret'
API = '/api/v1/repos/owner/repo'
RAW_RE = re.compile(r'/api/v1/repos/owner/repo/raw/')
PAYLOAD = b'x' * 64
BLOB_SHA = '2036367ceafc6ad317a509db8f6b9c2773f731e0'  # PAYLOAD 对应的 Git blob SHA-1


def make_config(server: HTTPServer, *, max_workers: int) -> HubConfig:
    return HubConfig(base_url=server.url_for('/'), token=TOKEN, max_workers=max_workers)


def expect_branch(server: HTTPServer) -> None:
    server.expect_request(f'{API}/branches/main').respond_with_json({'name': 'main', 'commit': {'id': COMMIT}})


def expect_tree(server: HTTPServer, paths: list[str]) -> None:
    server.expect_request(f'{API}/git/trees/{COMMIT}', query_string={'recursive': 'true'}).respond_with_json(
        {
            'sha': COMMIT,
            'tree': [
                {'path': path, 'type': 'blob', 'mode': '100644', 'size': len(PAYLOAD), 'sha': BLOB_SHA}
                for path in paths
            ],
            'truncated': False,
        }
    )


def test_sync_download_serial(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    paths = [f'dir/f{i}.json' for i in range(6)]
    expect_branch(httpserver)
    expect_tree(httpserver, paths)

    results = sync.download(make_config(httpserver, max_workers=1), 'owner/repo', 'main', tmp_path)

    assert [r.path for r in results] == paths
    for i in range(6):
        assert (tmp_path / f'dir/f{i}.json').read_bytes() == PAYLOAD


def test_sync_download_resolves_partial_config(httpserver, tmp_path, monkeypatch):
    monkeypatch.setenv('INMIND_HUB_READ_TIMEOUT', '7')
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    expect_branch(httpserver)
    expect_tree(httpserver, ['a.txt'])
    cfg = HubConfig(base_url=httpserver.url_for('/'), token=TOKEN, connect_timeout=5, max_workers=1)

    results = sync.download(cfg, 'owner/repo', 'main', tmp_path)

    assert [result.path for result in results] == ['a.txt']
    assert (tmp_path / 'a.txt').read_bytes() == PAYLOAD


def test_sync_download_concurrent(threaded_server, tmp_path):
    threaded_server.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    paths = [f'dir/f{i}.json' for i in range(30)]
    expect_branch(threaded_server)
    expect_tree(threaded_server, paths)

    results = sync.download(make_config(threaded_server, max_workers=8), 'owner/repo', 'main', tmp_path)

    assert len(results) == 30
    for i in range(30):
        assert (tmp_path / f'dir/f{i}.json').read_bytes() == PAYLOAD


def test_sync_download_walks_tree_when_recursive_tree_is_truncated(httpserver, tmp_path):
    expect_branch(httpserver)
    httpserver.expect_request(f'{API}/git/trees/{COMMIT}', query_string={'recursive': 'true'}).respond_with_json(
        {'sha': COMMIT, 'tree': [], 'truncated': True}
    )
    httpserver.expect_request(f'{API}/contents', query_string={'ref': COMMIT}).respond_with_json(
        [
            {'name': 'images', 'path': 'images', 'type': 'dir'},
            {'name': 'a.txt', 'path': 'a.txt', 'type': 'file', 'size': len(PAYLOAD), 'sha': BLOB_SHA},
        ]
    )
    httpserver.expect_request(f'{API}/contents/images', query_string={'ref': COMMIT}).respond_with_json(
        [{'name': 'b.txt', 'path': 'images/b.txt', 'type': 'file', 'size': len(PAYLOAD), 'sha': BLOB_SHA}]
    )
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)

    results = sync.download(make_config(httpserver, max_workers=1), 'owner/repo', 'main', tmp_path)

    assert {r.path for r in results} == {'a.txt', 'images/b.txt'}
    assert (tmp_path / 'a.txt').exists()
    assert (tmp_path / 'images/b.txt').exists()


async def test_sync_download_rejects_running_loop(httpserver, tmp_path):
    cfg = make_config(httpserver, max_workers=1)
    with pytest.raises(RuntimeError, match='事件循环'):
        sync.download(cfg, 'owner/repo', 'main', tmp_path, paths=[])
