"""流式层重试（C12）契约测试：退避重试、断连自动续传、进展续期、耗尽包装、永久错误不重试。

真实 HTTP 服务（pytest-httpserver）覆盖状态码路径；脚本化 stub（复用 C11）
覆盖断连/429 头路径。backoff 压到毫秒级，避免测试被退避拖慢。
"""

from __future__ import annotations

import hashlib

import httpx
import pytest
from werkzeug import Response

from inmind_hub.downloader.resume import meta_path
from inmind_hub.downloader.transfer import _WrittenProgress
from inmind_hub.errors import (
    GiteaDownloadError,
    GiteaDownloadSizeMismatch,
    InmindHubRetryExhausted,
)
from tests.downloader.support import TOKEN, ScriptedClient, ScriptedResponse, git_blob_sha, make_downloader

URL = 'http://objects.example/data'
PAYLOAD = b'0123456789abcdef'
PAYLOAD_SIZE = len(PAYLOAD)
CUT = 7  # 与 make_downloader 的 chunk_size=7 对齐
PROGRESS_PAYLOAD = bytes(range(28))  # 四块，每块恰为一个 chunk_size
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


@pytest.mark.parametrize('kind', ['raw', 'lfs'])
async def test_normal_short_end_retries_from_saved_prefix(httpserver, tmp_path, kind):
    """流正常结束但不足声明大小时，保留并校验前缀，按 Range 继续取剩余字节。"""
    first = ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD[:CUT]])
    second = ScriptedResponse(
        206,
        {
            'Content-Range': f'bytes {CUT}-{PAYLOAD_SIZE - 1}/{PAYLOAD_SIZE}',
            'ETag': '"v1"',
        },
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([first, second])
    verify = (
        {'git_sha': git_blob_sha(PAYLOAD)}
        if kind == 'raw'
        else {'oid': hashlib.sha256(PAYLOAD).hexdigest(), 'lfs': True}
    )
    async with make_downloader(
        httpserver,
        tmp_path,
        max_retries=1,
        backoff_base=0.001,
        backoff_cap=0.001,
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, **verify)

    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert not (tmp_path / '0.part').exists()
    assert not meta_path(tmp_path / '0.part').exists()
    assert [headers['Range'] for _, headers in stub.requests[1:]] == [f'bytes={CUT}-']
    assert stub.requests[1][1]['If-Range'] == '"v1"'


@pytest.mark.parametrize('kind', ['raw', 'lfs'])
async def test_normal_short_end_progress_renews_budget(httpserver, tmp_path, kind):
    """正常短响应的真实落盘净新增与传输异常一样可续期，仍受累计硬上限约束。"""
    payload = PROGRESS_PAYLOAD
    stub = ScriptedClient(
        [
            ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[payload[:7]]),
            ScriptedResponse(
                206,
                {'ETag': '"v1"', 'Content-Range': 'bytes 7-27/28'},
                chunks=[payload[7:14]],
            ),
            ScriptedResponse(
                206,
                {'ETag': '"v1"', 'Content-Range': 'bytes 14-27/28'},
                chunks=[payload[14:]],
            ),
        ]
    )
    verify = (
        {'git_sha': git_blob_sha(payload)}
        if kind == 'raw'
        else {'oid': hashlib.sha256(payload).hexdigest(), 'lfs': True}
    )
    async with make_downloader(
        httpserver,
        tmp_path,
        max_retries=1,
        backoff_base=0.001,
        backoff_cap=0.001,
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, size=len(payload), **verify)

    assert (tmp_path / '0').read_bytes() == payload
    assert not (tmp_path / '0.part').exists()
    assert [headers['Range'] for _, headers in stub.requests[1:]] == ['bytes=7-', 'bytes=14-']
    assert all(headers['If-Range'] == '"v1"' for _, headers in stub.requests[1:])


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


@pytest.mark.parametrize('kind', ['raw', 'lfs'])
async def test_progress_renews_budget_for_raw_and_lfs(httpserver, tmp_path, kind):
    """每次中断前净增一个块：基础额度为 1 时仍能获得第二次重试并完成校验。"""
    payload = PROGRESS_PAYLOAD
    stub = ScriptedClient(
        [
            ScriptedResponse(
                200,
                {'ETag': '"v1"'},
                chunks=[payload[:7]],
                error=httpx.RemoteProtocolError('first interruption'),
            ),
            ScriptedResponse(
                206,
                {'ETag': '"v1"', 'Content-Range': 'bytes 7-13/28'},
                chunks=[payload[7:14]],
                error=httpx.RemoteProtocolError('second interruption'),
            ),
            ScriptedResponse(
                206,
                {'ETag': '"v1"', 'Content-Range': 'bytes 14-27/28'},
                chunks=[payload[14:]],
            ),
        ]
    )
    verify = (
        {'git_sha': git_blob_sha(payload)}
        if kind == 'raw'
        else {'oid': hashlib.sha256(payload).hexdigest(), 'lfs': True}
    )
    async with make_downloader(
        httpserver, tmp_path, max_retries=1, backoff_base=0.001, backoff_cap=0.001
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, size=len(payload), **verify)

    assert (tmp_path / '0').read_bytes() == payload
    assert not (tmp_path / '0.part').exists()
    assert [headers['Range'] for _, headers in stub.requests[1:]] == ['bytes=7-', 'bytes=14-']
    assert all(headers['If-Range'] == '"v1"' for _, headers in stub.requests[1:])


