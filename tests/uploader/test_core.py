"""上传器契约测试：平移 Label Studio test_inmind_lfs.py，改用真实 HTTP 服务。

Batch 申请与 PUT/verify 均经 pytest-httpserver 真实传输；跨源对象存储用第二个
真实 HTTP 服务（object_server）模拟，逐条对应 LS 凭证边界安全约束：
跨源 PUT 绝不携带 Gitea Token、同源 verify 回退 token 头、禁跳重定向、
错误信息不泄露凭证原文。
"""

from __future__ import annotations

import json
import re
import time

import httpx
import pytest
from werkzeug import Request, Response

import inmind_hub.uploader.transfer as upload_transfer
from inmind_hub.config import DEFAULT_LFS_USER_AGENT, HubConfig
from inmind_hub.errors import (
    GiteaAuthenticationError,
    GiteaLfsUploadError,
    GiteaPermissionDenied,
    InmindHubRetryExhausted,
)
from inmind_hub.retry import RetryPolicy
from inmind_hub.uploader import LfsUploader, UploadResult, valid_branch_name
from inmind_hub.uploader.batch import LfsBatchRequester
from tests.uploader.support import (
    BATCH_URI,
    BRANCH,
    DATA,
    OID,
    REPO,
    SIZE,
    TOKEN,
    VERIFY_URI,
    make_artifact,
    make_uploader,
    upload_row,
)


async def test_file_chunks_offloads_disk_reads(tmp_path, monkeypatch):
    """上传文件读取经工作线程执行，分块内容和进度回调保持原顺序。"""
    path = tmp_path / 'payload.bin'
    path.write_bytes(DATA)
    calls = []
    real_to_thread = upload_transfer.asyncio.to_thread

    async def recorded_to_thread(func, /, *args, **kwargs):
        calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(upload_transfer.asyncio, 'to_thread', recorded_to_thread)
    seen = []
    chunks = [chunk async for chunk in upload_transfer._file_chunks(path, 7, seen.append)]

    assert b''.join(chunks) == DATA
    assert seen == [7, len(DATA) - 7]
    assert [func.__name__ for func in calls] == ['read', 'read', 'read']


# ---------------------------------------------------------------------------
# 凭证边界（LS test_inmind_lfs.py 第 1 个测试的 SDK 化）
# ---------------------------------------------------------------------------


async def test_upload_verify_credentials_boundary(httpserver, tmp_path, object_server):
    seen_batch: dict = {}
    seen_put: dict = {}
    seen_verify: dict = {}

    def batch_handler(request: Request) -> Response:
        seen_batch['auth'] = request.headers.get('Authorization')
        seen_batch['body'] = request.json
        return Response(
            response=json.dumps(
                {
                    'objects': [
                        upload_row(
                            href=f'{object_server.url_for("/")}obj',
                            verify_href=httpserver.url_for(VERIFY_URI),
                        )
                    ]
                }
            ),
            content_type='application/vnd.git-lfs+json',
        )

    def put_handler(request: Request) -> Response:
        seen_put['auth'] = request.headers.get('Authorization')
        seen_put['ua'] = request.headers.get('User-Agent')
        seen_put['length'] = request.headers.get('Content-Length')
        seen_put['content_type'] = request.headers.get('Content-Type')
        seen_put['body'] = request.data
        return Response(status=200)

    def verify_handler(request: Request) -> Response:
        seen_verify['auth'] = request.headers.get('Authorization')
        seen_verify['content_type'] = request.headers.get('Content-Type')
        seen_verify['body'] = request.json
        return Response(status=200)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_handler(batch_handler)
    httpserver.expect_oneshot_request(VERIFY_URI).respond_with_handler(verify_handler)
    object_server.expect_oneshot_request('/obj').respond_with_handler(put_handler)

    item = make_artifact(tmp_path)
    async with make_uploader(httpserver) as uploader:
        # 同一实体重复传入只申请一次（sha256 去重）。
        result = await uploader.upload([item, item])

    assert result == UploadResult(uploaded=1, skipped=0, bytes_sent=SIZE)
    # Batch：去重后只有一个对象，ref 指向目标分支。
    assert [o['oid'] for o in seen_batch['body']['objects']] == [OID]
    assert seen_batch['body']['operation'] == 'upload'
    assert seen_batch['body']['transfers'] == ['basic']
    assert seen_batch['body']['ref'] == {'name': f'refs/heads/{BRANCH}'}
    assert seen_batch['auth'] == f'token {TOKEN}'
    # 跨源 PUT：action 未给 Authorization 时绝不回退 Gitea Token（匿名 PUT）。
    assert seen_put['auth'] is None
    assert (seen_put['ua'] or '').startswith(DEFAULT_LFS_USER_AGENT.split(' ')[0])
    assert seen_put['length'] == str(SIZE)
    assert seen_put['content_type'] == 'application/octet-stream'
    assert seen_put['body'] == DATA
    # 同源 verify：action 未给 Authorization 时回退 token 头。
    assert seen_verify['auth'] == f'token {TOKEN}'
    assert seen_verify['content_type'] == 'application/vnd.git-lfs+json'
    assert seen_verify['body'] == {'oid': OID, 'size': SIZE}


