"""下载器并发行为测试（C10）：并发上限、oid 去重、fail-fast、提速基准。

pytest-httpserver 默认单线程串行服务，无法支撑并发断言；本文件使用
threaded=True 的独立服务（每请求一个处理线程）。threaded 模式下 oneshot
/ordered 处理器存在消费竞争，因此统一用永久处理器 + handler 内按
request.path 自行分发（配合 threading.Lock 计数），与既有契约测试风格一致。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pytest_httpserver import HTTPServer
from werkzeug import Request, Response

from inmind_hub.config import HubConfig
from inmind_hub.downloader import DownloadedFile, Downloader, core
from inmind_hub.downloader.artifacts import VerifiedArtifact
from inmind_hub.errors import GiteaDownloadError, InmindHubRetryExhausted
from inmind_hub.progress import TransferHandle
from inmind_hub.providers import GiteaProvider
from tests.concurrency import ConcurrencyMeter
from tests.downloader.support import (
    BATCH_URI,
    COMMIT,
    PAYLOAD,
    RAW_PATH_RE,
    RAW_RE,
    TOKEN,
    entry,
    make_concurrent_downloader,
    metered_raw_handler,
    pointer_bytes,
)

# ---------------------------------------------------------------------------
# 并发上限与正确性
# ---------------------------------------------------------------------------


async def test_concurrent_download_all_files_with_pool_limit(threaded_server, tmp_path):
    meter = ConcurrencyMeter(delay=0.005)
    threaded_server.expect_request(RAW_RE).respond_with_handler(metered_raw_handler(meter, PAYLOAD))
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(40)]

    async with make_concurrent_downloader(threaded_server, tmp_path, max_workers=8) as downloader:
        results = await downloader.download(files)

    assert results == [
        DownloadedFile(path=f'dir/f{i}.json', local=tmp_path / 'dir' / f'f{i}.json', size=len(PAYLOAD))
        for i in range(40)
    ]
    for i in range(40):
        assert (tmp_path / 'dir' / f'f{i}.json').read_bytes() == PAYLOAD
    # 池大小即并发上限：观测到的峰值不能超过 max_workers；
    # 同时必须真的并发过（峰值 > 1），否则并发实现有名无实。
    assert meter.max_seen <= 8
    assert meter.max_seen >= 2
    assert meter.total == 40


async def test_concurrent_download_creates_bounded_workers(threaded_server, tmp_path, monkeypatch):
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(40)]
    created_workers = 0
    real_ensure_future = core.asyncio.ensure_future

    def counted_ensure_future(awaitable):
        nonlocal created_workers
        task = real_ensure_future(awaitable)
        if getattr(task.get_coro(), '__name__', None) == 'worker':
            created_workers += 1
        return task

    record = {
        'size': len(PAYLOAD),
        'sha256': hashlib.sha256(PAYLOAD).hexdigest(),
        'lfs': False,
        'pointer': None,
    }

    async def fake_run_one(index, request, registry, pool, results):
        async with pool.checkout():
            await asyncio.sleep(0)
            results[index] = VerifiedArtifact(
                path=request.entry.path,
                destination=request.destination,
                size=len(PAYLOAD),
                record=record,
            )

    monkeypatch.setattr(core.asyncio, 'ensure_future', counted_ensure_future)
    async with make_concurrent_downloader(threaded_server, tmp_path, max_workers=4) as downloader:
        monkeypatch.setattr(downloader, '_run_one', fake_run_one)
        results = await downloader.download(files)

    assert created_workers == 4
    assert results == [
        DownloadedFile(path=f'dir/f{i}.json', local=tmp_path / 'dir' / f'f{i}.json', size=len(PAYLOAD))
        for i in range(40)
    ]


async def test_concurrent_download_raises_smallest_file_failure(threaded_server, tmp_path, monkeypatch):
    """多个 worker 失败时按文件序号选错，而不是按 worker 创建顺序。"""
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(10)]
    failed_indices = []

    async def fake_run_one(index, request, registry, pool, results):
        if index in (1, 8):
            failed_indices.append(index)
            raise GiteaDownloadError('文件下载失败', path=request.entry.path, status_code=500)

    async with make_concurrent_downloader(threaded_server, tmp_path, max_workers=8) as downloader:
        monkeypatch.setattr(downloader, '_run_one', fake_run_one)
        with pytest.raises(GiteaDownloadError) as info:
            await downloader.download(files)

    assert info.value.path == 'dir/f1.json'
    assert set(failed_indices) == {1, 8}


async def test_concurrent_download_cancellation_finishes_workers(threaded_server, tmp_path, monkeypatch):
    """调用方取消下载时，全部固定 worker 都被取消并等待结束。"""
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(4)]
    started = asyncio.Event()
    workers = []
    real_ensure_future = core.asyncio.ensure_future

    def tracked_ensure_future(awaitable):
        task = real_ensure_future(awaitable)
        if getattr(task.get_coro(), '__name__', None) == 'worker':
            workers.append(task)
        return task

    async def fake_run_one(index, request, registry, pool, results):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(core.asyncio, 'ensure_future', tracked_ensure_future)
    async with make_concurrent_downloader(threaded_server, tmp_path, max_workers=2) as downloader:
        monkeypatch.setattr(downloader, '_run_one', fake_run_one)
        download_task = asyncio.create_task(downloader.download(files))
        await started.wait()
        download_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await download_task

    assert len(workers) == 2
    assert all(worker.done() for worker in workers)


# ---------------------------------------------------------------------------
# 同一 oid 并发去重
# ---------------------------------------------------------------------------


async def test_same_oid_downloaded_once_under_concurrency(threaded_server, tmp_path):
    content = b'lfs-entity-body'
    pointer = pointer_bytes(content)
    meter = ConcurrencyMeter(delay=0.05)

    # 对象存活在独立 threaded 服务上：GET 计数即"实体真实下载次数"。
    threaded_object = HTTPServer(host='127.0.0.1', port=0, threaded=True)
    threaded_object.start()
    threaded_object.expect_request('/objects/x').respond_with_handler(metered_raw_handler(meter, content))

    threaded_server.expect_request(RAW_RE).respond_with_handler(
        lambda request: Response(response=pointer, content_type='application/octet-stream')
    )

    def batch_handler(request: Request) -> Response:
        payload = {
            'objects': [
                {
                    'oid': hashlib.sha256(content).hexdigest(),
                    'size': len(content),
                    'authenticated': True,
                    'actions': {'download': {'href': threaded_object.url_for('/objects/x')}},
                }
            ]
        }
        return Response(
            response=json.dumps(payload).encode(),
            content_type='application/vnd.git-lfs+json',
        )

    threaded_server.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    handle = TransferHandle()
    files = [entry('a.bin', len(pointer)), entry('b.bin', len(pointer))]
    try:
        async with make_concurrent_downloader(threaded_server, tmp_path, max_workers=2, progress=handle) as downloader:
            results = await downloader.download(files)
    finally:
        threaded_object.clear()
        if threaded_object.is_running():
            threaded_object.stop()

    assert meter.total == 1  # 实体只下载一次
    assert results[0].local != results[1].local  # waiter 复制 owner 产物到自己的路径
    assert results[0].local.read_bytes() == content
    assert results[1].local.read_bytes() == content
    assert results[1].path == 'b.bin'
    # file_skip 不发事件（progress 契约）：skip 会把 waiter 从快照中注销。
    # 并发下 a.bin 或 b.bin 都可能成为 owner，但只能剩一个进度条目。
    snapshot = handle.snapshot()
    assert len(snapshot.files) == 1
    assert snapshot.files[0].path in {'a.bin', 'b.bin'}
    assert snapshot.files_total == 1


# ---------------------------------------------------------------------------
# fail-fast
# ---------------------------------------------------------------------------


async def test_fail_fast_cancels_pending(threaded_server, tmp_path):
    meter = ConcurrencyMeter(delay=0.01)
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(30)]

    def handler(request: Request) -> Response:
        match = RAW_PATH_RE.match(request.path)
        if match and match.group('path') == 'dir/f0.json':
            return Response(response=b'boom', status=500)
        return metered_raw_handler(meter, PAYLOAD)(request)

    threaded_server.expect_request(RAW_RE).respond_with_handler(handler)
    # max_retries=0：失败立即耗尽（InmindHubRetryExhausted），fail-fast 取消语义不变
    async with make_concurrent_downloader(threaded_server, tmp_path, max_workers=8, max_retries=0) as downloader:
        with pytest.raises(InmindHubRetryExhausted) as exc_info:
            await downloader.download(files)
    assert exc_info.value.path == 'dir/f0.json'
    # 首个失败即取消其余：远未下满 30 个（串行版会下满才抛）。
    assert meter.total < 30


# ---------------------------------------------------------------------------
# 提速基准：1000 个小文件，并发至少提速 60%
#
# 为什么不用 pytest-httpserver：werkzeug 的 threaded 模式每请求新建线程且
# 纯 Python 处理，吞吐不随客户端并发扩展（实测并行比串行还慢），瓶颈在假
# 服务而不在下载器。stdlib ThreadingHTTPServer + HTTP/1.1 keep-alive 每连接
# 只占一个线程（httpx 客户端长连接复用），延迟可控、吞吐随并发线性扩展。
# ---------------------------------------------------------------------------


class _BenchmarkHandler(BaseHTTPRequestHandler):
    """keep-alive 静态响应；统计在飞请求数，可选模拟延迟。"""

    protocol_version = 'HTTP/1.1'  # 默认 keep-alive：每连接一个线程串行服务

    def do_GET(self) -> None:
        server = self.server
        server.meter.observe()
        try:
            if server.delay:
                time.sleep(server.delay)
            body = server.payload
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        finally:
            server.meter.leave()

    def log_message(self, format: str, *args: object) -> None:
        pass  # 静默：基准测试不产生日志噪音


@pytest.fixture
def benchmark_server():
    server = ThreadingHTTPServer(('127.0.0.1', 0), _BenchmarkHandler)
    server.meter = ConcurrencyMeter()  # type: ignore[attr-defined]
    server.delay = 0.05  # type: ignore[attr-defined]
    server.payload = b'k' * 1024  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def make_benchmark_downloader(server, tmp_path, *, max_workers):
    base_url = f'http://127.0.0.1:{server.server_address[1]}/'
    cfg = HubConfig(base_url=base_url, token=TOKEN, max_workers=max_workers).resolve(env={})
    provider = GiteaProvider(cfg)
    return Downloader(cfg, provider, 'owner/repo', COMMIT, tmp_path)


async def test_concurrent_beats_serial_threshold(benchmark_server, tmp_path):
    files = [entry(f'bulk/f{i}.dat', 1024) for i in range(100)]

    serial_dir = tmp_path / 'serial'
    serial_dir.mkdir()
    start = time.perf_counter()
    async with make_benchmark_downloader(benchmark_server, serial_dir, max_workers=1) as downloader:
        await downloader.download(files)
    serial_seconds = time.perf_counter() - start

    parallel_dir = tmp_path / 'parallel'
    parallel_dir.mkdir()
    start = time.perf_counter()
    async with make_benchmark_downloader(benchmark_server, parallel_dir, max_workers=16) as downloader:
        parallel_results = await downloader.download(files)
    parallel_seconds = time.perf_counter() - start

    assert len(parallel_results) == 100
    assert (parallel_dir / 'bulk' / 'f99.dat').read_bytes() == b'k' * 1024
    # 16 并发下峰值应贴近池大小（keep-alive 每连接一线程，可真实观测）。
    assert benchmark_server.meter.max_seen <= 16
    # 串行应显著慢于并发：假服务与事件循环同进程，靠 50ms/请求的 I/O
    # 等待压制 GIL 竞争，使吞吐随并发扩展（本地实测并发约为串行的 1/6）
    assert parallel_seconds <= serial_seconds * 0.4


async def test_same_oid_waiter_released_when_owner_batch_fails(httpserver, tmp_path):
    """Batch 阶段失败也要唤醒 waiter，而不是只处理实体下载失败。"""
    pointer = {'oid': 'a' * 64, 'size': 1}
    fail_batch = asyncio.Event()

    async with make_concurrent_downloader(httpserver, tmp_path, max_workers=2) as downloader:
        registry = core.OidRegistry()

        async def blocked_batch(*args, **kwargs):
            await fail_batch.wait()
            raise RuntimeError('batch failed')

        downloader._lfs_action = blocked_batch
        owner = asyncio.create_task(
            downloader._materialize_lfs(pointer, tmp_path / 'owner', registry, 'owner.bin', downloader._client)
        )
        await asyncio.sleep(0)
        waiter = asyncio.create_task(
            downloader._materialize_lfs(pointer, tmp_path / 'waiter', registry, 'waiter.bin', downloader._client)
        )
        await asyncio.sleep(0)
        fail_batch.set()

        with pytest.raises(RuntimeError, match='batch failed'):
            await owner
        with pytest.raises(RuntimeError, match='batch failed'):
            await asyncio.wait_for(waiter, timeout=1)
