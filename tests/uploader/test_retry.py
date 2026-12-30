"""上传方向重试（C15）契约测试：5xx 退避重试、4xx 不重试、耗尽包装、断连恢复、重试下进度不越界。

与下载侧 test_downloader_retry.py 对位，覆盖上传特有的差异：

- PUT 没有 Range 续传语义：每次重试从头重发整个实体（不是续传）；已交出
  内容但结果未知时先重询 Batch，已有对象不再重发，仍缺失才用新动作重发；
- 进度句柄按"每次尝试重新 file_start"回滚上一轮计数，
  重试成功后 snapshot.bytes_done 必须等于文件大小（不重复累计）；
- verify（POST 二次确认）与 PUT 共用同一重试策略。

真实 HTTP 服务（pytest-httpserver）覆盖状态码路径；脚本化 stub 覆盖
连接类异常路径（client.put 直接抛 httpx.ConnectError）。
"""

from __future__ import annotations

import json
import re

import httpx
import pytest
from werkzeug import Response

from inmind_hub.config import HubConfig
from inmind_hub.errors import GiteaLfsUploadError, GiteaLfsVerifyError, InmindHubRetryExhausted
from inmind_hub.progress import TransferHandle
from inmind_hub.uploader import LfsUploader, UploadResult
from inmind_hub.uploader.transfer import put_entity, verify_object
from tests.uploader.support import (
    BATCH_URI,
    OID,
    REPO,
    SIZE,
    VERIFY_URI,
    make_artifact,
    make_uploader,
    upload_row,
)

# 毫秒级退避：专注"重试了没有"，不浪费测试时间在等待上
FAST_RETRY = {'max_retries': 5, 'backoff_base': 0.001, 'backoff_cap': 0.001}


# ---------------------------------------------------------------------------
# 脚本化 stub：上传方向走 client.put / client.post（非流式），
# 响应只需 status_code / headers / aclose()。
# ---------------------------------------------------------------------------


class _StubResponse:
    """put_entity / verify_object 需要的最小响应面。"""

    def __init__(self, status: int):
        self.status_code = status
        self.headers: dict[str, str] = {}

    async def aclose(self) -> None:
        pass


class _CookieJar:
    def clear(self) -> None:
        pass


class _FailAfterBody:
    """请求体已全部交给传输层后才出现的异常，模拟服务端已收妥但响应丢失。"""

    def __init__(self, error: Exception):
        self.error = error


class _ScriptedClient:
    """按序消费预编排结果（响应或异常）；记录每次 put/post 供断言。

    只拦截 uploader._client（串行路径的传输客户端）；Batch 申请由
    LfsBatchRequester 持有的原始客户端负责，不经这里。
    """

    def __init__(self, outcomes: list[object]):
        self.outcomes = list(outcomes)
        self.puts: list[str] = []
        self.posts: list[str] = []

    async def put(self, url: str, **kwargs: object) -> _StubResponse:
        self.puts.append(url)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, _FailAfterBody):
            content = kwargs.get('content')
            if content is not None and hasattr(content, '__aiter__'):
                async for _chunk in content:
                    pass
            raise outcome.error
        if isinstance(outcome, Exception):
            raise outcome
        content = kwargs.get('content')
        if content is not None and hasattr(content, '__aiter__'):
            # 成功响应前消费请求体，模拟真实传输，让上传层能核对完整内容。
            async for _chunk in content:
                pass
        return outcome  # type: ignore[return-value]

    async def post(self, url: str, **kwargs: object) -> _StubResponse:
        self.posts.append(url)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome  # type: ignore[return-value]

    @property
    def cookies(self) -> _CookieJar:
        return _CookieJar()

    async def aclose(self) -> None:
        pass


