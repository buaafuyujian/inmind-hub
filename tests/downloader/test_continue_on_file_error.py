"""continue_on_file_error 下载容错契约：单文件失败收集、继续与正常落地语义。"""

from __future__ import annotations

import hashlib
import json

import pytest
from werkzeug import Request, Response

from inmind_hub.downloader.manifest import load_manifest, manifest_path
from inmind_hub.downloader.policy import ExactSyncPolicy, IncrementalSyncPolicy
from inmind_hub.errors import (
    InmindHubRetryExhausted,
    LfsInvalidResponse,
    LfsObjectError,
    RepositoryAuthenticationError,
)
from inmind_hub.results import FileFailure
from tests.downloader.support import (
    BATCH_URI,
    COMMIT,
    PAYLOAD,
    RAW_PATH_RE,
    RAW_RE,
    entry,
    make_downloader,
    pointer_bytes,
)


def _path_of(request: Request) -> str:
    match = RAW_PATH_RE.match(request.path)
    assert match is not None
    return match.group('path')


@pytest.mark.parametrize('workers', [1, 4])
async def test_incremental_continues_and_keeps_failed_old_file(httpserver, tmp_path, workers):
    good_a = b'a' * len(PAYLOAD)
    good_b = b'b' * len(PAYLOAD)
    (tmp_path / 'bad.bin').write_bytes(b'old-version')
    hits: dict[str, int] = {}

    def raw_handler(request: Request) -> Response:
        path = _path_of(request)
        hits[path] = hits.get(path, 0) + 1
        if path == 'bad.bin':
            return Response(response=b'boom', status=500)
        return Response(response=good_a if path == 'a.bin' else good_b)

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    files = [entry('a.bin', len(PAYLOAD)), entry('bad.bin', len(PAYLOAD)), entry('b.bin', len(PAYLOAD))]
    async with make_downloader(httpserver, tmp_path, max_workers=workers, max_retries=1, backoff_base=0) as downloader:
        result = await IncrementalSyncPolicy(continue_on_file_error=True).run(downloader, files)

    assert [item.path for item in result] == ['a.bin', 'b.bin']
    assert [(f.path, type(f.error)) for f in result.failures] == [('bad.bin', InmindHubRetryExhausted)]
    failure = result.failures[0]
    assert isinstance(failure, FileFailure)
    assert failure.error.path == 'bad.bin'
    assert failure.error.cause.status_code == 500
    assert hits['bad.bin'] == 2  # 原有重试仍先走完
    assert hits['a.bin'] == hits['b.bin'] == 1
    assert (tmp_path / 'a.bin').read_bytes() == good_a
    assert (tmp_path / 'b.bin').read_bytes() == good_b
    assert (tmp_path / 'bad.bin').read_bytes() == b'old-version'
    manifest = load_manifest(tmp_path, COMMIT)
    assert set(manifest) == {'a.bin', 'b.bin'}


@pytest.mark.parametrize('workers', [1, 4])
async def test_incremental_all_fail_returns_empty_result_without_raising(httpserver, tmp_path, workers):
    (tmp_path / 'a.bin').write_bytes(b'old-a')
    (tmp_path / 'b.bin').write_bytes(b'old-b')
    httpserver.expect_request(RAW_RE).respond_with_response(Response(response=b'x', status=502))
    files = [entry('a.bin', len(PAYLOAD)), entry('b.bin', len(PAYLOAD))]
    async with make_downloader(httpserver, tmp_path, max_workers=workers, max_retries=0) as downloader:
        result = await IncrementalSyncPolicy(continue_on_file_error=True).run(downloader, files)

    assert list(result) == []
    assert [f.path for f in result.failures] == ['a.bin', 'b.bin']
    assert all(isinstance(f.error, InmindHubRetryExhausted) for f in result.failures)
    assert (tmp_path / 'a.bin').read_bytes() == b'old-a'
    assert (tmp_path / 'b.bin').read_bytes() == b'old-b'