async def test_action_content_types_are_preserved(httpserver, tmp_path, object_server):
    """显式 Content-Type 参与对象存储签名时，PUT 与 verify 都不能被默认值覆盖。"""
    upload_type = 'image/png'
    verify_type = 'application/vnd.example.verify+json'
    seen_put: dict = {}
    seen_verify: dict = {}

    def batch_handler(request: Request) -> Response:
        return Response(
            response=json.dumps(
                {
                    'objects': [
                        upload_row(
                            href=object_server.url_for('/obj'),
                            headers={'Content-Type': upload_type},
                            verify_href=httpserver.url_for(VERIFY_URI),
                            verify_headers={'content-type': verify_type},
                        )
                    ]
                }
            ),
            content_type='application/vnd.git-lfs+json',
        )

    def put_handler(request: Request) -> Response:
        seen_put['content_type'] = request.headers.get('Content-Type')
        seen_put['body'] = request.data
        return Response(status=200)

    def verify_handler(request: Request) -> Response:
        seen_verify['content_type'] = request.headers.get('Content-Type')
        seen_verify['body'] = request.json
        return Response(status=200)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_handler(batch_handler)
    httpserver.expect_oneshot_request(VERIFY_URI).respond_with_handler(verify_handler)
    object_server.expect_oneshot_request('/obj').respond_with_handler(put_handler)

    async with make_uploader(httpserver) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])

    assert result == UploadResult(uploaded=1, skipped=0, bytes_sent=SIZE)
    assert seen_put == {'content_type': upload_type, 'body': DATA}
    assert seen_verify == {'content_type': verify_type, 'body': {'oid': OID, 'size': SIZE}}


async def test_cross_origin_put_never_carries_token(httpserver, tmp_path, object_server):
    """PUT 到跨源对象存储：action 有签名 Authorization 时用它，且绝不带 Gitea Token。"""

    def batch_handler(request: Request) -> Response:
        return Response(
            response=json.dumps(
                {
                    'objects': [
                        upload_row(
                            href=f'{object_server.url_for("/")}obj',
                            headers={'Authorization': 'signed'},
                        )
                    ]
                }
            ),
            content_type='application/vnd.git-lfs+json',
        )

    seen_put: dict = {}

    def put_handler(request: Request) -> Response:
        seen_put['auth'] = request.headers.get('Authorization')
        return Response(status=200)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_handler(batch_handler)
    object_server.expect_oneshot_request('/obj').respond_with_handler(put_handler)

    async with make_uploader(httpserver) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result.uploaded == 1
    assert seen_put['auth'] == 'signed'