def _uploader_with_stub(httpserver, tmp_path, stub: _ScriptedClient, *, progress=None, **retry_kwargs):
    """串行路径（max_workers=1）+ 替换传输客户端为脚本化 stub 的上传器。

    串行路径的 PUT/verify 直接用 uploader._client，stub 才能生效；
    真实 HTTP 服务只承担 Batch 申请（LfsBatchRequester 持有原始客户端）。
    """
    cfg = HubConfig(
        base_url=httpserver.url_for('/'),
        token='fake-gitea-secret',
        chunk_size=7,
        max_workers=1,
        **retry_kwargs,
    ).resolve(env={})
    uploader = LfsUploader(cfg, REPO, 'out', progress=progress)
    uploader._client = stub  # type: ignore[assignment]
    return uploader


# ---------------------------------------------------------------------------
# 网络异常与成功路径的资源清理
# ---------------------------------------------------------------------------


async def test_put_network_error_clears_cookies(tmp_path):
    def fail_request(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('连接失败', request=request)

    item = make_artifact(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_request)) as client:
        client.cookies.set('session', 'secret')
        with pytest.raises(GiteaLfsUploadError):
            await put_entity(
                client,
                'https://objects.example/obj',
                {},
                local_path=item.local_path,
                size=item.size,
                path=item.path,
                chunk_size=7,
            )
        assert len(client.cookies) == 0


@pytest.mark.parametrize('changed_content', [b'PNG-CONTENT', b'short'])
async def test_put_rejects_file_changed_after_scan(tmp_path, changed_content):
    item = make_artifact(tmp_path)
    item.local_path.write_bytes(changed_content)

    def succeed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(succeed)) as client:
        with pytest.raises(GiteaLfsUploadError) as error:
            await put_entity(
                client,
                'https://objects.example/obj',
                {},
                local_path=item.local_path,
                size=item.size,
                oid=item.sha256,
                path=item.path,
                chunk_size=7,
            )
    assert error.value.retryable is False
    assert '扫描后发生变化' in str(error.value)


async def test_changed_file_does_not_call_verify(httpserver, tmp_path):
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps(
                {
                    'objects': [
                        upload_row(
                            href=httpserver.url_for('/obj'),
                            verify_href=httpserver.url_for(VERIFY_URI),
                        )
                    ]
                }
            ).encode(),
            content_type='application/json',
        )
    )
    calls = {'put': 0, 'verify': 0}

    def put_handler(request):
        calls['put'] += 1
        return Response(response=b'', status=200)

    def verify_handler(request):
        calls['verify'] += 1
        return Response(response=b'', status=200)

    httpserver.expect_oneshot_request('/obj').respond_with_handler(put_handler)
    httpserver.expect_request(VERIFY_URI).respond_with_handler(verify_handler)
    item = make_artifact(tmp_path)
    item.local_path.write_bytes(b'PNG-CONTENT')
    async with make_uploader(httpserver, max_retries=0) as uploader:
        with pytest.raises(GiteaLfsUploadError, match='扫描后发生变化'):
            await uploader.upload([item])

    assert calls == {'put': 1, 'verify': 0}


async def test_verify_network_error_clears_cookies():
    def fail_request(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('连接失败', request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_request)) as client:
        client.cookies.set('session', 'secret')
        with pytest.raises(GiteaLfsVerifyError):
            await verify_object(
                client,
                'https://gitea.example/verify',
                {},
                oid=OID,
                size=SIZE,
                path='a.png',
            )
        assert len(client.cookies) == 0


async def test_put_and_verify_success_close_responses_and_clear_cookies(tmp_path):
    responses: list[httpx.Response] = []

    def succeed(request: httpx.Request) -> httpx.Response:
        response = httpx.Response(200)
        responses.append(response)
        return response

    item = make_artifact(tmp_path)
    async with httpx.AsyncClient(transport=httpx.MockTransport(succeed)) as client:
        client.cookies.set('session', 'secret')
        assert (
            await put_entity(
                client,
                'https://objects.example/obj',
                {},
                local_path=item.local_path,
                size=item.size,
                oid=item.sha256,
                path=item.path,
                chunk_size=7,
            )
            == SIZE
        )
        assert len(client.cookies) == 0

        client.cookies.set('session', 'secret')
        await verify_object(
            client,
            'https://gitea.example/verify',
            {},
            oid=OID,
            size=SIZE,
            path='a.png',
        )
        assert len(client.cookies) == 0

    assert len(responses) == 2
    assert all(response.is_closed for response in responses)


