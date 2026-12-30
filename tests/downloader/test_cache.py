"""LFS 共享缓存的去重、完整性与跨进程测试。"""

from __future__ import annotations

import asyncio
import hashlib
import multiprocessing
import os
import time
from pathlib import Path

import pytest
from filelock import AsyncFileLock
from werkzeug import Response

import inmind_hub.downloader.replacement as replacement
from inmind_hub.config import HubConfig
from inmind_hub.downloader import Downloader
from inmind_hub.downloader.cache import LfsCache
from inmind_hub.errors import DownloadLockTimeout, GiteaLfsHashMismatch
from inmind_hub.providers import GiteaProvider
from tests.concurrency import ConcurrencyMeter
from tests.downloader.support import (
    BATCH_URI,
    COMMIT,
    PAYLOAD,
    RAW_RE,
    batch_dict,
    entry,
    git_blob_sha,
    json_response,
    make_concurrent_downloader,
    make_downloader,
    pointer_bytes,
)

OID = hashlib.sha256(PAYLOAD).hexdigest()
PTR = pointer_bytes(PAYLOAD)


def register(server, meter, *, rotate_urls=False):
    batch_calls = 0

    def batch_handler(request):
        nonlocal batch_calls
        batch_calls += 1
        suffix = f'?signature={batch_calls}' if rotate_urls else ''
        return json_response(batch_dict(PAYLOAD, href=server.url_for('/objects/data') + suffix))

    def object_handler(request):
        meter.observe()
        try:
            if meter.delay:
                time.sleep(meter.delay)
            return Response(response=PAYLOAD)
        finally:
            meter.leave()

    server.expect_request(RAW_RE).respond_with_handler(lambda request: Response(response=PTR))
    server.expect_request(BATCH_URI).respond_with_handler(batch_handler)
    server.expect_request('/objects/data').respond_with_handler(object_handler)


def download_process(base_url: str, cache_dir: str, target: str, barrier) -> None:
    barrier.wait(timeout=20)
    cfg = HubConfig(base_url=base_url, token='fake', cache_dir=cache_dir, max_workers=1, max_retries=0).resolve(env={})
    provider = GiteaProvider(cfg)

    async def run():
        try:
            async with Downloader(cfg, provider, 'owner/repo', COMMIT, target) as downloader:
                await downloader.download([entry('a.bin', len(PTR))])
        finally:
            await provider.aclose()

    asyncio.run(run())


async def test_two_directories_share_verified_object(httpserver, tmp_path):
    meter = ConcurrencyMeter()
    register(httpserver, meter)
    cache_dir = tmp_path / 'cache'
    for name in ('one', 'two'):
        downloader = make_downloader(httpserver, tmp_path / name, cache_dir=cache_dir)
        async with downloader:
            await downloader.download([entry('a.bin', len(PTR))])
        assert (tmp_path / name / 'a.bin').read_bytes() == PAYLOAD

    assert meter.total == 1
    cached = LfsCache(cache_dir, 1).object_path(OID)
    assert cached.read_bytes() == PAYLOAD
    assert not os.path.samefile(cached, tmp_path / 'two' / 'a.bin')


async def test_manifest_hit_does_not_read_cache_again(httpserver, tmp_path):
    meter = ConcurrencyMeter()
    register(httpserver, meter)
    downloader = make_downloader(httpserver, tmp_path / 'target', cache_dir=tmp_path / 'cache')
    async with downloader:
        selected = entry('a.bin', len(PTR), git_sha=git_blob_sha(PTR))
        await downloader.download([selected])
        await downloader.download([selected])
    assert meter.total == 1


async def test_concurrent_miss_has_one_entity_request(threaded_server, tmp_path):
    meter = ConcurrencyMeter(delay=0.05)
    register(threaded_server, meter)
    cache_dir = tmp_path / 'cache'
    first = make_concurrent_downloader(threaded_server, tmp_path / 'one', max_workers=1, cache_dir=cache_dir)
    second = make_concurrent_downloader(threaded_server, tmp_path / 'two', max_workers=1, cache_dir=cache_dir)
    async with first, second:
        await asyncio.gather(
            first.download([entry('a.bin', len(PTR))]),
            second.download([entry('a.bin', len(PTR))]),
        )
    assert meter.total == 1
    assert meter.max_seen == 1