@pytest.mark.parametrize('workers', [1, 4])
async def test_exact_partial_failure_publishes_success_subset_and_cleans_failed_old(httpserver, tmp_path, workers):
    good = b'g' * len(PAYLOAD)
    (tmp_path / 'bad.bin').write_bytes(b'old-bad')
    (tmp_path / 'stale.txt').write_bytes(b'stale')
    (tmp_path / 'nested').mkdir()
    (tmp_path / 'nested' / 'untracked.txt').write_bytes(b'user')

    def raw_handler(request: Request) -> Response:
        if _path_of(request) == 'bad.bin':
            return Response(response=b'boom', status=503)
        return Response(response=good)

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    files = [entry('good.bin', len(PAYLOAD)), entry('bad.bin', len(PAYLOAD))]
    async with make_downloader(httpserver, tmp_path, max_workers=workers, max_retries=0) as downloader:
        result = await ExactSyncPolicy(continue_on_file_error=True).run(downloader, files)

    assert [item.path for item in result] == ['good.bin']
    assert [f.path for f in result.failures] == ['bad.bin']
    assert (tmp_path / 'good.bin').read_bytes() == good
    assert not (tmp_path / 'bad.bin').exists()
    assert not (tmp_path / 'stale.txt').exists()
    assert not (tmp_path / 'nested').exists()
    assert set(load_manifest(tmp_path, COMMIT)) == {'good.bin'}
    assert not (tmp_path / '.inmind_hub' / 'sync').exists()


async def test_exact_all_failed_is_normal_empty_repo_sync(httpserver, tmp_path):
    (tmp_path / 'old.txt').write_bytes(b'old')
    (tmp_path / 'dir').mkdir()
    (tmp_path / 'dir' / 'old2.txt').write_bytes(b'old2')
    httpserver.expect_request(RAW_RE).respond_with_response(Response(response=b'boom', status=500))
    files = [entry('a.bin', len(PAYLOAD)), entry('dir/b.bin', len(PAYLOAD))]
    async with make_downloader(httpserver, tmp_path, max_workers=4, max_retries=0) as downloader:
        result = await ExactSyncPolicy(continue_on_file_error=True).run(downloader, files)

    assert list(result) == []
    assert [f.path for f in result.failures] == ['a.bin', 'dir/b.bin']
    assert [item.name for item in tmp_path.iterdir()] == ['.inmind_hub']
    assert load_manifest(tmp_path, COMMIT) == {}
    payload = json.loads(manifest_path(tmp_path).read_text(encoding='utf-8'))
    assert payload['files'] == {}
    assert not (tmp_path / '.inmind_hub' / 'sync').exists()


@pytest.mark.parametrize('workers', [1, 4])
async def test_download_fatal_auth_error_is_not_swallowed(httpserver, tmp_path, workers):
    def raw_handler(request: Request) -> Response:
        if _path_of(request) == 'a.bin':
            return Response(response=b'denied', status=401)
        return Response(response=b'x' * len(PAYLOAD))

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    files = [entry('a.bin', len(PAYLOAD)), entry('b.bin', len(PAYLOAD))]
    async with make_downloader(httpserver, tmp_path, max_workers=workers, max_retries=0) as downloader:
        with pytest.raises(RepositoryAuthenticationError):
            await IncrementalSyncPolicy(continue_on_file_error=True).run(downloader, files)