# ---------------------------------------------------------------------------
# PUT 状态码路径（真实 HTTP 服务；对象存活在 object_server 上）
# ---------------------------------------------------------------------------


async def test_recovers_after_transient_500_on_put(httpserver, tmp_path, object_server):
    """PUT 前 3 次 500 后成功：重试对调用方透明，恰好 4 次 PUT。"""
    attempts = {'n': 0}

    def put_handler(request):
        attempts['n'] += 1
        if attempts['n'] <= 3:
            return Response(response=b'boom', status=500)
        return Response(status=200)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    object_server.expect_request('/obj').respond_with_handler(put_handler)

    async with make_uploader(httpserver, **FAST_RETRY) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result.uploaded == 1
    assert result.bytes_sent == SIZE
    assert attempts['n'] == 4


async def test_put_client_error_not_retried(httpserver, tmp_path, object_server):
    """400 是确定性结果：立即上抛原始错误（不包装耗尽），PUT 恰好 1 次。"""
    attempts = {'n': 0}

    def put_handler(request):
        attempts['n'] += 1
        return Response(response=b'nope', status=400)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    object_server.expect_request('/obj').respond_with_handler(put_handler)

    async with make_uploader(httpserver, **FAST_RETRY) as uploader:
        with pytest.raises(GiteaLfsUploadError) as info:
            await uploader.upload([make_artifact(tmp_path)])
    assert info.value.status_code == 400
    assert attempts['n'] == 1


async def test_retry_exhaustion_raises_wrapped(httpserver, tmp_path, object_server):
    """永久 503：耗尽抛 InmindHubRetryExhausted，保留 code/path/status/attempts。"""
    attempts = {'n': 0}

    def put_handler(request):
        attempts['n'] += 1
        return Response(response=b'boom', status=503)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    object_server.expect_request('/obj').respond_with_handler(put_handler)

    async with make_uploader(httpserver, max_retries=2, backoff_base=0.001, backoff_cap=0.001) as uploader:
        with pytest.raises(InmindHubRetryExhausted) as info:
            await uploader.upload([make_artifact(tmp_path)])
    exc = info.value
    assert exc.attempts == 3  # 1 次初始 + 2 次重试
    assert exc.original_code == 'GITEA_LFS_UPLOAD_ERROR'
    assert exc.status_code == 503
    assert exc.path == 'a.png'
    assert attempts['n'] == 3


async def test_verify_recovers_after_transient_500(httpserver, tmp_path, object_server):
    """verify 阶段 500 后成功：PUT 恰好 1 次，verify 恰好 2 次。"""
    puts = {'n': 0}
    verifies = {'n': 0}

    def put_handler(request):
        puts['n'] += 1
        return Response(status=200)

    def verify_handler(request):
        verifies['n'] += 1
        if verifies['n'] == 1:
            return Response(response=b'boom', status=500)
        return Response(status=200)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps(
                {
                    'objects': [
                        upload_row(
                            href=object_server.url_for('/obj'),
                            verify_href=httpserver.url_for(VERIFY_URI),
                        )
                    ]
                }
            ).encode(),
            content_type='application/json',
        )
    )
    object_server.expect_request('/obj').respond_with_handler(put_handler)
    httpserver.expect_request(VERIFY_URI).respond_with_handler(verify_handler)

    async with make_uploader(httpserver, **FAST_RETRY) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result.uploaded == 1
    assert puts['n'] == 1
    assert verifies['n'] == 2


