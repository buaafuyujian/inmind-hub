"""下载版本选择：完整提交直下、缺提交映射与默认分支解析。"""

from __future__ import annotations

import re

import pytest
from werkzeug import Response

import inmind_hub
from inmind_hub import aio
from inmind_hub.config import HubConfig
from inmind_hub.errors import CommitNotFound

COMMIT = 'a' * 40
TOKEN = 'fake'
API = '/api/v1/repos/owner/repo'
RAW_RE = re.compile(r'/api/v1/repos/owner/repo/raw/')
PAYLOAD = b'x' * 64
BLOB_SHA = '2036367ceafc6ad317a509db8f6b9c2773f731e0'


def _config(server) -> HubConfig:
    return HubConfig(base_url=server.url_for('/'), token=TOKEN).resolve(env={})


def _expect_tree(server, commit=COMMIT):
    server.expect_request(f'{API}/git/trees/{commit}', query_string={'recursive': 'true'}).respond_with_json(
        {
            'sha': commit,
            'tree': [{'path': 'data/a.txt', 'type': 'blob', 'mode': '100644', 'size': len(PAYLOAD), 'sha': BLOB_SHA}],
            'truncated': False,
        }
    )


async def test_direct_commit_skips_branch_resolution_and_normalizes_case(httpserver, tmp_path):
    _expect_tree(httpserver)
    httpserver.expect_request(f'{API}/git/commits/{COMMIT}').respond_with_json({'sha': COMMIT})
    refs = []

    def raw_handler(request):
        refs.append(request.args.get('ref'))
        return Response(PAYLOAD)

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)

    result = await inmind_hub.download_async(
        _config(httpserver), 'owner/repo', directory=tmp_path, commit=COMMIT.upper()
    )

    assert [item.path for item in result] == ['data/a.txt']
    assert (tmp_path / 'data' / 'a.txt').read_bytes() == PAYLOAD
    assert refs == [COMMIT]  # 未注册 branches 接口；直接按规范化提交取 raw


async def test_missing_full_commit_maps_to_commit_not_found(httpserver, tmp_path):
    missing = 'f' * 40
    httpserver.expect_request(f'{API}/git/commits/{missing}').respond_with_json({'message': 'not found'}, status=404)

    with pytest.raises(CommitNotFound) as info:
        await inmind_hub.download_async(_config(httpserver), 'owner/repo', directory=tmp_path, commit=missing)
    assert info.value.code == 'INMIND_COMMIT_NOT_FOUND'
    assert info.value.path == missing


async def test_omitting_branch_and_commit_resolves_repository_default_branch(httpserver, tmp_path):
    httpserver.expect_request(API).respond_with_json({'default_branch': 'trunk'})
    httpserver.expect_request(f'{API}/branches/trunk').respond_with_json({'name': 'trunk', 'commit': {'id': COMMIT}})
    _expect_tree(httpserver)
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)

    result = await inmind_hub.download_async(_config(httpserver), 'owner/repo', directory=tmp_path)

    assert [item.path for item in result] == ['data/a.txt']
    assert (tmp_path / 'data' / 'a.txt').read_bytes() == PAYLOAD


async def test_default_branch_capability_is_optional_and_not_guessed(tmp_path):
    with pytest.raises(ValueError, match='默认分支'):
        await aio.download_async(
            HubConfig(base_url='http://unused.invalid', token='tk').resolve(env={}),
            'owner/repo',
            directory=tmp_path,
            provider=object(),  # type: ignore[arg-type]
        )
