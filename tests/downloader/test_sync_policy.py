"""同步策略与传输服务协作：强制全量、暂存、失败隔离与增量保留。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading

import pytest
from werkzeug import Response

import inmind_hub.downloader.publication as publication
from inmind_hub.downloader import DownloadedFile
from inmind_hub.downloader.artifacts import FetchRequest
from inmind_hub.downloader.manifest import load_manifest, manifest_path
from inmind_hub.downloader.policy import ExactSyncPolicy, IncrementalSyncPolicy
from inmind_hub.downloader.publication import PublicationTransaction
from inmind_hub.errors import InmindHubRetryExhausted
from tests.downloader.support import (
    BATCH_URI,
    COMMIT,
    PAYLOAD,
    RAW_RE,
    batch_dict,
    entry,
    git_blob_sha,
    json_response,
    make_downloader,
    pointer_bytes,
)

OID = hashlib.sha256(PAYLOAD).hexdigest()
PTR = pointer_bytes(PAYLOAD)


def register_lfs(httpserver, *, status=200):
    counts = {'raw': 0, 'batch': 0, 'object': 0}

    def raw_handler(request):
        counts['raw'] += 1
        return Response(response=PTR, content_type='application/octet-stream')

    def batch_handler(request):
        counts['batch'] += 1
        return json_response(batch_dict(PAYLOAD, href=httpserver.url_for('/objects/data')))

    def object_handler(request):
        counts['object'] += 1
        return Response(response=PAYLOAD, content_type='application/octet-stream', status=status)

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    httpserver.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    httpserver.expect_request('/objects/data').respond_with_handler(object_handler)
    return counts


async def test_exact_sync_stages_lfs_replaces_conflicts_and_reuses_verified_result(httpserver, tmp_path):
    counts = register_lfs(httpserver)
    pointer_git_sha = git_blob_sha(PTR)
    selected = entry('models/a.bin', len(PTR), git_sha=pointer_git_sha)
    old_directory = tmp_path / 'models' / 'a.bin'
    old_directory.mkdir(parents=True)
    (old_directory / 'stale-child.txt').write_bytes(b'old')
    (tmp_path / 'untracked.txt').write_bytes(b'user')

    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        first = await ExactSyncPolicy().run(downloader, [selected])
    assert first == [DownloadedFile(path='models/a.bin', local=tmp_path / 'models' / 'a.bin', size=len(PAYLOAD))]
    assert (tmp_path / 'models' / 'a.bin').read_bytes() == PAYLOAD
    assert not (tmp_path / 'untracked.txt').exists()
    assert counts == {'raw': 1, 'batch': 1, 'object': 1}
    payload = json.loads(manifest_path(tmp_path).read_text(encoding='utf-8'))
    assert payload['commit'] == COMMIT
    assert payload['files'] == {
        'models/a.bin': {'size': len(PAYLOAD), 'sha256': OID, 'lfs': True, 'pointer': PTR.decode('ascii')}
    }

    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        second = await ExactSyncPolicy().run(downloader, [selected])
    assert second == first
    assert counts == {'raw': 1, 'batch': 1, 'object': 1}

    (tmp_path / 'models' / 'a.bin').write_bytes(b'X' * len(PAYLOAD))
    (tmp_path / 'new-user-file.txt').write_bytes(b'also removed')
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        third = await ExactSyncPolicy().run(downloader, [selected])
    assert third == first
    assert (tmp_path / 'models' / 'a.bin').read_bytes() == PAYLOAD
    assert not (tmp_path / 'new-user-file.txt').exists()
    assert counts == {'raw': 2, 'batch': 2, 'object': 2}


async def test_exact_sync_replaces_file_and_directory_conflicts(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    (tmp_path / 'nested').write_bytes(b'old file blocks remote directory')
    (tmp_path / 'flat').mkdir()
    (tmp_path / 'flat' / 'old-child').write_bytes(b'old directory blocks remote file')
    files = [entry('nested/a.bin', len(PAYLOAD)), entry('flat', len(PAYLOAD))]

    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        results = await ExactSyncPolicy().run(downloader, files)

    assert [result.path for result in results] == ['nested/a.bin', 'flat']
    assert (tmp_path / 'nested' / 'a.bin').read_bytes() == PAYLOAD
    assert (tmp_path / 'flat').read_bytes() == PAYLOAD


async def test_exact_sync_empty_tree_clears_payload_and_writes_empty_manifest(httpserver, tmp_path):
    (tmp_path / 'old').mkdir()
    (tmp_path / 'old' / 'a.txt').write_bytes(b'a')
    (tmp_path / 'loose.txt').write_bytes(b'b')

    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        results = await ExactSyncPolicy().run(downloader, [])

    assert results == []
    assert [path.name for path in tmp_path.iterdir()] == ['.inmind_hub']
    assert load_manifest(tmp_path, COMMIT) == {}
    assert not (tmp_path / '.inmind_hub' / 'sync').exists()


async def test_exact_sync_failure_leaves_target_unchanged_and_cleans_staging(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_response(Response(status=500))
    (tmp_path / 'keep.txt').write_bytes(b'old state')
    selected = entry('new.bin', len(PAYLOAD))

    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        with pytest.raises(InmindHubRetryExhausted) as error:
            await ExactSyncPolicy().run(downloader, [selected])

    assert error.value.path == 'new.bin'
    assert (tmp_path / 'keep.txt').read_bytes() == b'old state'
    assert not (tmp_path / 'new.bin').exists()
    assert not (tmp_path / '.inmind_hub' / 'sync').exists()


async def test_exact_sync_cancellation_during_download_leaves_target_unchanged(httpserver, tmp_path, monkeypatch):
    (tmp_path / 'keep.txt').write_bytes(b'old state')
    started = asyncio.Event()

    async def blocked_fetch(request: FetchRequest, registry, client):
        started.set()
        await asyncio.Event().wait()

    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        monkeypatch.setattr(downloader, '_fetch_one', blocked_fetch)
        task = asyncio.create_task(ExactSyncPolicy().run(downloader, [entry('new.bin', len(PAYLOAD))]))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert (tmp_path / 'keep.txt').read_bytes() == b'old state'
    assert not (tmp_path / 'new.bin').exists()
    assert not (tmp_path / '.inmind_hub' / 'sync').exists()


async def test_exact_sync_cancellation_during_publish_waits_for_completion(httpserver, tmp_path, monkeypatch):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    entered = threading.Event()
    release = threading.Event()
    real_commit = PublicationTransaction.commit

    def slow_commit(transaction, commit, records):
        entered.set()
        assert release.wait(5)
        return real_commit(transaction, commit, records)

    monkeypatch.setattr(PublicationTransaction, 'commit', slow_commit)
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        task = asyncio.create_task(ExactSyncPolicy().run(downloader, [entry('new.bin', len(PAYLOAD))]))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert (tmp_path / 'new.bin').read_bytes() == PAYLOAD
    assert load_manifest(tmp_path, COMMIT)['new.bin']['size'] == len(PAYLOAD)
    assert not (tmp_path / '.inmind_hub' / 'sync').exists()


async def test_pending_publication_is_recovered_before_incremental_download(httpserver, tmp_path, monkeypatch):
    content = b'recovered before next download'
    record = {
        'size': len(content),
        'sha256': hashlib.sha256(content).hexdigest(),
        'lfs': False,
        'pointer': None,
    }
    transaction = PublicationTransaction(tmp_path)
    staging = transaction.prepare()
    staged = staging / 'recovered.bin'
    staged.write_bytes(content)
    (tmp_path / 'old.txt').write_bytes(b'old')
    real_write = publication.write_manifest

    def fail_manifest(*args, **kwargs):
        raise OSError('simulated crash before manifest')

    monkeypatch.setattr(publication, 'write_manifest', fail_manifest)
    with pytest.raises(OSError, match='simulated crash'):
        transaction.commit('d' * 40, {'recovered.bin': record})
    monkeypatch.setattr(publication, 'write_manifest', real_write)
    assert (tmp_path / '.inmind_hub' / 'sync' / 'journal.json').is_file()

    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        results = await IncrementalSyncPolicy().run(downloader, [entry('partial.bin', len(PAYLOAD))])

    assert [result.path for result in results] == ['partial.bin']
    assert (tmp_path / 'recovered.bin').read_bytes() == content
    assert not (tmp_path / 'old.txt').exists()
    assert (tmp_path / 'partial.bin').read_bytes() == PAYLOAD
    manifest = load_manifest(tmp_path, COMMIT)
    assert set(manifest) == {'partial.bin'}
    assert manifest['partial.bin']['size'] == len(PAYLOAD)
    assert not (tmp_path / '.inmind_hub' / 'sync').exists()