async def test_progress_renewal_is_capped_at_twice_base_budget(httpserver, tmp_path):
    """基础额度 1：即使每轮都有合格进展，也只允许两次重试，第三次失败即耗尽。"""
    payload = PROGRESS_PAYLOAD
    stub = ScriptedClient(
        [
            ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[payload[:7]], error=httpx.RemoteProtocolError('lost')),
            ScriptedResponse(
                206,
                {'ETag': '"v1"', 'Content-Range': 'bytes 7-13/28'},
                chunks=[payload[7:14]],
                error=httpx.RemoteProtocolError('lost'),
            ),
            ScriptedResponse(
                206,
                {'ETag': '"v1"', 'Content-Range': 'bytes 14-20/28'},
                chunks=[payload[14:21]],
                error=httpx.RemoteProtocolError('lost'),
            ),
        ]
    )
    async with make_downloader(
        httpserver, tmp_path, max_retries=1, backoff_base=0.001, backoff_cap=0.001
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted) as info:
            await _stream(downloader, tmp_path, size=len(payload))

    assert info.value.attempts == 3
    assert info.value.original_code == 'GITEA_DOWNLOAD_ERROR'
    assert len(stub.requests) == 3
    assert (tmp_path / '0.part').read_bytes() == payload[:21]
    assert not (tmp_path / '0').exists()


async def test_zero_retry_budget_is_not_renewed_by_progress(httpserver, tmp_path):
    payload = PROGRESS_PAYLOAD
    stub = ScriptedClient(
        [
            ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[payload[:7]], error=httpx.RemoteProtocolError('lost')),
        ]
    )
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted) as info:
            await _stream(downloader, tmp_path, size=len(payload))

    assert info.value.attempts == 1
    assert len(stub.requests) == 1
    assert (tmp_path / '0.part').read_bytes() == payload[:7]
    assert not (tmp_path / '0').exists()


async def test_progress_below_chunk_size_does_not_renew(httpserver, tmp_path):
    """两轮净增分别只有 3 字节，始终不足一个 7 字节门槛，不续期。"""
    stub = ScriptedClient(
        [
            ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD[:3]], error=httpx.RemoteProtocolError('lost')),
            ScriptedResponse(
                206,
                {'ETag': '"v1"', 'Content-Range': 'bytes 3-5/16'},
                chunks=[PAYLOAD[3:6]],
                error=httpx.RemoteProtocolError('lost'),
            ),
        ]
    )
    async with make_downloader(
        httpserver, tmp_path, max_retries=1, backoff_base=0.001, backoff_cap=0.001
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted) as info:
            await _stream(downloader, tmp_path)

    assert info.value.attempts == 2
    assert len(stub.requests) == 2
    assert (tmp_path / '0.part').read_bytes() == PAYLOAD[:6]
    assert not (tmp_path / '0').exists()


async def test_subchunk_progress_accumulates_across_failures(httpserver, tmp_path):
    """3 + 4 字节累计达到门槛后补额，未兑换的尾部进展不因一次失败丢失。"""
    payload = PROGRESS_PAYLOAD
    stub = ScriptedClient(
        [
            ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[payload[:3]], error=httpx.RemoteProtocolError('lost')),
            ScriptedResponse(
                206,
                {'ETag': '"v1"', 'Content-Range': 'bytes 3-6/28'},
                chunks=[payload[3:7]],
                error=httpx.RemoteProtocolError('lost'),
            ),
            ScriptedResponse(
                206,
                {'ETag': '"v1"', 'Content-Range': 'bytes 7-27/28'},
                chunks=[payload[7:]],
            ),
        ]
    )
    async with make_downloader(
        httpserver, tmp_path, max_retries=1, backoff_base=0.001, backoff_cap=0.001
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, size=len(payload))

    assert (tmp_path / '0').read_bytes() == payload
    assert [headers['Range'] for _, headers in stub.requests[1:]] == ['bytes=3-', 'bytes=7-']


async def test_rollback_replay_does_not_count_as_new_progress(httpserver, tmp_path):
    """200 忽略 Range 后重写到原最高位置仍不补额；只允许已获准的那次重试。"""
    payload = PROGRESS_PAYLOAD
    stub = ScriptedClient(
        [
            ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[payload[:7]], error=httpx.RemoteProtocolError('lost')),
            ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[payload[:7]], error=httpx.RemoteProtocolError('lost')),
        ]
    )
    async with make_downloader(
        httpserver, tmp_path, max_retries=1, backoff_base=0.001, backoff_cap=0.001
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted) as info:
            await _stream(downloader, tmp_path, size=len(payload))

    assert info.value.attempts == 2
    assert len(stub.requests) == 2
    assert stub.requests[1][1]['Range'] == 'bytes=7-'
    assert (tmp_path / '0.part').read_bytes() == payload[:7]
    assert not (tmp_path / '0').exists()


class TestWrittenProgress:
    def test_existing_prefix_is_baseline_and_claim_consumes_progress(self):
        progress = _WrittenProgress()
        assert progress.claim(7) is False  # 未成功建立续传现场，不领取

        progress.start(7)
        progress.start(3)  # 首次基线后重试不得重设
        assert progress.claim(0) is False  # 非正门槛不续期
        assert progress.claim(1) is False  # 旧检查点的 7 字节不是本次进展

        progress.observe(5)  # 低于最高已写位置，忽略
        assert progress.claim(1) is False
        progress.observe(10)  # 本次新增 3 字节，尚不足门槛但保留累计
        assert progress.claim(7) is False
        progress.observe(14)  # 累计新增 7 字节，门槛恰好达到
        assert progress.claim(7) is True
        assert progress.claim(1) is False  # 领取后续期基线已前移

    def test_fresh_transfer_observes_only_forward_writes(self):
        progress = _WrittenProgress()
        progress.start(0)
        progress.observe(7)
        assert progress.claim(7) is True
        progress.observe(7)  # 重放同一位置不增加净进展
        progress.observe(3)
        assert progress.claim(1) is False