# ---------------------------------------------------------------------------
# 连接类异常路径（脚本化 stub；PUT 每次重试从头重发，无续传语义）
# ---------------------------------------------------------------------------


async def test_disconnect_retried_from_scratch(httpserver, tmp_path):
    """PUT 中途连接重置：默认 502 可重试，重发整个实体后成功。"""
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href='http://objects.example/obj')]}).encode(),
            content_type='application/json',
        )
    )
    stub = _ScriptedClient(
        [
            httpx.ConnectError('connection reset'),
            httpx.ConnectError('connection reset'),
            _StubResponse(200),
        ]
    )
    async with _uploader_with_stub(httpserver, tmp_path, stub, **FAST_RETRY) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result.uploaded == 1
    assert result.bytes_sent == SIZE
    # 3 次尝试 = 初始 1 次 + 重试 2 次；每次都是完整重发（PUT 无续传）
    assert len(stub.puts) == 3


async def test_timeout_retried(httpserver, tmp_path):
    """写超时映射 InmindExportTimeout（504，可重试），随后成功。"""
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href='http://objects.example/obj')]}).encode(),
            content_type='application/json',
        )
    )
    stub = _ScriptedClient(
        [
            httpx.WriteTimeout('send timed out'),
            _StubResponse(200),
        ]
    )
    async with _uploader_with_stub(httpserver, tmp_path, stub, **FAST_RETRY) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result.uploaded == 1
    assert len(stub.puts) == 2


# ---------------------------------------------------------------------------
# 重试下的进度语义：回滚后重新累计，done <= total 恒成立
# ---------------------------------------------------------------------------


async def test_progress_not_inflated_by_retry(httpserver, tmp_path, object_server):
    """PUT 失败重试成功：重发字节不重复累计，最终 snapshot.bytes_done == SIZE。"""
    attempts = {'n': 0}

    def put_handler(request):
        attempts['n'] += 1
        if attempts['n'] == 1:
            return Response(response=b'boom', status=500)
        return Response(status=200)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    object_server.expect_request('/obj').respond_with_handler(put_handler)

    handle = TransferHandle()
    events: list = []
    handle.on_event(events.append)

    async with make_uploader(httpserver, progress=handle, **FAST_RETRY) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result.uploaded == 1

    snap = handle.snapshot()
    # 关键不变量：重试重发的字节被上一轮 file_start 回滚，绝不重复累计。
    assert snap.bytes_done == SIZE
    assert snap.bytes_done <= snap.bytes_total
    assert snap.files_done == 1
    # 每次尝试各发一次 file_start（回滚语义），最终恰好一次 file_done。
    assert [e.kind for e in events].count('file_start') == 2
    assert [e.kind for e in events].count('file_done') == 1
    assert [e.kind for e in events].count('file_failed') == 0


async def test_progress_failed_once_after_exhaustion(httpserver, tmp_path, object_server):
    """重试耗尽：file_failed 恰好一次（非每次尝试一次）。"""
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    object_server.expect_request('/obj').respond_with_response(Response(response=b'boom', status=503))

    handle = TransferHandle()
    events: list = []
    handle.on_event(events.append)

    async with make_uploader(
        httpserver, progress=handle, max_retries=2, backoff_base=0.001, backoff_cap=0.001
    ) as uploader:
        with pytest.raises(InmindHubRetryExhausted):
            await uploader.upload([make_artifact(tmp_path)])
    assert [e.kind for e in events].count('file_failed') == 1
    snap = handle.snapshot()
    # 失败文件连同部分字节被剔除：done 不超过 total。
    assert snap.bytes_done <= snap.bytes_total


