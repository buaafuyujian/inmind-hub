"""Gitea 上传提交后端测试：本地 HTTP 服务覆盖快照与提交结果探测。"""

from __future__ import annotations

import pytest

from inmind_hub.committer import RepoSnapshot
from inmind_hub.config import HubConfig
from inmind_hub.errors import (
    DatasetRepositoryNotFound,
    GiteaAuthenticationError,
    GiteaInvalidResponse,
    GiteaPermissionDenied,
)
from inmind_hub.providers import GiteaCommitBackend

MAIN_HEAD = 'a' * 40
OLD_HEAD = 'b' * 40
CANDIDATE = 'c' * 40


def _config(base_url: str = 'http://gitea.local') -> HubConfig:
    return HubConfig(base_url=base_url, token='tk', connect_timeout=1.0, read_timeout=1.0)


# ---------------------------------------------------------------------------
# 仓库快照与提交结果探测（pytest-httpserver 本地服务，不经外网）
# ---------------------------------------------------------------------------


def _rest_api(server) -> GiteaCommitBackend:
    return GiteaCommitBackend(_config(base_url=f'http://127.0.0.1:{server.port}'))


def test_rest_snapshot_full(threaded_server):
    server = threaded_server
    server.expect_request('/api/v1/repos/fyjuser/fyj-test').respond_with_json(
        {'default_branch': 'main', 'empty': False}
    )
    server.expect_request('/api/v1/repos/fyjuser/fyj-test/branches/main').respond_with_json(
        {'commit': {'id': MAIN_HEAD}}
    )
    server.expect_request('/api/v1/repos/fyjuser/fyj-test/branches/dataset-v1').respond_with_json(
        {'commit': {'id': OLD_HEAD}}
    )

    snapshot = _rest_api(server).snapshot('fyjuser/fyj-test', 'dataset-v1')
    assert snapshot == RepoSnapshot(
        default_branch='main', base_commit=MAIN_HEAD, target_exists=True, target_head=OLD_HEAD
    )


def test_rest_snapshot_new_branch(threaded_server):
    server = threaded_server
    server.expect_request('/api/v1/repos/fyjuser/fyj-test').respond_with_json(
        {'default_branch': 'main', 'empty': False}
    )
    server.expect_request('/api/v1/repos/fyjuser/fyj-test/branches/main').respond_with_json(
        {'commit': {'id': MAIN_HEAD}}
    )
    server.expect_request('/api/v1/repos/fyjuser/fyj-test/branches/dataset-v1').respond_with_json({}, status=404)

    snapshot = _rest_api(server).snapshot('fyjuser/fyj-test', 'dataset-v1')
    assert snapshot.target_exists is False
    assert snapshot.target_head is None


def test_rest_snapshot_empty_repo(threaded_server):
    server = threaded_server
    server.expect_request('/api/v1/repos/fyjuser/fyj-test').respond_with_json({'default_branch': 'main', 'empty': True})
    snapshot = _rest_api(server).snapshot('fyjuser/fyj-test', 'dataset-v1')
    assert snapshot.base_commit is None
    assert snapshot.target_exists is False
    assert snapshot.target_head is None


@pytest.mark.parametrize(
    'status, expected',
    [
        (401, GiteaAuthenticationError),
        (403, GiteaPermissionDenied),
        (404, DatasetRepositoryNotFound),
    ],
)
def test_rest_repo_error_mapping(threaded_server, status, expected):
    server = threaded_server
    server.expect_request('/api/v1/repos/fyjuser/fyj-test').respond_with_json({}, status=status)
    with pytest.raises(expected):
        _rest_api(server).snapshot('fyjuser/fyj-test', 'dataset-v1')


def test_rest_snapshot_invalid_json(threaded_server):
    server = threaded_server
    server.expect_request('/api/v1/repos/fyjuser/fyj-test').respond_with_data('not json', status=200)
    with pytest.raises(GiteaInvalidResponse):
        _rest_api(server).snapshot('fyjuser/fyj-test', 'dataset-v1')

    server.clear()
    server.expect_request('/api/v1/repos/fyjuser/fyj-test').respond_with_json(['not', 'dict'])
    with pytest.raises(GiteaInvalidResponse):
        _rest_api(server).snapshot('fyjuser/fyj-test', 'dataset-v1')


def test_rest_snapshot_bad_commit_shape(threaded_server):
    server = threaded_server
    server.expect_request('/api/v1/repos/fyjuser/fyj-test').respond_with_json(
        {'default_branch': 'main', 'empty': False}
    )
    server.expect_request('/api/v1/repos/fyjuser/fyj-test/branches/main').respond_with_json(
        {'commit': {'id': 'not-a-sha'}}
    )
    with pytest.raises(GiteaInvalidResponse):
        _rest_api(server).snapshot('fyjuser/fyj-test', 'dataset-v1')


