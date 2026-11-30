"""流式层重试（C12）契约测试：5xx/429 退避重试、断连自动续传、耗尽包装、永久错误不重试。

真实 HTTP 服务（pytest-httpserver）覆盖状态码路径；脚本化 stub（复用 C11）
覆盖断连/429 头路径。backoff 压到毫秒级，避免测试被退避拖慢。
"""

from __future__ import annotations

import httpx
import pytest
from werkzeug import Response

from inmind_hub.errors import (
    GiteaDownloadError,
    GiteaDownloadSizeMismatch,
    InmindHubRetryExhausted,
)
from tests.downloader.support import TOKEN, ScriptedClient, ScriptedResponse, make_downloader

URL = 'http://objects.example/data'
PAYLOAD = b'0123456789abcdef'
PAYLOAD_SIZE = len(PAYLOAD)
CUT = 7  # 与 make_downloader 的 chunk_size=7 对齐
HEADERS = {'Authorization': f'token {TOKEN}'}
# 毫秒级退避：专注"重试了没有"，不浪费测试时间在等待上
FAST_RETRY = {'max_retries': 5, 'backoff_base': 0.001, 'backoff_cap': 0.001}


async def _stream(downloader, tmp_path, url=URL, size=PAYLOAD_SIZE, **kwargs):
    return await downloader._stream(
        url,
        tmp_path / '0',
        'a.json',
        size,
        headers=dict(HEADERS),
        **kwargs,
    )


async def test_recovers_after_transient_500(httpserver, tmp_path):
    """前 3 次 500 后成功：重试对调用方透明，恰好 4 次请求。"""
    attempts = {'n': 0}

    def handler(request):
        attempts['n'] += 1
        if attempts['n'] <= 3:
            return Response(response=b'boom', status=500)
        return Response(response=PAYLOAD)

    httpserver.expect_request('/objects/data').respond_with_handler(handler)
    async with make_downloader(httpserver, tmp_path, **FAST_RETRY) as downloader:
        await _stream(downloader, tmp_path, url=httpserver.url_for('/objects/data'))
    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert attempts['n'] == 4


async def test_client_error_not_retried(httpserver, tmp_path):
    """404 是确定性结果：立即上抛，不烧重试预算。"""
    attempts = {'n': 0}

    def handler(request):
        attempts['n'] += 1
        return Response(response=b'nope', status=404)

    httpserver.expect_request('/objects/data').respond_with_handler(handler)
    async with make_downloader(httpserver, tmp_path, **FAST_RETRY) as downloader:
        with pytest.raises(GiteaDownloadError):
            await _stream(downloader, tmp_path, url=httpserver.url_for('/objects/data'))
    assert attempts['n'] == 1


async def test_retry_exhaustion_raises_wrapped(httpserver, tmp_path):
    """永久 503：耗尽抛 InmindHubRetryExhausted，保留 code/path/status/attempts。"""
    attempts = {'n': 0}

    def handler(request):
        attempts['n'] += 1
        return Response(response=b'boom', status=503)

    httpserver.expect_request('/objects/data').respond_with_handler(handler)
    async with make_downloader(
        httpserver, tmp_path, max_retries=2, backoff_base=0.001, backoff_cap=0.001
    ) as downloader:
        with pytest.raises(InmindHubRetryExhausted) as info:
            await _stream(downloader, tmp_path, url=httpserver.url_for('/objects/data'))
    exc = info.value
    assert exc.attempts == 3  # 1 次初始 + 2 次重试
    assert exc.original_code == 'GITEA_DOWNLOAD_ERROR'
    assert exc.status_code == 503
    assert exc.path == 'a.json'
    assert attempts['n'] == 3


async def test_disconnect_retry_resumes_from_breakpoint(httpserver, tmp_path):
    """断连重试（C12 × C11 集成）：重入传输按 sidecar 自动续传，不重复请求已有字节。"""
    first = ScriptedResponse(
        200,
        {'ETag': '"v1"'},
        chunks=[PAYLOAD[:CUT]],
        error=httpx.RemoteProtocolError('connection lost mid-body'),
    )
    second = ScriptedResponse(
        206,
        {'Content-Range': f'bytes {CUT}-{PAYLOAD_SIZE - 1}/{PAYLOAD_SIZE}', 'ETag': '"v1"'},
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([first, second])
    async with make_downloader(
        httpserver, tmp_path, max_retries=2, backoff_base=0.001, backoff_cap=0.001
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)
    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert len(stub.requests) == 2  # 初始尝试 + 一次续传重试
    _, headers2 = stub.requests[1]
    assert headers2['Range'] == f'bytes={CUT}-'
    assert headers2['If-Range'] == '"v1"'


async def test_429_respects_retry_after(httpserver, tmp_path):
    """429 的 Retry-After 挂到异常属性，优先于指数退避；随后成功。"""
    stub = ScriptedClient(
        [
            ScriptedResponse(429, {'Retry-After': '0'}),
            ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD]),
        ]
    )
    # backoff_base=0.5：若 Retry-After 未生效会真的退避 0.5s+；用例秒过即证明被采纳
    async with make_downloader(httpserver, tmp_path, max_retries=2, backoff_base=0.5, backoff_cap=1.0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)
    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert len(stub.requests) == 2


async def test_size_mismatch_not_retried(httpserver, tmp_path):
    """大小不匹配是永久性错误：不重试、碎片按 C11 约定删除。"""
    stub = ScriptedClient(
        [
            ScriptedResponse(200, chunks=[PAYLOAD]),
            # 若误重试会消费这个响应；断言它原样留在队列中
            ScriptedResponse(200, chunks=[PAYLOAD]),
        ]
    )
    async with make_downloader(httpserver, tmp_path, **FAST_RETRY) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        # 声明 15 字节、实际 16：超额即视为损坏
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path, size=PAYLOAD_SIZE - 1)
    assert len(stub.requests) == 1
    assert not (tmp_path / '0.part').exists()


async def test_lfs_batch_transient_500_is_retried(httpserver, tmp_path):
    attempts = 0
    oid = 'a' * 64

    def handler(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return Response(response='{}', status=500, content_type='application/json')
        return Response(
            response='{"transfer":"basic","objects":[{"oid":"' + oid + '","size":16,'
            '"actions":{"download":{"href":"' + URL + '"}}}]}',
            content_type='application/vnd.git-lfs+json',
        )

    httpserver.expect_request('/owner/repo.git/info/lfs/objects/batch').respond_with_handler(handler)
    async with make_downloader(httpserver, tmp_path, **FAST_RETRY) as downloader:
        href, _ = await downloader._lfs_action({'oid': oid, 'size': 16}, 'a.bin')
    assert href == URL
    assert attempts == 2
