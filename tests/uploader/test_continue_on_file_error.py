"""continue_on_file_error 上传容错契约：扫描/读取/PUT 失败跳过且成功子集正常提交。"""

from __future__ import annotations

import hashlib
import json

import pytest
from werkzeug import Request, Response

import inmind_hub.uploader.orchestrate as orchestrate
from inmind_hub.committer import CommitOutcome, CommitRequest
from inmind_hub.config import HubConfig
from inmind_hub.errors import InmindHubRetryExhausted, LfsUploadError
from inmind_hub.uploader import LfsUploader, UploadArtifact, upload_files
from tests.uploader.support import BATCH_URI

REPO = 'owner/repo'
BRANCH = 'out'
TOKEN = 'fake-gitea-secret'


class RecordingCommitter:
    def __init__(self, *, sha='c' * 40, base='b' * 40, created=False):
        self.sha = sha
        self.base = base
        self.created = created
        self.requests: list[CommitRequest] = []

    def supports_mode(self, mode: str) -> bool:
        return mode in ('commit', 'overlay', 'orphan')

    def commit(self, request: CommitRequest) -> CommitOutcome:
        self.requests.append(request)
        return CommitOutcome(commit_sha=self.sha, base_commit=self.base, created=self.created)


def make_config(url: str, **kwargs: object) -> HubConfig:
    return HubConfig(base_url=url, token=TOKEN, **kwargs).resolve(env={})  # type: ignore[arg-type]


async def run_upload(config, files, *, committer=None, mode='commit', **kwargs):
    active = committer if committer is not None else RecordingCommitter()
    outcome = await upload_files(
        config,
        REPO,
        BRANCH,
        'publish',
        'tester',
        'tester@example.com',
        files,
        committer=active,
        mode=mode,
        continue_on_file_error=True,
        **kwargs,
    )
    return outcome, active


def test_lfs_upload_report_collects_put_failure_and_counts_only_success(httpserver, tmp_path):
    good = b'good-content'
    bad = b'bad-content'
    local_good = tmp_path / 'good.bin'
    local_bad = tmp_path / 'bad.bin'
    local_good.write_bytes(good)
    local_bad.write_bytes(bad)
    good_oid = hashlib.sha256(good).hexdigest()
    bad_oid = hashlib.sha256(bad).hexdigest()
    artifacts = [
        UploadArtifact(local_good, 'good.bin', len(good), good_oid, lfs=True),
        UploadArtifact(local_bad, 'bad.bin', len(bad), bad_oid, lfs=True),
    ]
    hrefs = {good_oid: httpserver.url_for('/put/good'), bad_oid: httpserver.url_for('/put/bad')}

    def batch_handler(request: Request) -> Response:
        objects = [
            {
                'oid': obj['oid'],
                'size': obj['size'],
                'authenticated': True,
                'actions': {'upload': {'href': hrefs[obj['oid']]}},
            }
            for obj in json.loads(request.get_data())['objects']
        ]
        return Response(response=json.dumps({'objects': objects}).encode(), content_type='application/vnd.git-lfs+json')

    def put_handler(request: Request) -> Response:
        if request.path == '/put/bad':
            return Response(response=b'boom', status=500)
        assert request.path == '/put/good'
        return Response(status=200)

    httpserver.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    httpserver.expect_request('/put/good', method='PUT').respond_with_handler(put_handler)
    httpserver.expect_request('/put/bad', method='PUT').respond_with_handler(put_handler)

    async def run(max_workers):
        cfg = make_config(httpserver.url_for('/'), chunk_size=7, max_workers=max_workers, max_retries=0)
        async with LfsUploader(cfg, REPO, BRANCH) as uploader:
            return await uploader.upload_report(artifacts)

    import asyncio

    for workers in (1, 2):
        report = asyncio.run(run(workers))
        assert report.result.uploaded == 1
        assert report.result.skipped == 0
        assert report.result.bytes_sent == len(good)
        assert [(f.sha256, f.path, type(f.error)) for f in report.failures] == [
            (bad_oid, 'bad.bin', InmindHubRetryExhausted)
        ]
        assert report.failures[0].error.path == 'bad.bin'


def test_lfs_upload_report_shared_batch_exhaustion_marks_all_and_structural_raises(httpserver, tmp_path):
    good = b'good-content'
    bad = b'bad-content'
    local_good = tmp_path / 'good.bin'
    local_bad = tmp_path / 'bad.bin'
    local_good.write_bytes(good)
    local_bad.write_bytes(bad)
    artifacts = [
        UploadArtifact(local_good, 'good.bin', len(good), hashlib.sha256(good).hexdigest(), lfs=True),
        UploadArtifact(local_bad, 'bad.bin', len(bad), hashlib.sha256(bad).hexdigest(), lfs=True),
    ]

    import asyncio

    async def exhaust():
        httpserver.expect_request(BATCH_URI, method='POST').respond_with_response(Response(status=502))
        cfg = make_config(httpserver.url_for('/'), max_workers=2, max_retries=0)
        async with LfsUploader(cfg, REPO, BRANCH) as uploader:
            return await uploader.upload_report(artifacts)

    report = asyncio.run(exhaust())
    assert report.result.uploaded == 0
    assert [f.path for f in report.failures] == ['good.bin', 'bad.bin']
    assert all(isinstance(f.error, InmindHubRetryExhausted) for f in report.failures)

    async def structural():
        cfg = make_config(httpserver.url_for('/'), max_workers=2, max_retries=0)
        async with LfsUploader(cfg, REPO, BRANCH) as uploader:
            return await uploader.upload_report(artifacts)

    # 新服务器路径重新注册结构性非法响应
    httpserver.clear_all_handlers()
    httpserver.expect_request(BATCH_URI, method='POST').respond_with_data(
        json.dumps({'objects': []}), content_type='application/vnd.git-lfs+json'
    )
    with pytest.raises(LfsUploadError) as info:
        asyncio.run(structural())
    assert info.value.retryable is False


