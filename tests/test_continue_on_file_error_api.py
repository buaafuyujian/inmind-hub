"""continue_on_file_error 公开 API：参数透传、结果类型与门面集成。"""

from __future__ import annotations

import re

import pytest

import inmind_hub
from inmind_hub import aio, api
from inmind_hub.committer.base import CommitOutcome, CommitRequest
from inmind_hub.config import HubConfig
from inmind_hub.results import FileFailure

COMMIT = 'a' * 40
TOKEN = 'fake-gitea-secret'
API = '/api/v1/repos/owner/repo'
RAW_RE = re.compile(r'/api/v1/repos/owner/repo/raw/')
PAYLOAD = b'x' * 64
BLOB_SHA = '2036367ceafc6ad317a509db8f6b9c2773f731e0'
AUTHOR = ('tester', 'tester@example.com')


def make_config(httpserver, **kwargs):
    return HubConfig(base_url=httpserver.url_for('/'), token=TOKEN, **kwargs).resolve(env={})


def expect_branch(httpserver):
    httpserver.expect_request(f'{API}/branches/main').respond_with_json({'name': 'main', 'commit': {'id': COMMIT}})


def expect_dir(httpserver, files):
    httpserver.expect_request(f'{API}/contents/dir', query_string={'ref': COMMIT}).respond_with_json(
        [
            {'name': name.rsplit('/', 1)[-1], 'path': name, 'type': 'file', 'size': len(PAYLOAD), 'sha': BLOB_SHA}
            for name in files
        ]
    )


class RecordingCommitter:
    def __init__(self):
        self.requests: list[CommitRequest] = []

    def supports_mode(self, mode):
        return True

    def commit(self, request):
        self.requests.append(request)
        return CommitOutcome(commit_sha='c' * 40, base_commit='b' * 40, created=False)


def test_public_result_types_and_parameter_defaults(tmp_path):
    failure = FileFailure(path='a.txt', error=ValueError('bad'))
    result = inmind_hub.DownloadResult(
        [inmind_hub.DownloadedFile('ok.txt', tmp_path / 'ok.txt', 1)], failures=[failure]
    )
    assert isinstance(result, list)
    assert [item.path for item in result] == ['ok.txt']
    assert result.failures == (failure,)
    assert inmind_hub.UploadOutcome('c' * 40, None, True, 0, 0, 0).failures == ()
    assert inmind_hub.DownloadRequest(HubConfig(), 'owner/repo', directory=tmp_path).continue_on_file_error is False
    assert inmind_hub.DownloadBuilder()._continue_on_file_error is False
    assert (
        inmind_hub.DownloadBuilder()
        .config(HubConfig(base_url='https://example.test'))
        .repo('owner/repo')
        .directory(tmp_path)
        .continue_on_file_error()
        .build()
        .continue_on_file_error
        is True
    )
    with pytest.raises(TypeError, match='continue_on_file_error'):
        inmind_hub.DownloadBuilder().continue_on_file_error('yes')  # type: ignore[arg-type]
    with pytest.raises(TypeError, match='continue_on_file_error'):
        aio.coerce_download_request(HubConfig(), 'owner/repo', directory=tmp_path, continue_on_file_error=1)  # type: ignore[arg-type]


async def test_public_download_reports_missing_path_and_keeps_success(httpserver, tmp_path):
    expect_branch(httpserver)
    expect_dir(httpserver, ['dir/good.json'])
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)

    result = await inmind_hub.download_async(
        make_config(httpserver),
        'owner/repo',
        'main',
        tmp_path,
        paths=['dir/missing.json', 'dir/good.json', 'dir/missing2.json'],
        continue_on_file_error=True,
    )

    assert isinstance(result, inmind_hub.DownloadResult)
    assert [item.path for item in result] == ['dir/good.json']
    assert (tmp_path / 'dir' / 'good.json').read_bytes() == PAYLOAD
    assert [(f.path, type(f.error).__name__) for f in result.failures] == [
        ('dir/missing.json', 'RepositoryFileNotFound'),
        ('dir/missing2.json', 'RepositoryFileNotFound'),
    ]
    assert result.failures[0].error.code == 'GITEA_FILE_NOT_FOUND'


def test_sync_client_download_forwards_continue_flag(httpserver, tmp_path):
    expect_branch(httpserver)
    expect_dir(httpserver, ['dir/good.json'])
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    client = inmind_hub.Client(make_config(httpserver))
    result = client.download(
        'owner/repo',
        'main',
        tmp_path,
        paths=['dir/good.json', 'dir/missing.json'],
        continue_on_file_error=True,
    )
    assert [item.path for item in result] == ['dir/good.json']
    assert [f.path for f in result.failures] == ['dir/missing.json']


async def test_async_client_download_forwards_continue_flag(httpserver, tmp_path):
    expect_branch(httpserver)
    expect_dir(httpserver, ['dir/good.json'])
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    async with inmind_hub.AsyncClient(make_config(httpserver)) as client:
        result = await client.download_async(
            'owner/repo',
            'main',
            tmp_path,
            paths=['dir/good.json', 'dir/missing.json'],
            continue_on_file_error=True,
        )
    assert [item.path for item in result] == ['dir/good.json']
    assert [f.path for f in result.failures] == ['dir/missing.json']


def test_public_upload_returns_failures_and_committer_gets_success_subset(httpserver, tmp_path):
    good = tmp_path / 'good.txt'
    good.write_bytes(b'good')
    committer = RecordingCommitter()
    outcome = inmind_hub.upload(
        make_config(httpserver),
        'owner/repo',
        'out',
        {'good.txt': good, 'missing.txt': tmp_path / 'missing.txt'},
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        committer=committer,
        continue_on_file_error=True,
    )
    assert [item.path for item in committer.requests[0].files] == ['good.txt']
    assert [(f.path, type(f.error).__name__) for f in outcome.failures] == [('missing.txt', 'ValueError')]


async def test_upload_directory_and_builder_request_continue(httpserver, tmp_path):
    root = tmp_path / 'input'
    root.mkdir()
    (root / 'a.txt').write_bytes(b'a')
    committer = RecordingCommitter()
    request = (
        inmind_hub.UploadBuilder(make_config(httpserver))
        .repo('owner/repo')
        .branch('out')
        .files({'a.txt': root / 'a.txt', 'missing.txt': root / 'missing.txt'})
        .message('publish')
        .author(*AUTHOR)
        .committer(committer)
        .continue_on_file_error()
        .build()
    )
    assert request.continue_on_file_error is True
    async with inmind_hub.AsyncClient(make_config(httpserver)) as client:
        outcome = await client.upload_async(request)
    assert [f.path for f in outcome.failures] == ['missing.txt']
    assert [item.path for item in committer.requests[0].files] == ['a.txt']

    committer2 = RecordingCommitter()
    outcome2 = await inmind_hub.upload_directory_async(
        make_config(httpserver),
        'owner/repo',
        'out',
        root,
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        committer=committer2,
        continue_on_file_error=True,
    )
    assert outcome2.failures == ()
    assert any(item.path == 'a.txt' for item in committer2.requests[0].files)
    assert api.upload is inmind_hub.upload
