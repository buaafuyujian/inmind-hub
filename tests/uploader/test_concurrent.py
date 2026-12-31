"""上传器并发行为测试（C15）：并发上限、sha256 去重、服务端已有跳过、fail-fast、提速基准。

与下载侧 test_downloader_concurrent.py 对位：pytest-httpserver threaded 模式 +
独立 threaded 对象存储服务统计 PUT 并发。上传方向的计数在对象存储侧
（PUT 数即"真实传输次数"），Batch 申请保持整批串行（校验语义不变）。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pytest_httpserver import HTTPServer
from werkzeug import Request, Response

from inmind_hub.config import HubConfig
from inmind_hub.errors import InmindHubRetryExhausted
from inmind_hub.uploader import LfsUploader, UploadArtifact, UploadResult
from tests.concurrency import ConcurrencyMeter

REPO = 'owner/repo'
BRANCH = 'out'
TOKEN = 'fake-gitea-secret'
BATCH_URI = f'/{REPO}.git/info/lfs/objects/batch'
BATCH_RE = re.compile(BATCH_URI)
PAYLOAD = b'x' * 64


def make_artifact(tmp_path, name: str, content: bytes = PAYLOAD, lfs: bool = True) -> UploadArtifact:
    local = tmp_path / name
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(content)
    return UploadArtifact(
        local_path=local,
        path=name,
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        lfs=lfs,
    )


def make_uploader(
    server: HTTPServer,
    *,
    max_workers,
    max_retries=None,
    backoff_base=None,
    backoff_cap=None,
    read_timeout=None,
):
    cfg = HubConfig(
        base_url=server.url_for('/'),
        token=TOKEN,
        max_workers=max_workers,
        max_retries=max_retries,
        backoff_base=backoff_base,
        backoff_cap=backoff_cap,
        read_timeout=read_timeout,
    ).resolve(env={})
    return LfsUploader(cfg, REPO, BRANCH)


@pytest.fixture
def object_server(http_server_factory):
    """独立的 threaded HTTP 服务：模拟对象存储，与 Gitea 临时服相互隔离。"""
    return http_server_factory(threaded=True)


def batch_actions_handler(object_server: HTTPServer, meter: ConcurrencyMeter | None = None):
    """永久 Batch 处理器：按请求里的 oid 逐个回 upload action 指向对象存储。"""

    def handler(request: Request) -> Response:
        body = request.json
        objects = []
        for obj in body.get('objects', []):
            row = {'oid': obj['oid'], 'size': obj['size']}
            if meter is not None:
                meter.observe()
                meter.leave()
            row['actions'] = {'upload': {'href': object_server.url_for(f'/obj/{obj["oid"]}')}}
            objects.append(row)
        return Response(
            response=json.dumps({'objects': objects}),
            content_type='application/vnd.git-lfs+json',
        )

    return handler


def metered_put_handler(meter: ConcurrencyMeter, fail_oids: set[str] | None = None):
    """永久 PUT 处理器：记录并发、可选延迟、可按 oid 返回错误。"""

    def handler(request: Request) -> Response:
        meter.observe()
        try:
            # 必须读完请求体，否则 keep-alive 连接会错位。
            _ = request.data
            oid = request.path.rsplit('/', 1)[-1]
            if meter.delay:
                time.sleep(meter.delay)
            if fail_oids and oid in fail_oids:
                return Response(response=b'boom', status=500)
            return Response(status=200)
        finally:
            meter.leave()

    return handler


# ---------------------------------------------------------------------------
# 并发上限与正确性
# ---------------------------------------------------------------------------


async def test_concurrent_upload_all_objects_with_pool_limit(threaded_server, object_server, tmp_path):
    meter = ConcurrencyMeter(delay=0.005)
    threaded_server.expect_request(BATCH_RE).respond_with_handler(batch_actions_handler(object_server))
    object_server.expect_request(re.compile(r'^/obj/')).respond_with_handler(metered_put_handler(meter))
    artifacts = [make_artifact(tmp_path, f'dir/f{i}.bin', content=f'payload-{i}'.encode() * 8) for i in range(20)]
    total = sum(a.size for a in artifacts)

    async with make_uploader(threaded_server, max_workers=8) as uploader:
        result = await uploader.upload(artifacts)

    assert result == UploadResult(uploaded=20, skipped=0, bytes_sent=total)
    # 池大小即并发上限：观测峰值不能超过 max_workers；
    # 同时必须真的并发过（峰值 > 1），否则并发实现有名无实。
    assert meter.max_seen <= 8
    assert meter.max_seen >= 2
    assert meter.total == 20


async def test_same_oid_uploaded_once_under_concurrency(threaded_server, object_server, tmp_path):
    """同一 sha256 并发去重：10 个路径共享一个实体，PUT 恰好 1 次。"""
    meter = ConcurrencyMeter(delay=0.05)
    threaded_server.expect_request(BATCH_RE).respond_with_handler(batch_actions_handler(object_server))
    object_server.expect_request(re.compile(r'^/obj/')).respond_with_handler(metered_put_handler(meter))
    artifacts = [make_artifact(tmp_path, f'dir/f{i}.bin') for i in range(10)]

    async with make_uploader(threaded_server, max_workers=8) as uploader:
        result = await uploader.upload(artifacts)

    assert result.uploaded == 1
    assert result.bytes_sent == len(PAYLOAD)
    assert meter.total == 1  # 对象存储侧只收到一次 PUT


async def test_existing_object_skips_put(threaded_server, object_server, tmp_path):
    """服务端已有对象：batch 不带 upload action，PUT 零流量。"""
    meter = ConcurrencyMeter()
    threaded_server.expect_request(BATCH_RE).respond_with_handler(batch_actions_handler(object_server))
    object_server.expect_request(re.compile(r'^/obj/')).respond_with_handler(metered_put_handler(meter))

    def batch_skip(request: Request) -> Response:
        body = request.json
        objects = [{'oid': obj['oid'], 'size': obj['size']} for obj in body.get('objects', [])]
        return Response(
            response=json.dumps({'objects': objects}),
            content_type='application/vnd.git-lfs+json',
        )

    threaded_server.clear()
    threaded_server.expect_request(BATCH_RE).respond_with_handler(batch_skip)

    async with make_uploader(threaded_server, max_workers=8) as uploader:
        result = await uploader.upload([make_artifact(tmp_path, 'dir/a.bin')])

    assert result == UploadResult(uploaded=0, skipped=1, bytes_sent=0)
    assert meter.total == 0


async def test_concurrent_worker_reconciles_lost_put_response(threaded_server, object_server, tmp_path):
    """并发路径的池客户端 PUT 超时后，经共享 Batch 客户端对账，不再发第二份实体。"""
    batches: list[dict] = []
    puts: list[bytes] = []

    def storing_batch(request: Request) -> Response:
        batches.append(request.json)
        rows = []
        for obj in request.json['objects']:
            row: dict = {'oid': obj['oid'], 'size': obj['size']}
            if len(batches) == 1:
                row['actions'] = {'upload': {'href': object_server.url_for(f'/obj/{obj["oid"]}')}}
            rows.append(row)
        return Response(
            response=json.dumps({'objects': rows}),
            content_type='application/vnd.git-lfs+json',
        )

    def store_then_answer_late(request: Request) -> Response:
        puts.append(request.data)
        time.sleep(0.2)
        return Response(status=200)

    threaded_server.expect_request(BATCH_RE).respond_with_handler(storing_batch)
    object_server.expect_request(re.compile(r'^/obj/')).respond_with_handler(store_then_answer_late)
    artifact = make_artifact(tmp_path, 'weights.bin')
    async with make_uploader(
        threaded_server,
        max_workers=2,
        max_retries=0,
        read_timeout=0.05,
    ) as uploader:
        result = await uploader.upload([artifact])

    assert result == UploadResult(uploaded=1, skipped=0, bytes_sent=artifact.size)
    assert puts == [PAYLOAD]
    assert [batch['objects'] for batch in batches] == [
        [{'oid': artifact.sha256, 'size': artifact.size}],
        [{'oid': artifact.sha256, 'size': artifact.size}],
    ]


# ---------------------------------------------------------------------------
# fail-fast
# ---------------------------------------------------------------------------


async def test_fail_fast_cancels_pending(threaded_server, object_server, tmp_path):
    """f0 的 PUT 500（max_retries=0 立即耗尽）：取消其余，抛带 path 的失败。"""
    meter = ConcurrencyMeter(delay=0.01)
    artifacts = [make_artifact(tmp_path, f'dir/f{i}.bin', content=f'payload-{i}'.encode() * 8) for i in range(30)]
    fail_oids = {artifacts[0].sha256}
    threaded_server.expect_request(BATCH_RE).respond_with_handler(batch_actions_handler(object_server))
    object_server.expect_request(re.compile(r'^/obj/')).respond_with_handler(
        metered_put_handler(meter, fail_oids=fail_oids)
    )

    # max_retries=0：失败立即耗尽（InmindHubRetryExhausted），fail-fast 取消语义不变
    async with make_uploader(
        threaded_server, max_workers=8, max_retries=0, backoff_base=0.001, backoff_cap=0.001
    ) as uploader:
        with pytest.raises(InmindHubRetryExhausted) as exc_info:
            await uploader.upload(artifacts)
    assert exc_info.value.path == 'dir/f0.bin'
    # 首个失败即取消其余：远未传满 30 个（串行版会传满才抛）。
    assert meter.total < 30


# ---------------------------------------------------------------------------
# 提速基准：50 个 LFS 实体，并发至少提速 50%（计划 C15 验收线）
#
# 与下载侧基准同理：werkzeug threaded 模式吞吐不随客户端并发扩展，瓶颈在
# 假服务而不在上传器。stdlib ThreadingHTTPServer + HTTP/1.1 keep-alive
# （httpx 客户端长连接复用，每连接只占一个线程）延迟可控、吞吐随并发扩展。
# ---------------------------------------------------------------------------


class _BenchmarkHandler(BaseHTTPRequestHandler):
    """keep-alive 服务：POST batch（回 upload action 指向本机）、PUT 对象。"""

    protocol_version = 'HTTP/1.1'  # 默认 keep-alive：每连接一个线程串行服务

    def _respond(self, status: int, body: bytes = b'', content_type: str = 'application/octet-stream') -> None:
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get('Content-Length', 0) or 0)
        return self.rfile.read(length) if length else b''

    def do_POST(self) -> None:
        server = self.server
        body = self._read_body()
        if not self.path.startswith('/owner/repo.git/info/lfs/objects/batch'):
            self._respond(404)
            return
        payload = json.loads(body or b'{}')
        objects = []
        for obj in payload.get('objects', []):
            objects.append(
                {
                    'oid': obj['oid'],
                    'size': obj['size'],
                    'actions': {'upload': {'href': f'http://127.0.0.1:{server.server_address[1]}/obj/{obj["oid"]}'}},
                }
            )
        self._respond(
            200,
            json.dumps({'objects': objects}).encode(),
            'application/vnd.git-lfs+json',
        )

    def do_PUT(self) -> None:
        server = self.server
        server.meter.observe()
        try:
            self._read_body()  # 必须读完请求体，否则 keep-alive 连接错位
            if server.delay:
                time.sleep(server.delay)
            self._respond(200)
        finally:
            server.meter.leave()

    def log_message(self, format: str, *args: object) -> None:
        pass  # 静默：基准测试不产生日志噪音


@pytest.fixture
def benchmark_server():
    server = ThreadingHTTPServer(('127.0.0.1', 0), _BenchmarkHandler)
    server.meter = ConcurrencyMeter()  # type: ignore[attr-defined]
    server.delay = 0.05  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def make_benchmark_uploader(server, tmp_path, *, max_workers):
    base_url = f'http://127.0.0.1:{server.server_address[1]}/'
    cfg = HubConfig(base_url=base_url, token=TOKEN, max_workers=max_workers).resolve(env={})
    return LfsUploader(cfg, REPO, BRANCH)


async def test_concurrent_beats_serial_threshold(benchmark_server, tmp_path):
    # 内容必须逐个不同：上传方向按 sha256 去重，同内容会被合并成一个实体。
    artifacts = [
        make_artifact(tmp_path / 'bulk', f'f{i}.dat', content=b'k' * 1020 + f'{i:04d}'.encode()) for i in range(50)
    ]
    total = sum(a.size for a in artifacts)

    serial_dir = tmp_path / 'serial-copy'
    serial_dir.mkdir()
    start = time.perf_counter()
    async with make_benchmark_uploader(benchmark_server, serial_dir, max_workers=1) as uploader:
        await uploader.upload(artifacts)
    serial_seconds = time.perf_counter() - start

    benchmark_server.meter.max_seen = 0
    parallel_dir = tmp_path / 'parallel-copy'
    parallel_dir.mkdir()
    start = time.perf_counter()
    async with make_benchmark_uploader(benchmark_server, parallel_dir, max_workers=16) as uploader:
        parallel_result = await uploader.upload(artifacts)
    parallel_seconds = time.perf_counter() - start

    assert parallel_result.uploaded == 50
    assert parallel_result.bytes_sent == total
    # 16 并发下峰值应贴近池大小（keep-alive 每连接一线程，可真实观测）。
    assert benchmark_server.meter.max_seen <= 16
    assert benchmark_server.meter.max_seen >= 2
    # 计划 C15 验收线：并发至少提速 50%（并行耗时 <= 串行的一半）。
    # 假服务与事件循环同进程，靠 50ms/请求的 I/O 等待压制 GIL 竞争，
    # 使吞吐随并发扩展（本地实测并发约为串行的 1/8）。
    assert parallel_seconds <= serial_seconds * 0.5


async def test_client_pool_is_reused_across_batches(httpserver, tmp_path, monkeypatch):
    import inmind_hub.uploader.core as uploader_core
    from inmind_hub.pool import ClientPool

    config = HubConfig(
        base_url=httpserver.url_for('/'),
        token=TOKEN,
        max_workers=2,
        lfs_upload_batch_size=2,
        max_retries=0,
    ).resolve(env={})
    uploader = LfsUploader(config, REPO, BRANCH)
    items = [make_artifact(tmp_path, name=f'{index}.bin', content=bytes([index])) for index in range(3)]
    created = []

    class CountingPool(ClientPool):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    async def request_batch(group):
        return [(item, {}) for item in group]

    monkeypatch.setattr(uploader_core, 'ClientPool', CountingPool)
    monkeypatch.setattr(uploader, '_request_batch', request_batch)
    async with uploader:
        result = await uploader.upload(items)
    assert result.skipped == 3
    assert len(created) == 1