# ---------------------------------------------------------------------------
# Batch 校验矩阵：整批拒绝且不发 PUT（LS 第 2 个测试）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('kind', ['missing', 'duplicate', 'size', 'error', 'html', 'transfer'])
async def test_invalid_batch_prevents_put(httpserver, tmp_path, object_server, kind):
    row = {'oid': OID, 'size': SIZE}
    body = {'objects': [row]}
    content_type = 'application/vnd.git-lfs+json'
    if kind == 'missing':
        body['objects'] = []
    elif kind == 'duplicate':
        body['objects'].append(dict(row))
    elif kind == 'size':
        row['size'] = SIZE + 1
    elif kind == 'error':
        row['error'] = {'message': 'secret'}
    elif kind == 'html':
        content_type = 'text/html'
    elif kind == 'transfer':
        body['transfer'] = 'other'

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps(body).encode(),
            content_type=content_type,
        )
    )

    async with make_uploader(httpserver) as uploader:
        with pytest.raises(GiteaLfsUploadError) as error:
            await uploader.upload([make_artifact(tmp_path)])
    assert 'secret' not in str(error.value)
    # object_server 没有任何 handler：发出 PUT 即连接失败，这里断言没发生请求。
    assert not object_server.log


@pytest.mark.parametrize(
    ('status', 'error_type'),
    [(401, GiteaAuthenticationError), (403, GiteaPermissionDenied)],
)
async def test_batch_credential_status_uses_specific_error(httpserver, tmp_path, status, error_type):
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(response=json.dumps({}), status=status, content_type='application/json')
    )
    async with make_uploader(httpserver) as uploader:
        with pytest.raises(error_type) as info:
            await uploader.upload([make_artifact(tmp_path)])
    assert info.value.status_code == status


async def test_batch_error_preserves_real_status(httpserver, tmp_path):
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(response=json.dumps({}), status=400, content_type='application/json')
    )
    async with make_uploader(httpserver) as uploader:
        with pytest.raises(GiteaLfsUploadError) as info:
            await uploader.upload([make_artifact(tmp_path)])
    assert info.value.status_code == 400


async def test_batch_invalid_media_type_preserves_response_error_contract(httpserver, tmp_path):
    """HTTP 200 的媒体类型错误仍按响应格式失败处理。"""
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(response=b'<html>error</html>', status=200, content_type='text/html')
    )
    async with make_uploader(httpserver) as uploader:
        with pytest.raises(GiteaLfsUploadError) as info:
            await uploader.upload([make_artifact(tmp_path)])
    assert info.value.status_code == 502


async def test_batch_network_error_clears_cookies(tmp_path):
    def fail_request(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('连接失败', request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_request)) as client:
        client.cookies.set('session', 'secret')
        requester = LfsBatchRequester(
            client,
            base='https://gitea.example',
            repo_quoted='owner/repo',
            token=None,
            lfs_user_agent='git-lfs/test',
            branch='out',
            retry=RetryPolicy(max_retries=0),
        )
        with pytest.raises(InmindHubRetryExhausted):
            await requester.request_upload_actions([make_artifact(tmp_path)])
        assert len(client.cookies) == 0


# ---------------------------------------------------------------------------
# 服务端已有对象与零字节（LS 第 3 个测试）
# ---------------------------------------------------------------------------


async def test_existing_object_and_zero_byte_do_not_put(httpserver, tmp_path):
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [{'oid': OID, 'size': SIZE}]}).encode(),
            content_type='application/json',
        )
    )
    async with make_uploader(httpserver) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result == UploadResult(uploaded=0, skipped=1, bytes_sent=0)

    # 零字节 LFS：pointer 即空文件，提交器负责；完全不发起任何请求。
    zero = make_artifact(tmp_path, name='empty.bin', content=b'')
    async with make_uploader(httpserver) as uploader:
        result = await uploader.upload([zero])
    assert result == UploadResult(uploaded=0, skipped=0, bytes_sent=0)


async def test_non_lfs_artifact_is_ignored(httpserver, tmp_path):
    plain = make_artifact(tmp_path, name='a.json', content=b'{}', lfs=False)
    async with make_uploader(httpserver) as uploader:
        result = await uploader.upload([plain])
    assert result == UploadResult(uploaded=0, skipped=0, bytes_sent=0)