async def test_single_commit_tolerant_skips_missing_scan_and_commits_successes(httpserver, tmp_path):
    good = tmp_path / 'note.txt'
    good.write_bytes(b'hello')
    missing = tmp_path / 'missing.txt'
    files = {'note.txt': good, 'missing.txt': missing}
    outcome, committer = await run_upload(make_config(httpserver.url_for('/')), files)

    assert [f.path for f in outcome.failures] == ['missing.txt']
    assert isinstance(outcome.failures[0].error, ValueError)
    assert len(committer.requests) == 1
    request = committer.requests[0]
    assert request.mode == 'commit'
    assert request.policy.value == 'auto'
    assert [(item.path, item.content) for item in request.files] == [('note.txt', b'hello')]
    assert outcome.commit_sha == 'c' * 40
    assert outcome.uploaded == 0 and outcome.skipped == 0 and outcome.bytes_sent == 0


@pytest.mark.parametrize('mode', ['commit', 'overlay', 'orphan'])
async def test_single_commit_all_failed_still_commits_empty_tree_without_gitattributes(httpserver, tmp_path, mode):
    files = {'a.txt': tmp_path / 'missing-a.txt', 'b.txt': tmp_path / 'missing-b.txt'}
    outcome, committer = await run_upload(make_config(httpserver.url_for('/out')), files, mode=mode)

    assert [f.path for f in outcome.failures] == ['a.txt', 'b.txt']
    assert all(isinstance(f.error, ValueError) for f in outcome.failures)
    assert len(committer.requests) == 1
    request = committer.requests[0]
    assert request.mode == mode
    assert request.files == ()
    assert request.policy.value == 'none'
    assert request.extra_lfs_patterns == ()
    assert outcome.commit_sha == 'c' * 40


async def test_single_commit_regular_read_failure_is_file_failure(httpserver, tmp_path, monkeypatch):
    good = tmp_path / 'good.txt'
    bad = tmp_path / 'bad.txt'
    good.write_bytes(b'good')
    bad.write_bytes(b'bad-data')
    original = orchestrate._build_tree_file

    def failing_build(item, *, defer_non_lfs=False):
        if item.path == 'bad.txt':
            raise PermissionError('cannot read bad.txt')
        return original(item, defer_non_lfs=defer_non_lfs)

    monkeypatch.setattr(orchestrate, '_build_tree_file', failing_build)
    outcome, committer = await run_upload(make_config(httpserver.url_for('/')), {'good.txt': good, 'bad.txt': bad})

    assert [(f.path, type(f.error)) for f in outcome.failures] == [('bad.txt', PermissionError)]
    assert [item.path for item in committer.requests[0].files] == ['good.txt']


async def test_single_commit_lfs_upload_failure_maps_all_duplicate_paths(httpserver, tmp_path):
    good = b'good-lfs-content'
    dup = b'dup-lfs-content'
    paths = {}
    for name, content in [('good.bin', good), ('dup1.bin', dup), ('dup2.bin', dup)]:
        local = tmp_path / name
        local.write_bytes(content)
        paths[name] = local
    good_oid = hashlib.sha256(good).hexdigest()
    dup_oid = hashlib.sha256(dup).hexdigest()
    hrefs = {good_oid: httpserver.url_for('/put/good'), dup_oid: httpserver.url_for('/put/dup')}

    def batch_handler(request: Request) -> Response:
        objects = [
            {
                'oid': obj['oid'],
                'size': obj['size'],
                'authenticated': True,
                'actions': {'upload': {'href': hrefs[obj['oid']]}},
            }
            for obj in json.loads(request.get_data())['objects']
        ]
        return Response(response=json.dumps({'objects': objects}).encode(), content_type='application/vnd.git-lfs+json')

    def put_handler(request: Request) -> Response:
        if request.path == '/put/dup':
            return Response(response=b'boom', status=500)
        return Response(status=200)

    httpserver.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    httpserver.expect_request('/put/good', method='PUT').respond_with_handler(put_handler)
    httpserver.expect_request('/put/dup', method='PUT').respond_with_handler(put_handler)
    config = make_config(httpserver.url_for('/'), max_retries=0, lfs_threshold=1, max_workers=2)
    outcome, committer = await run_upload(config, paths)

    assert [f.path for f in outcome.failures] == ['dup1.bin', 'dup2.bin']
    assert all(isinstance(f.error, InmindHubRetryExhausted) for f in outcome.failures)
    assert outcome.uploaded == 1
    assert outcome.skipped == 0
    assert outcome.bytes_sent == len(good)
    request = committer.requests[0]
    assert [item.path for item in request.files] == ['good.bin']
    assert request.policy.value == 'auto'
    assert b'oid sha256:' in request.files[0].content


async def test_upload_global_failure_still_raises(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello')

    class FailingCommitter(RecordingCommitter):
        def commit(self, request: CommitRequest) -> CommitOutcome:
            raise RuntimeError('commit exploded')

    with pytest.raises(RuntimeError, match='commit exploded'):
        await run_upload(make_config(httpserver.url_for('/')), {'note.txt': local}, committer=FailingCommitter())
