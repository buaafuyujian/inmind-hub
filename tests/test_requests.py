"""请求对象（DownloadRequest / UploadRequest）与 coerce_* 归一化测试。

覆盖：
- 位置参数形态 → 归一化为请求对象，字段逐一对应；
- 请求对象形态 → 原样返回；再混传其他参数 → TypeError；
- 必填缺失 → TypeError（消息含参数名）；
- policy 哨兵：位置形态缺省回落 AUTO，请求对象形态以对象字段为准；
- 门面（同步/异步 × 上传/下载）接受请求对象形态并跑通真实路径。
"""

from __future__ import annotations

import re

import pytest
from pytest_httpserver import HTTPServer

import inmind_hub
from inmind_hub.committer.base import CommitOutcome
from inmind_hub.config import HubConfig
from inmind_hub.providers import FileEntry
from inmind_hub.requests import (
    DownloadRequest,
    UploadRequest,
    coerce_download_request,
    coerce_upload_request,
)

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
# coerce_download_request
# ---------------------------------------------------------------------------


def test_coerce_download_from_positional(httpserver, tmp_path):
    cfg = make_config(httpserver)
    files = [entry('a.json', 1)]

    request = coerce_download_request(cfg, 'owner/repo', COMMIT, tmp_path, files, None, None)

    assert request.config is cfg
    assert request.repo == 'owner/repo'
    assert request.commit == COMMIT
    assert request.directory == tmp_path
    assert request.files is files
    assert request.progress is None
    assert request.provider is None


def test_coerce_download_from_request_object_passthrough(httpserver, tmp_path):
    request = DownloadRequest(config=make_config(httpserver), repo='owner/repo', commit=COMMIT, directory=tmp_path)

    assert coerce_download_request(request, None, None, None, None, None, None) is request


def test_coerce_download_request_object_rejects_extras(httpserver, tmp_path):
    request = DownloadRequest(config=make_config(httpserver), repo='owner/repo', commit=COMMIT, directory=tmp_path)

    with pytest.raises(TypeError, match='不得再传其他参数.*repo'):
        coerce_download_request(request, 'owner/repo', None, None, None, None, None)


@pytest.mark.parametrize(
    ('repo', 'commit', 'directory', 'missing'),
    [
        (None, COMMIT, 'dest', 'repo'),
        ('owner/repo', None, 'dest', 'commit'),
        ('owner/repo', COMMIT, None, 'directory'),
    ],
)
def test_coerce_download_requires_fields(httpserver, repo, commit, directory, missing):
    with pytest.raises(TypeError, match=f'缺少必填参数: {missing}'):
        coerce_download_request(make_config(httpserver), repo, commit, directory, None, None, None)


# ---------------------------------------------------------------------------
# coerce_upload_request
# ---------------------------------------------------------------------------


def test_coerce_upload_from_positional(httpserver, tmp_path):
    cfg = make_config(httpserver)
    files = {'note.txt': tmp_path / 'note.txt'}

    request = coerce_upload_request(
        cfg,
        'owner/repo',
        'out',
        'publish',
        AUTHOR[0],
        AUTHOR[1],
        files,
        policy=None,
        gitattributes_content=None,
        committer=None,
        progress=None,
    )

    assert request.config is cfg
    assert request.branch == 'out'
    # policy 哨兵 None 回落 AUTO，行为与原默认参数一致
    assert request.policy is inmind_hub.GitattributesPolicy.AUTO
    assert request.files is files


def test_coerce_upload_from_request_object_passthrough(httpserver, tmp_path):
    request = UploadRequest(
        config=make_config(httpserver),
        repo='owner/repo',
        branch='out',
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        files={'note.txt': tmp_path / 'note.txt'},
    )

    assert (
        coerce_upload_request(
            request,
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
    request = UploadRequest(
        config=make_config(httpserver),
        repo='owner/repo',
        branch='out',
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        files={'note.txt': tmp_path / 'note.txt'},
    )

    with pytest.raises(TypeError, match='不得再传其他参数.*policy'):
        coerce_upload_request(
            request,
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
        coerce_upload_request(
            make_config(httpserver),
            'owner/repo',
            'out',
            'publish',
            AUTHOR[0],
            AUTHOR[1],
            None,
            policy=None,
            gitattributes_content=None,
            committer=None,
            progress=None,
        )


# ---------------------------------------------------------------------------
# 门面接线：请求对象形态跑通真实路径（同步 / 异步 × 下载 / 上传）
# ---------------------------------------------------------------------------


def test_sync_download_with_request_object(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    request = DownloadRequest(
        config=make_config(httpserver),
        repo='owner/repo',
        commit=COMMIT,
        directory=tmp_path,
        files=[entry('dir/f.json', len(PAYLOAD))],
    )

    results = inmind_hub.download(request)

    assert [r.path for r in results] == ['dir/f.json']
    assert (tmp_path / 'dir' / 'f.json').read_bytes() == PAYLOAD


async def test_async_download_with_request_object(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    request = DownloadRequest(
        config=make_config(httpserver),
        repo='owner/repo',
        commit=COMMIT,
        directory=tmp_path,
        files=[entry('dir/f.json', len(PAYLOAD))],
    )

    results = await inmind_hub.download_async(request)

    assert [r.path for r in results] == ['dir/f.json']


def test_sync_upload_with_request_object(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    fake = FakeCommitter()
    request = UploadRequest(
        config=make_config(httpserver),
        repo='owner/repo',
        branch='out',
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        files={'note.txt': local},
        committer=fake,
    )

    outcome = inmind_hub.upload(request)

    assert outcome.commit_sha == 'c' * 40
    assert len(fake.requests) == 1


async def test_async_upload_with_request_object(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    fake = FakeCommitter()
    request = UploadRequest(
        config=make_config(httpserver),
        repo='owner/repo',
        branch='out',
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        files={'note.txt': local},
        committer=fake,
    )

    outcome = await inmind_hub.upload_async(request)

    assert outcome.commit_sha == 'c' * 40
    assert len(fake.requests) == 1


def test_facade_request_object_rejects_extras(httpserver, tmp_path):
    """门面层混传（请求对象 + 位置参数）与 coerce 行为一致：TypeError。"""
    request = DownloadRequest(config=make_config(httpserver), repo='owner/repo', commit=COMMIT, directory=tmp_path)

    with pytest.raises(TypeError, match='不得再传其他参数'):
        inmind_hub.download(request, 'owner/repo')