# ---------------------------------------------------------------------------
# 超时映射：异常原文不外泄（LS 第 4 个测试）
# ---------------------------------------------------------------------------


async def test_timeout_is_redacted(httpserver, tmp_path):
    def slow_handler(request: Request) -> Response:
        time.sleep(2.0)
        return Response(status=200)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_handler(slow_handler)
    async with make_uploader(httpserver, read_timeout=0.2, max_retries=0) as uploader:
        with pytest.raises(InmindHubRetryExhausted) as error:
            await uploader.upload([make_artifact(tmp_path)])
    assert TOKEN not in str(error.value)
    assert error.value.original_code == 'INMIND_EXPORT_TIMEOUT'


# ---------------------------------------------------------------------------
# PUT / verify 成功码矩阵与禁跳
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('status', [200, 201, 202, 204])
async def test_put_success_codes(httpserver, tmp_path, object_server, status):
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    object_server.expect_oneshot_request('/obj').respond_with_response(Response(status=status))
    async with make_uploader(httpserver) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result.uploaded == 1


async def test_put_redirect_is_rejected(httpserver, tmp_path, object_server):
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    object_server.expect_oneshot_request('/obj').respond_with_response(
        Response(status=302, headers={'Location': 'https://elsewhere.example'})
    )
    async with make_uploader(httpserver) as uploader:
        with pytest.raises(GiteaLfsUploadError):
            await uploader.upload([make_artifact(tmp_path)])


async def test_verify_failure_status(httpserver, tmp_path):
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps(
                {
                    'objects': [
                        upload_row(
                            href=httpserver.url_for('/put'),
                            verify_href=httpserver.url_for(VERIFY_URI),
                        )
                    ]
                }
            ).encode(),
            content_type='application/json',
        )
    )
    # C15 起 5xx 走退避重试；用永久 handler 承接全部重试请求。
    httpserver.expect_request('/put').respond_with_response(Response(status=200))
    httpserver.expect_request(VERIFY_URI).respond_with_response(Response(status=500))
    # max_retries=2 + 近零退避：既覆盖重试后仍失败语义，又不拖慢测试。
    async with make_uploader(httpserver, max_retries=2, backoff_base=0.001, backoff_cap=0.001) as uploader:
        with pytest.raises(InmindHubRetryExhausted) as exc_info:
            await uploader.upload([make_artifact(tmp_path)])
    assert exc_info.value.original_code == 'GITEA_LFS_VERIFY_ERROR'


async def test_html_disguised_as_success_is_rejected(httpserver, tmp_path, object_server):
    """Gitea 错误页可能伪装 200：text/html 一律拒绝。"""
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    object_server.expect_oneshot_request('/obj').respond_with_response(
        Response(response=b'<html>error</html>', status=200, content_type='text/html')
    )
    async with make_uploader(httpserver) as uploader:
        with pytest.raises(GiteaLfsUploadError):
            await uploader.upload([make_artifact(tmp_path)])


# ---------------------------------------------------------------------------
# action 校验：非法地址 / 非法请求头
# ---------------------------------------------------------------------------


async def test_action_with_embedded_credentials_rejected(httpserver, tmp_path, object_server):
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps(
                {
                    'objects': [
                        {
                            'oid': OID,
                            'size': SIZE,
                            'actions': {'upload': {'href': 'https://user:pass@store.example/obj'}},
                        }
                    ]
                }
            ),
            content_type='application/json',
        )
    )
    async with make_uploader(httpserver) as uploader:
        with pytest.raises(GiteaLfsUploadError):
            await uploader.upload([make_artifact(tmp_path)])
    assert not object_server.log


async def test_forbidden_action_header_rejected(httpserver, tmp_path, object_server):
    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps(
                {'objects': [upload_row(href=object_server.url_for('/obj'), headers={'Host': 'evil.example'})]}
            ),
            content_type='application/json',
        )
    )
    async with make_uploader(httpserver) as uploader:
        with pytest.raises(GiteaLfsUploadError):
            await uploader.upload([make_artifact(tmp_path)])
    assert not object_server.log