async def test_lfs_batch_transient_500_is_retried(httpserver, tmp_path):
    attempts = 0

    def handler(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return Response(response='{}', status=500, content_type='application/json')
        return Response(
            response='{"transfer":"basic","objects":[{"oid":"' + OID + '","size":' + str(SIZE) + ',"actions":{}}]}',
            content_type='application/vnd.git-lfs+json',
        )

    httpserver.expect_request(BATCH_URI).respond_with_handler(handler)
    async with make_uploader(httpserver, max_retries=1, backoff_base=0.001, backoff_cap=0.001) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result.skipped == 1
    assert attempts == 2


# ---------------------------------------------------------------------------
# PUT 结果不明：先重询动作，再决定跳过实体或使用新动作重试
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'error',
    [httpx.ReadTimeout('response lost'), httpx.RemoteProtocolError('connection lost')],
    ids=['timeout', 'connection'],
)
async def test_lost_put_response_reconciles_without_resend(httpserver, tmp_path, error):
    """实体已全部交出但响应丢失：刷新后服务端已有则零重发，并调用新 verify。"""
    stale_verify = 'https://objects.example/verify-stale'
    fresh_verify = 'https://objects.example/verify-fresh'
    batches: list[dict] = []

    def batch_handler(request) -> Response:
        batches.append(request.json)
        if len(batches) == 1:
            row = upload_row(href='https://objects.example/upload-original', verify_href=stale_verify)
        else:
            row = {
                'oid': OID,
                'size': SIZE,
                'actions': {'verify': {'href': fresh_verify, 'header': {}}},
            }
        return Response(
            response=json.dumps({'objects': [row]}),
            content_type='application/vnd.git-lfs+json',
        )

    httpserver.expect_request(re.compile(BATCH_URI)).respond_with_handler(batch_handler)
    stub = _ScriptedClient([_FailAfterBody(error), _StubResponse(200)])
    handle = TransferHandle()
    events: list = []
    handle.on_event(events.append)
    async with _uploader_with_stub(httpserver, tmp_path, stub, progress=handle, **FAST_RETRY) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])

    assert result == UploadResult(uploaded=1, skipped=0, bytes_sent=SIZE)
    assert stub.puts == ['https://objects.example/upload-original']
    assert stub.posts == [fresh_verify]
    assert [batch['objects'] for batch in batches] == [[{'oid': OID, 'size': SIZE}]] * 2
    assert [event.kind for event in events] == ['file_start', 'file_bytes', 'file_bytes', 'file_done']
    assert [event.kind for event in events].count('file_start') == 1
    assert [event.kind for event in events].count('file_failed') == 0
    assert handle.snapshot().bytes_done == SIZE
    assert handle.snapshot().files_done == 1


async def test_ambiguous_put_retries_with_refreshed_upload_action(httpserver, tmp_path):
    """刷新后仍要求上传：下一次 PUT 必须用新 href，成功后沿用新 verify。"""
    original_upload = 'https://objects.example/upload-original'
    fresh_upload = 'https://objects.example/upload-fresh'
    fresh_verify = 'https://objects.example/verify-fresh'
    calls = 0

    def batch_handler(request) -> Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            row = upload_row(href=original_upload, verify_href='https://objects.example/verify-stale')
        else:
            row = upload_row(href=fresh_upload, verify_href=fresh_verify)
        return Response(
            response=json.dumps({'objects': [row]}),
            content_type='application/vnd.git-lfs+json',
        )

    httpserver.expect_request(re.compile(BATCH_URI)).respond_with_handler(batch_handler)
    stub = _ScriptedClient(
        [
            _FailAfterBody(httpx.ReadTimeout('response lost')),
            _StubResponse(200),
            _StubResponse(200),
        ]
    )
    async with _uploader_with_stub(httpserver, tmp_path, stub, **FAST_RETRY) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])

    assert result == UploadResult(uploaded=1, skipped=0, bytes_sent=SIZE)
    assert calls == 2
    assert stub.puts == [original_upload, fresh_upload]
    assert stub.posts == [fresh_verify]