def test_two_processes_share_cache_fill(threaded_server, tmp_path):
    meter = ConcurrencyMeter(delay=0.1)
    register(threaded_server, meter)
    context = multiprocessing.get_context('spawn')
    barrier = context.Barrier(3)
    cache_dir = tmp_path / 'cache'
    processes = [
        context.Process(
            target=download_process,
            args=(threaded_server.url_for('/'), str(cache_dir), str(tmp_path / name), barrier),
        )
        for name in ('one', 'two')
    ]
    try:
        for process in processes:
            process.start()
        barrier.wait(timeout=20)
        for process in processes:
            process.join(timeout=30)
        assert [process.exitcode for process in processes] == [0, 0]
    finally:
        if not barrier.broken:
            barrier.abort()
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=5)

    assert meter.total == 1
    assert (tmp_path / 'one' / 'a.bin').read_bytes() == PAYLOAD
    assert (tmp_path / 'two' / 'a.bin').read_bytes() == PAYLOAD


async def test_corrupt_cache_is_downloaded_again(httpserver, tmp_path):
    meter = ConcurrencyMeter()
    register(httpserver, meter)
    cache_dir = tmp_path / 'cache'
    downloader = make_downloader(httpserver, tmp_path / 'one', cache_dir=cache_dir)
    async with downloader:
        await downloader.download([entry('a.bin', len(PTR))])
    cached = LfsCache(cache_dir, 1).object_path(OID)
    cached.write_bytes(b'corrupt')

    downloader = make_downloader(httpserver, tmp_path / 'two', cache_dir=cache_dir)
    async with downloader:
        await downloader.download([entry('a.bin', len(PTR))])
    assert meter.total == 2
    assert cached.read_bytes() == PAYLOAD


async def test_signed_url_rotation_keeps_oid_cache(httpserver, tmp_path):
    meter = ConcurrencyMeter()
    register(httpserver, meter, rotate_urls=True)
    cache_dir = tmp_path / 'cache'
    for name in ('one', 'two'):
        downloader = make_downloader(httpserver, tmp_path / name, cache_dir=cache_dir)
        async with downloader:
            await downloader.download([entry('a.bin', len(PTR))])

    assert meter.total == 1
    for path in cache_dir.glob('**/*'):
        if path.is_file():
            assert b'signature=' not in path.read_bytes()
            assert 'signature=' not in path.name


async def test_cache_lock_timeout_prevents_download(httpserver, tmp_path):
    meter = ConcurrencyMeter()
    register(httpserver, meter)
    cache = LfsCache(tmp_path / 'cache', 0.05)
    holder = AsyncFileLock(cache.lock_path(OID), timeout=1, thread_local=False, run_in_executor=False)
    await holder.acquire()
    try:
        downloader = make_downloader(
            httpserver, tmp_path / 'target', cache_dir=tmp_path / 'cache', download_lock_timeout=0.05
        )
        async with downloader:
            with pytest.raises(DownloadLockTimeout):
                await downloader.download([entry('a.bin', len(PTR))])
    finally:
        await holder.release()
    assert meter.total == 0


def test_copy_verified_does_not_replace_target_with_bad_content(tmp_path, monkeypatch):
    cache = LfsCache(tmp_path / 'cache', 1)
    source = cache.object_path(OID)
    source.parent.mkdir(parents=True)
    source.write_bytes(PAYLOAD)
    destination = tmp_path / 'target.bin'
    destination.write_bytes(b'old')
    monkeypatch.setattr(
        'inmind_hub.downloader.cache.shutil.copyfile', lambda source, target: Path(target).write_bytes(b'bad')
    )

    with pytest.raises(GiteaLfsHashMismatch):
        cache.copy_verified(source, destination, size=len(PAYLOAD), oid=OID, path='target.bin')

    assert destination.read_bytes() == b'old'
    assert not list(tmp_path.glob('*.tmp'))


def test_lfs_cache_copy_forwards_replace_retry_budget(tmp_path, monkeypatch):
    cache = LfsCache(tmp_path / 'cache', 1, replace_retry_timeout=0.375)
    source = cache.object_path(OID)
    source.parent.mkdir(parents=True)
    source.write_bytes(PAYLOAD)
    destination = tmp_path / 'target.bin'
    destination.write_bytes(b'old')
    real_replace = replacement.os.replace
    budgets: list[float] = []

    def record_budget(src, dst, *, retry_timeout):
        budgets.append(retry_timeout)
        real_replace(src, dst)

    monkeypatch.setattr('inmind_hub.downloader.cache.replace_downloaded', record_budget)
    cache.copy_verified(source, destination, size=len(PAYLOAD), oid=OID, path='target.bin')

    assert budgets == [0.375]
    assert destination.read_bytes() == PAYLOAD
    assert not list(destination.parent.glob('.*.tmp'))