# ---------------------------------------------------------------------------
# 进度集成：与 C08 TransferHandle 语义一致
# ---------------------------------------------------------------------------


async def test_progress_events_and_snapshot(httpserver, tmp_path, object_server):
    from inmind_hub.progress import TransferHandle

    handle = TransferHandle()
    events: list = []
    handle.on_event(events.append)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    # 分块大小 7，SIZE=11 → 两次 file_bytes。
    object_server.expect_oneshot_request('/obj').respond_with_response(Response(status=200))

    async with make_uploader(httpserver, progress=handle) as uploader:
        result = await uploader.upload([make_artifact(tmp_path)])
    assert result.bytes_sent == SIZE

    kinds = [e.kind for e in events]
    assert kinds == ['file_start', 'file_bytes', 'file_bytes', 'file_done']
    assert events[0].bytes_total == SIZE
    assert events[-1].bytes_done == SIZE
    assert events[-1].files_done == 1

    snap = handle.snapshot()
    assert snap.files_total == 1
    assert snap.bytes_done == SIZE


async def test_progress_failed_event_on_put_error(httpserver, tmp_path, object_server):
    from inmind_hub.progress import TransferHandle

    handle = TransferHandle()
    events: list = []
    handle.on_event(events.append)

    httpserver.expect_oneshot_request(re.compile(BATCH_URI)).respond_with_response(
        Response(
            response=json.dumps({'objects': [upload_row(href=object_server.url_for('/obj'))]}).encode(),
            content_type='application/json',
        )
    )
    # C15 起 5xx 走退避重试（oneshot 之后的重试命中默认 500，持续失败直至耗尽）。
    object_server.expect_oneshot_request('/obj').respond_with_response(Response(status=500))

    async with make_uploader(
        httpserver, progress=handle, max_retries=2, backoff_base=0.001, backoff_cap=0.001
    ) as uploader:
        with pytest.raises(InmindHubRetryExhausted) as exc_info:
            await uploader.upload([make_artifact(tmp_path)])
    assert exc_info.value.original_code == 'GITEA_LFS_UPLOAD_ERROR'
    assert events[-1].kind == 'file_failed'
    # 失败文件连同部分字节被剔除：done 不超过 total。
    snap = handle.snapshot()
    assert snap.bytes_done <= snap.bytes_total


# ---------------------------------------------------------------------------
# 分支名与仓库名校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'branch',
    [
        '',
        '.',
        '@',
        '-bad',
        'refs/heads/x',
        'foo.',
        '.hidden',
        'foo/.bar',
        'a..b',
        'a//b',
        '/a',
        'a@{b}',
        'a b',
        'a\nb',
        'a\x7fb',
        'a.lock',
        'a.lock/b',
        'a/',
        'a:b',
        'a*b',
        'a\b',
    ],
)
def test_invalid_branch_names(branch):
    """拒绝 Git 不允许的分支名及路径段。"""
    assert not valid_branch_name(branch)


@pytest.mark.parametrize(
    'branch',
    ['main', 'feature/foo', 'feature/x-y.z', 'release/1.0', 'v1.0', '中文分支', 'topic@123'],
)
def test_valid_branch_names(branch):
    """接受 Git 允许的常见分支名。"""
    assert valid_branch_name(branch)


def test_constructor_rejects_bad_repo_and_branch(httpserver, tmp_path):
    cfg = HubConfig(base_url=httpserver.url_for('/'), token=TOKEN).resolve(env={})
    with pytest.raises(GiteaLfsUploadError):
        LfsUploader(cfg, 'not-a-repo', 'main')
    with pytest.raises(GiteaLfsUploadError):
        LfsUploader(cfg, REPO, 'refs/heads/main')
    with pytest.raises(GiteaLfsUploadError):
        LfsUploader(cfg, REPO, '')
