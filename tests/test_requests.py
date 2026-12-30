"""请求对象与参数归一化测试。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pytest_httpserver import HTTPServer

import inmind_hub
from inmind_hub.committer.base import CommitOutcome
from inmind_hub.config import HubConfig
from inmind_hub.requests import (
    DownloadRequest,
    UploadRequest,
    coerce_download_request,
    coerce_upload_request,
)

COMMIT = 'a' * 40
TOKEN = 'fake-gitea-secret'
API = '/api/v1/repos/owner/repo'
RAW_RE = re.compile(r'/api/v1/repos/owner/repo/raw/')
PAYLOAD = b'x' * 64
BLOB_SHA = '2036367ceafc6ad317a509db8f6b9c2773f731e0'  # PAYLOAD 对应的 Git blob SHA-1
AUTHOR = ('inmind-hub test', 'test@inmind-hub.local')


def make_config(server: HTTPServer, **kwargs: object) -> HubConfig:
    return HubConfig(base_url=server.url_for('/'), token=TOKEN, **kwargs).resolve(env={})  # type: ignore[arg-type]


def expect_branch_and_file(server: HTTPServer) -> None:
    server.expect_request(f'{API}/branches/main').respond_with_json({'name': 'main', 'commit': {'id': COMMIT}})
    server.expect_request(f'{API}/git/trees/{COMMIT}', query_string={'recursive': 'true'}).respond_with_json(
        {
            'sha': COMMIT,
            'tree': [{'path': 'dir/f.json', 'type': 'blob', 'mode': '100644', 'size': len(PAYLOAD), 'sha': BLOB_SHA}],
            'truncated': False,
        }
    )


class FakeCommitter:
    def __init__(self) -> None:
        self.requests: list = []

    def commit(self, request):
        self.requests.append(request)
        return CommitOutcome(commit_sha='c' * 40, base_commit='b' * 40, created=True)


def test_coerce_download_from_positional(httpserver, tmp_path):
    cfg = make_config(httpserver)
    paths = ['a.json']

    request = coerce_download_request(cfg, 'owner/repo', 'main', tmp_path, paths, None, None)

    assert request.config is cfg
    assert request.repo == 'owner/repo'
    assert request.branch == 'main'
    assert request.directory == tmp_path
    assert request.paths is paths
    assert request.progress is None
    assert request.provider is None


def test_coerce_download_from_request_object_passthrough(httpserver, tmp_path):
    request = DownloadRequest(config=make_config(httpserver), repo='owner/repo', branch='main', directory=tmp_path)
    assert coerce_download_request(request, None, None, None, None, None, None) is request


def test_coerce_download_request_object_rejects_extras(httpserver, tmp_path):
    request = DownloadRequest(config=make_config(httpserver), repo='owner/repo', branch='main', directory=tmp_path)
    with pytest.raises(TypeError, match='不得再传其他参数.*repo'):
        coerce_download_request(request, 'owner/repo', None, None, None, None, None)


@pytest.mark.parametrize(
    ('repo', 'branch', 'directory', 'missing'),
    [
        (None, 'main', 'dest', 'repo'),
        ('owner/repo', 'main', None, 'directory'),
        ('owner/repo', None, None, 'directory'),
    ],
)
def test_coerce_download_requires_fields(httpserver, repo, branch, directory, missing):
    with pytest.raises(TypeError, match=f'缺少必填参数: {missing}'):
        coerce_download_request(make_config(httpserver), repo, branch, directory, None, None, None)


def test_coerce_download_allows_default_branch_or_direct_commit(httpserver, tmp_path):
    cfg = make_config(httpserver)
    default = coerce_download_request(cfg, 'owner/repo', None, tmp_path, None, None, None)
    assert default.branch is None and default.commit is None
    sha = 'A' * 40
    direct = coerce_download_request(cfg, 'owner/repo', directory=tmp_path, commit=sha)
    assert direct.branch is None and direct.commit == sha.lower()
    request = DownloadRequest(config=cfg, repo='owner/repo', directory=tmp_path, commit=sha)
    normalized = coerce_download_request(request, None, None, None, None, None, None)
    assert normalized is not request and normalized.commit == sha.lower()


@pytest.mark.parametrize('commit', ['abc123', 'g' * 40, 'a' * 39, 'a' * 41, ''])
def test_coerce_download_rejects_nonfull_or_nonhex_commit(httpserver, tmp_path, commit):
    with pytest.raises(ValueError, match='commit'):
        coerce_download_request(make_config(httpserver), 'owner/repo', directory=tmp_path, commit=commit)


def test_coerce_download_rejects_branch_and_commit_together(httpserver, tmp_path):
    with pytest.raises(ValueError, match='只能指定一个'):
        coerce_download_request(make_config(httpserver), 'owner/repo', 'main', tmp_path, None, None, None, 'a' * 40)


def coerce_upload(config, files, mode='commit', **kwargs):
    return coerce_upload_request(
        config,
        'owner/repo',
        'out',
        files,
        'publish',
        AUTHOR[0],
        AUTHOR[1],
        mode,
        policy=kwargs.get('policy'),
        gitattributes_content=None,
        committer=None,
        progress=None,
    )


def test_coerce_upload_from_positional(httpserver, tmp_path):
    cfg = make_config(httpserver)
    files = {'note.txt': tmp_path / 'note.txt'}

    request = coerce_upload(cfg, files)

    assert request.config is cfg
    assert request.branch == 'out'
    assert request.mode == 'commit'
    assert request.policy is inmind_hub.GitattributesPolicy.AUTO
    assert request.files is files


@pytest.mark.parametrize('mode', [None, 'commit', inmind_hub.UploadMode.COMMIT])
def test_coerce_upload_accepts_string_enum_and_default(httpserver, tmp_path, mode):
    request = coerce_upload(make_config(httpserver), {'note.txt': tmp_path / 'note.txt'}, mode=mode)

    assert request.mode is inmind_hub.UploadMode.COMMIT


def upload_request(server, tmp_path, **kwargs):
    return UploadRequest(
        config=make_config(server),
        repo='owner/repo',
        branch='out',
        files={'note.txt': tmp_path / 'note.txt'},
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        **kwargs,
    )


def test_coerce_upload_from_request_object_passthrough(httpserver, tmp_path):
    request = upload_request(httpserver, tmp_path)
    assert (
        coerce_upload_request(
            request,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            policy=None,
            gitattributes_content=None,
            committer=None,
            progress=None,
        )
        is request
    )


def test_coerce_upload_request_object_rejects_extras(httpserver, tmp_path):
    request = upload_request(httpserver, tmp_path)
    with pytest.raises(TypeError, match='不得再传其他参数.*policy'):
        coerce_upload_request(
            request,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            policy=inmind_hub.GitattributesPolicy.AUTO,
            gitattributes_content=None,
            committer=None,
            progress=None,
        )


def test_coerce_upload_requires_files(httpserver):
    with pytest.raises(TypeError, match='缺少必填参数: files'):
        coerce_upload(make_config(httpserver), None)


@pytest.mark.parametrize('mode', ['overlay', inmind_hub.UploadMode.OVERLAY])
def test_coerce_upload_accepts_overlay(httpserver, mode):
    request = coerce_upload(make_config(httpserver), {'note.txt': Path('note.txt')}, mode=mode)
    assert request.mode is inmind_hub.UploadMode.OVERLAY


@pytest.mark.parametrize('mode', ['orphan', inmind_hub.UploadMode.ORPHAN])
def test_coerce_upload_accepts_orphan(httpserver, mode):
    request = coerce_upload(make_config(httpserver), {'note.txt': Path('note.txt')}, mode=mode)
    assert request.mode is inmind_hub.UploadMode.ORPHAN


def test_upload_mode_exposes_only_the_three_new_names():
    assert [(item.name, item.value) for item in inmind_hub.UploadMode] == [
        ('COMMIT', 'commit'),
        ('OVERLAY', 'overlay'),
        ('ORPHAN', 'orphan'),
    ]


@pytest.mark.parametrize('mode', ['replace', 'merge'])
def test_coerce_upload_rejects_legacy_mode_names(httpserver, tmp_path, mode):
    with pytest.raises(ValueError, match='支持 mode="commit"、"overlay" 或 "orphan"'):
        coerce_upload(make_config(httpserver), {'note.txt': tmp_path / 'note.txt'}, mode=mode)


def test_coerce_upload_rejects_unknown_mode(httpserver, tmp_path):
    with pytest.raises(ValueError, match='不支持的上传模式'):
        coerce_upload(make_config(httpserver), {'note.txt': tmp_path / 'note.txt'}, mode='invalid-mode')


def test_sync_download_with_request_object(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    expect_branch_and_file(httpserver)
    request = DownloadRequest(config=make_config(httpserver), repo='owner/repo', branch='main', directory=tmp_path)

    results = inmind_hub.download(request)

    assert [r.path for r in results] == ['dir/f.json']
    assert (tmp_path / 'dir/f.json').read_bytes() == PAYLOAD


async def test_async_download_with_request_object(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    expect_branch_and_file(httpserver)
    request = DownloadRequest(config=make_config(httpserver), repo='owner/repo', branch='main', directory=tmp_path)

    results = await inmind_hub.download_async(request)

    assert [r.path for r in results] == ['dir/f.json']


def test_sync_upload_with_request_object(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    fake = FakeCommitter()
    request = upload_request(httpserver, tmp_path, committer=fake)

    outcome = inmind_hub.upload(request)

    assert outcome.commit_sha == 'c' * 40
    assert len(fake.requests) == 1


async def test_async_upload_with_request_object(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    fake = FakeCommitter()
    request = upload_request(httpserver, tmp_path, committer=fake)

    outcome = await inmind_hub.upload_async(request)

    assert outcome.commit_sha == 'c' * 40
    assert len(fake.requests) == 1


def test_facade_request_object_rejects_extras(httpserver, tmp_path):
    request = DownloadRequest(config=make_config(httpserver), repo='owner/repo', branch='main', directory=tmp_path)
    with pytest.raises(TypeError, match='不得再传其他参数'):
        inmind_hub.download(request, 'owner/repo')