async def test_lfs_batch_object_error_only_fails_its_oid(httpserver, tmp_path):
    content_a = b'A' * 32
    content_b = b'B' * 32
    ptr_a = pointer_bytes(content_a)
    ptr_b = pointer_bytes(content_b)
    oid_a = hashlib.sha256(content_a).hexdigest()
    oid_b = hashlib.sha256(content_b).hexdigest()

    def raw_handler(request: Request) -> Response:
        return Response(response=ptr_a if _path_of(request) == 'a.bin' else ptr_b)

    def batch_handler(request: Request) -> Response:
        requested = json.loads(request.get_data())
        objects = []
        for obj in requested['objects']:
            if obj['oid'] == oid_a:
                objects.append(
                    {
                        'oid': oid_a,
                        'size': len(content_a),
                        'authenticated': True,
                        'actions': {'download': {'href': httpserver.url_for('/objects/a')}},
                    }
                )
            else:
                objects.append({'oid': oid_b, 'size': len(content_b), 'error': {'code': 404, 'message': 'missing'}})
        return Response(
            response=json.dumps({'objects': objects}).encode(),
            content_type='application/vnd.git-lfs+json',
        )

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    httpserver.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    httpserver.expect_request('/objects/a').respond_with_data(content_a)
    files = [entry('a.bin', len(ptr_a)), entry('b.bin', len(ptr_b))]
    async with make_downloader(
        httpserver, tmp_path, max_workers=4, max_retries=0, lfs_download_batch_size=2
    ) as downloader:
        result = await IncrementalSyncPolicy(continue_on_file_error=True).run(downloader, files)

    assert [item.path for item in result] == ['a.bin']
    assert (tmp_path / 'a.bin').read_bytes() == content_a
    assert [f.path for f in result.failures] == ['b.bin']
    error = result.failures[0].error
    assert isinstance(error, LfsObjectError)
    assert error.code == 'GITEA_LFS_OBJECT_ERROR'
    assert not (tmp_path / 'b.bin').exists()


async def test_lfs_shared_batch_exhaustion_marks_batch_failed_and_continues_next(httpserver, tmp_path):
    contents = {'a.bin': b'A' * 32, 'b.bin': b'B' * 32}
    pointers = {path: pointer_bytes(data) for path, data in contents.items()}
    oids = {path: hashlib.sha256(data).hexdigest() for path, data in contents.items()}
    batch_calls: list[str] = []

    def raw_handler(request: Request) -> Response:
        return Response(response=pointers[_path_of(request)])

    def batch_handler(request: Request) -> Response:
        obj = json.loads(request.get_data())['objects'][0]
        oid = obj['oid']
        path = next(name for name, value in oids.items() if value == oid)
        batch_calls.append(path)
        if path == 'a.bin':
            return Response(response=b'bad gateway', status=502)
        return Response(
            response=json.dumps(
                {
                    'objects': [
                        {
                            'oid': oid,
                            'size': len(contents[path]),
                            'authenticated': True,
                            'actions': {'download': {'href': httpserver.url_for('/objects/b')}},
                        }
                    ]
                }
            ).encode(),
            content_type='application/vnd.git-lfs+json',
        )

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    httpserver.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    httpserver.expect_request('/objects/b').respond_with_data(contents['b.bin'])
    files = [entry('a.bin', len(pointers['a.bin'])), entry('b.bin', len(pointers['b.bin']))]
    async with make_downloader(
        httpserver, tmp_path, max_workers=4, max_retries=0, lfs_download_batch_size=1
    ) as downloader:
        result = await IncrementalSyncPolicy(continue_on_file_error=True).run(downloader, files)

    assert batch_calls == ['a.bin', 'b.bin']
    assert [item.path for item in result] == ['b.bin']
    assert [f.path for f in result.failures] == ['a.bin']
    error = result.failures[0].error
    assert isinstance(error, InmindHubRetryExhausted)
    assert error.path == 'a.bin'
    assert (tmp_path / 'b.bin').read_bytes() == contents['b.bin']


async def test_lfs_batch_structural_error_still_raises(httpserver, tmp_path):
    data = b'A' * 32
    ptr = pointer_bytes(data)
    httpserver.expect_request(RAW_RE).respond_with_data(ptr)
    httpserver.expect_request(BATCH_URI, method='POST').respond_with_data(
        json.dumps({'objects': []}),
        content_type='application/vnd.git-lfs+json',
    )
    files = [entry('a.bin', len(ptr))]
    async with make_downloader(httpserver, tmp_path, max_workers=4, max_retries=0) as downloader:
        with pytest.raises(LfsInvalidResponse):
            await IncrementalSyncPolicy(continue_on_file_error=True).run(downloader, files)