def test_remote_tree_and_file_for_merge(threaded_server):
    server = threaded_server
    server.expect_request(
        f'/api/v1/repos/fyjuser/fyj-test/git/trees/{OLD_HEAD}', query_string={'recursive': 'true'}
    ).respond_with_json(
        {
            'tree': [
                {'path': 'keep.txt', 'mode': '100644', 'type': 'blob', 'sha': '1' * 40},
                {'path': 'nested/link', 'mode': '120000', 'type': 'blob', 'sha': '2' * 40},
                {'path': 'vendor', 'mode': '160000', 'type': 'commit', 'sha': '3' * 40},
                {'path': 'dir', 'mode': '040000', 'type': 'tree', 'sha': '4' * 40},
            ],
            'truncated': False,
        }
    )
    server.expect_request(
        '/api/v1/repos/fyjuser/fyj-test/raw/.gitattributes', query_string={'ref': OLD_HEAD}
    ).respond_with_data('*.png filter=lfs diff=lfs merge=lfs -text\n', content_type='text/plain')
    backend = _rest_api(server)

    entries = backend.remote_tree('fyjuser/fyj-test', OLD_HEAD)
    assert [(entry.path, entry.mode, entry.sha) for entry in entries] == [
        ('keep.txt', 0o100644, '1' * 40),
        ('nested/link', 0o120000, '2' * 40),
        ('vendor', 0o160000, '3' * 40),
    ]
    assert (
        backend.remote_file('fyjuser/fyj-test', OLD_HEAD, '.gitattributes')
        == b'*.png filter=lfs diff=lfs merge=lfs -text\n'
    )


def test_remote_file_rejects_html_error_page(threaded_server):
    server = threaded_server
    server.expect_request(
        '/api/v1/repos/fyjuser/fyj-test/raw/.gitattributes', query_string={'ref': OLD_HEAD}
    ).respond_with_data('<html>login required</html>', content_type='text/html; charset=utf-8')
    with pytest.raises(GiteaInvalidResponse, match='响应格式无效'):
        _rest_api(server).remote_file('fyjuser/fyj-test', OLD_HEAD, '.gitattributes')


def test_remote_tree_rejects_truncated_response(threaded_server):
    server = threaded_server
    server.expect_request(
        f'/api/v1/repos/fyjuser/fyj-test/git/trees/{OLD_HEAD}', query_string={'recursive': 'true'}
    ).respond_with_json({'tree': [], 'truncated': True})
    with pytest.raises(GiteaInvalidResponse, match='完整且未截断'):
        _rest_api(server).remote_tree('fyjuser/fyj-test', OLD_HEAD)


async def test_probe_head_and_parent(threaded_server):
    """200 响应分别返回分支头比较结果和合法父 SHA。"""
    server = threaded_server
    server.expect_request('/api/v1/repos/fyjuser/fyj-test/branches/dataset-v1').respond_with_json(
        {'commit': {'id': CANDIDATE}}
    )
    server.expect_request(f'/api/v1/repos/fyjuser/fyj-test/git/commits/{CANDIDATE}').respond_with_json(
        {'parents': [{'sha': MAIN_HEAD}]}
    )
    backend = _rest_api(server)

    assert await backend.head_equals('fyjuser/fyj-test', 'dataset-v1', CANDIDATE) is True
    assert await backend.head_equals('fyjuser/fyj-test', 'dataset-v1', OLD_HEAD) is False
    assert await backend.commit_parent('fyjuser/fyj-test', CANDIDATE) == MAIN_HEAD


@pytest.mark.parametrize('status', [401, 403, 404, 500])
async def test_probe_non_200_returns_safe_default(threaded_server, status):
    """所有非 200 响应均按未落地、无父处理，不抛 REST 异常。"""
    server = threaded_server
    server.expect_request('/api/v1/repos/fyjuser/fyj-test/branches/dataset-v1').respond_with_json({}, status=status)
    server.expect_request(f'/api/v1/repos/fyjuser/fyj-test/git/commits/{CANDIDATE}').respond_with_json(
        {}, status=status
    )
    backend = _rest_api(server)

    assert await backend.head_equals('fyjuser/fyj-test', 'dataset-v1', CANDIDATE) is None
    assert await backend.commit_parent('fyjuser/fyj-test', CANDIDATE) is None


@pytest.mark.parametrize('payload', ['not json', '[]', '{}', '{"commit": {}}'])
async def test_probe_invalid_head_json_returns_unknown(threaded_server, payload):
    """非法 JSON 与不完整分支结构均不会误判提交已落地。"""
    server = threaded_server
    server.expect_request('/api/v1/repos/fyjuser/fyj-test/branches/dataset-v1').respond_with_data(
        payload, status=200, content_type='application/json'
    )

    assert await _rest_api(server).head_equals('fyjuser/fyj-test', 'dataset-v1', CANDIDATE) is None


@pytest.mark.parametrize(
    'payload',
    [
        'not json',
        '[]',
        '{}',
        '{"parents": null}',
        '{"parents": []}',
        '{"parents": [null]}',
        '{"parents": [{}]}',
        '{"parents": [{"sha": "not-a-sha"}]}',
    ],
)
async def test_probe_invalid_parent_json_returns_empty(threaded_server, payload):
    """非法 JSON、父列表结构及父 SHA 均按无父信息处理。"""
    server = threaded_server
    server.expect_request(f'/api/v1/repos/fyjuser/fyj-test/git/commits/{CANDIDATE}').respond_with_data(
        payload, status=200, content_type='application/json'
    )

    assert await _rest_api(server).commit_parent('fyjuser/fyj-test', CANDIDATE) is None
