"""同目录下载锁的异步、多进程与取消契约。"""

from __future__ import annotations

import asyncio
import multiprocessing
import threading
from pathlib import Path

import pytest
from filelock import AsyncFileLock
from werkzeug import Response

from inmind_hub.config import HubConfig
from inmind_hub.downloader import Downloader
from inmind_hub.downloader.directory_lock import directory_lock
from inmind_hub.errors import DownloadLockTimeout, InmindHubRetryExhausted
from inmind_hub.providers import GiteaProvider
from tests.concurrency import ConcurrencyMeter
from tests.downloader.support import (
    COMMIT,
    PAYLOAD,
    RAW_RE,
    entry,
    make_concurrent_downloader,
    metered_raw_handler,
)


def _held_lock(root: Path, timeout: float = 1.0) -> AsyncFileLock:
    path = root / '.inmind_hub' / 'download.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    return AsyncFileLock(path, timeout=timeout, thread_local=False, run_in_executor=False)


def _download_in_process(base_url: str, directory: str, barrier) -> None:
    """在独立进程里执行真实 Downloader 下载，供 spawn 上下文调用。"""
    barrier.wait(timeout=20)

    async def run() -> None:
        cfg = HubConfig(
            base_url=base_url,
            token='fake-gitea-secret',
            max_workers=2,
            max_retries=0,
        ).resolve(env={})
        provider = GiteaProvider(cfg)
        try:
            async with Downloader(cfg, provider, 'owner/repo', COMMIT, directory) as downloader:
                await downloader.download([entry('shared.json', len(PAYLOAD))])
        finally:
            await provider.aclose()

    asyncio.run(run())


async def test_same_directory_concurrent_downloads_share_verified_result(threaded_server, tmp_path):
    meter = ConcurrencyMeter(delay=0.05)
    threaded_server.expect_request(RAW_RE).respond_with_handler(metered_raw_handler(meter, PAYLOAD))
    first = make_concurrent_downloader(threaded_server, tmp_path, max_workers=2)
    second = make_concurrent_downloader(threaded_server, tmp_path, max_workers=2)

    async with first, second:
        await asyncio.gather(
            first.download([entry('shared.json', len(PAYLOAD))]),
            second.download([entry('shared.json', len(PAYLOAD))]),
        )

    assert meter.max_seen == 1
    assert meter.total == 1  # 后取得锁的调用读取前一调用写入的 manifest 后跳过。
    assert (tmp_path / 'shared.json').read_bytes() == PAYLOAD


async def test_direct_serial_downloads_use_same_directory_lock(threaded_server, tmp_path):
    meter = ConcurrencyMeter(delay=0.05)
    threaded_server.expect_request(RAW_RE).respond_with_handler(metered_raw_handler(meter, PAYLOAD))
    first = make_concurrent_downloader(threaded_server, tmp_path, max_workers=1)
    second = make_concurrent_downloader(threaded_server, tmp_path, max_workers=1)

    async with first, second:
        await asyncio.gather(
            first.download_serial([entry('shared.json', len(PAYLOAD))]),
            second.download_serial([entry('shared.json', len(PAYLOAD))]),
        )

    assert meter.max_seen == 1
    assert meter.total == 1


async def test_different_directories_keep_network_concurrency(threaded_server, tmp_path):
    meter = ConcurrencyMeter(delay=0.1)
    threaded_server.expect_request(RAW_RE).respond_with_handler(metered_raw_handler(meter, PAYLOAD))
    first = make_concurrent_downloader(threaded_server, tmp_path / 'one', max_workers=2)
    second = make_concurrent_downloader(threaded_server, tmp_path / 'two', max_workers=2)

    async with first, second:
        await asyncio.gather(
            first.download([entry('shared.json', len(PAYLOAD))]),
            second.download([entry('shared.json', len(PAYLOAD))]),
        )

    assert meter.max_seen == 2
    assert meter.total == 2


async def test_lock_wait_timeout_has_dedicated_error(httpserver, tmp_path):
    holder = _held_lock(tmp_path)
    await holder.acquire()
    try:
        downloader = make_concurrent_downloader(httpserver, tmp_path, max_workers=1, download_lock_timeout=0.05)
        async with downloader:
            with pytest.raises(DownloadLockTimeout) as info:
                await downloader.download([entry('shared.json', len(PAYLOAD))])
        assert info.value.code == 'INMIND_DOWNLOAD_LOCK_TIMEOUT'
        assert str(tmp_path) not in repr(info.value)
    finally:
        await holder.release()


async def test_cancel_while_waiting_does_not_leave_late_lock(tmp_path, monkeypatch):
    holder = _held_lock(tmp_path)
    await holder.acquire()
    waiting = asyncio.Event()
    from inmind_hub.downloader import directory_lock as lock_module

    original_acquire = lock_module.AsyncFileLock.acquire

    async def notifying_acquire(self, *args, **kwargs):
        waiting.set()
        return await original_acquire(self, *args, **kwargs)

    monkeypatch.setattr(lock_module.AsyncFileLock, 'acquire', notifying_acquire)

    async def acquire() -> None:
        async with directory_lock(tmp_path, 10.0):
            pass

    task = asyncio.create_task(acquire())
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await holder.release()

    async with directory_lock(tmp_path, 0.1):
        pass


async def test_cancelling_active_download_releases_lock(threaded_server, tmp_path):
    request_started = threading.Event()
    allow_response = threading.Event()

    def blocked_handler(request):
        request_started.set()
        assert allow_response.wait(5)
        return Response(response=PAYLOAD)

    threaded_server.expect_request(RAW_RE).respond_with_handler(blocked_handler)
    downloader = make_concurrent_downloader(threaded_server, tmp_path, max_workers=2, max_retries=0)
    async with downloader:
        task = asyncio.create_task(downloader.download([entry('shared.json', len(PAYLOAD))]))
        assert await asyncio.to_thread(request_started.wait, 5)
        task.cancel()
        allow_response.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    async with directory_lock(tmp_path, 0.1):
        pass


@pytest.mark.parametrize('failure', ['network', 'invalid_path'])
async def test_failure_releases_lock(httpserver, tmp_path, failure):
    downloader = make_concurrent_downloader(httpserver, tmp_path, max_workers=2, max_retries=0)
    if failure == 'network':
        httpserver.expect_request(RAW_RE).respond_with_data(b'boom', status=500)
        selected = entry('shared.json', len(PAYLOAD))
        expected = InmindHubRetryExhausted
    else:
        selected = entry('../escape.json', len(PAYLOAD))
        expected = ValueError

    async with downloader:
        with pytest.raises(expected):
            await downloader.download([selected])

    async with directory_lock(tmp_path, 0.1):
        pass


def test_independent_processes_serialize_real_downloads(threaded_server, tmp_path):
    meter = ConcurrencyMeter(delay=0.2)
    threaded_server.expect_request(RAW_RE).respond_with_handler(metered_raw_handler(meter, PAYLOAD))
    context = multiprocessing.get_context('spawn')
    barrier = context.Barrier(3)
    processes = [
        context.Process(
            target=_download_in_process,
            args=(threaded_server.url_for('/'), str(tmp_path), barrier),
        )
        for _ in range(2)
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

    assert meter.max_seen == 1
    assert meter.total == 1
    assert (tmp_path / 'shared.json').read_bytes() == PAYLOAD