async def test_repeated_ambiguous_put_is_bounded_and_refreshes_each_action(httpserver, tmp_path):
    """每次结果不明都先重询；仍缺失时最多原重试次数加一次 PUT，耗尽不 verify。"""
    batch_count = 0

    def batch_handler(request) -> Response:
        nonlocal batch_count
        batch_count += 1
        row = upload_row(
            href=f'https://objects.example/upload-{batch_count}',
            verify_href=f'https://objects.example/verify-{batch_count}',
        )
        return Response(
            response=json.dumps({'objects': [row]}),
            content_type='application/vnd.git-lfs+json',
        )

    httpserver.expect_request(re.compile(BATCH_URI)).respond_with_handler(batch_handler)
    stub = _ScriptedClient([_FailAfterBody(httpx.ReadTimeout('still missing')) for _ in range(3)])
    async with _uploader_with_stub(
        httpserver, tmp_path, stub, max_retries=2, backoff_base=0.001, backoff_cap=0.001
    ) as uploader:
        with pytest.raises(InmindHubRetryExhausted) as info:
            await uploader.upload([make_artifact(tmp_path)])

    assert info.value.original_code == 'INMIND_EXPORT_TIMEOUT'
    assert info.value.attempts == 3
    assert batch_count == 4
    assert stub.puts == [f'https://objects.example/upload-{index}' for index in range(1, 4)]
    assert stub.posts == []


async def test_reconciliation_query_failure_does_not_resend(httpserver, tmp_path):
    """PUT 已交出内容但重询失败：及时失败，不把重询异常当作再次 PUT 的理由。"""
    batch_count = 0

    def batch_handler(request) -> Response:
        nonlocal batch_count
        batch_count += 1
        if batch_count == 1:
            return Response(
                response=json.dumps({'objects': [upload_row(href='https://objects.example/upload-original')]}),
                content_type='application/vnd.git-lfs+json',
            )
        return Response(status=500, content_type='application/json')

    httpserver.expect_request(re.compile(BATCH_URI)).respond_with_handler(batch_handler)
    stub = _ScriptedClient([_FailAfterBody(httpx.ReadTimeout('response lost'))])
    handle = TransferHandle()
    events: list = []
    handle.on_event(events.append)
    async with _uploader_with_stub(httpserver, tmp_path, stub, progress=handle, max_retries=0) as uploader:
        with pytest.raises(InmindHubRetryExhausted) as info:
            await uploader.upload([make_artifact(tmp_path)])

    assert info.value.original_code == 'GITEA_LFS_UPLOAD_ERROR'
    assert info.value.status_code == 500
    assert info.value.attempts == 1
    assert batch_count == 2
    assert stub.puts == ['https://objects.example/upload-original']
    assert stub.posts == []
    assert [event.kind for event in events].count('file_failed') == 1
    assert handle.snapshot().files_done == 0


async def test_invalid_refreshed_action_is_not_retried(httpserver, tmp_path):
    """刷新动作也经过原 URL/凭证安全校验；非法动作立即失败且不泄露地址。"""
    batch_count = 0

    def batch_handler(request) -> Response:
        nonlocal batch_count
        batch_count += 1
        href = (
            'https://objects.example/upload-original'
            if batch_count == 1
            else 'https://user:pass@objects.example/upload-refreshed'
        )
        return Response(
            response=json.dumps({'objects': [upload_row(href=href)]}),
            content_type='application/vnd.git-lfs+json',
        )

    httpserver.expect_request(re.compile(BATCH_URI)).respond_with_handler(batch_handler)
    stub = _ScriptedClient([_FailAfterBody(httpx.ReadTimeout('response lost'))])
    async with _uploader_with_stub(httpserver, tmp_path, stub, **FAST_RETRY) as uploader:
        with pytest.raises(GiteaLfsUploadError) as info:
            await uploader.upload([make_artifact(tmp_path)])

    assert str(info.value) == 'Git LFS 上传地址无效'
    assert info.value.retryable is False
    assert 'user:pass' not in str(info.value)
    assert batch_count == 2
    assert stub.puts == ['https://objects.example/upload-original']
    assert stub.posts == []
