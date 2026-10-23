"""下载器契约测试：平移 Label Studio test_inmind_import.DownloadTests，改用真实 HTTP 服务。

普通文件与 LFS 实体均经 pytest-httpserver 真实传输，逐条对应 LS 安全约束；
跨源对象存储用第二个真实 HTTP 服务（object_server）模拟。
"""

from __future__ import annotations

import hashlib
import json
import re

import pytest
from pytest_httpserver import HTTPServer
from werkzeug import Request, Response

from inmind_hub.config import DEFAULT_LFS_USER_AGENT, DEFAULT_RAW_USER_AGENT, HubConfig
from inmind_hub.downloader import DownloadedFile, Downloader
from inmind_hub.errors import (
    GiteaAuthenticationError,
    GiteaDownloadError,
    GiteaDownloadSizeMismatch,
    GiteaLfsBatchError,
    GiteaLfsDownloadError,
    GiteaLfsHashMismatch,
    GiteaLfsInvalidPointer,
    GiteaLfsInvalidResponse,
    GiteaLfsObjectError,
    GiteaPermissionDenied,
    InmindHubRetryExhausted,
)
from inmind_hub.providers import FileEntry, GiteaProvider

COMMIT = 'a' * 40
TOKEN = 'fake-gitea-secret'
DATA = b'[{"data":{"text":"first"}},{"data":{"text":"second"}}]'
BATCH_URI = '/owner/repo.git/info/lfs/objects/batch'
RAW_RE = re.compile(r'/api/v1/repos/owner/repo/raw/')


def entry(path, size):
    return FileEntry(name=path.rsplit('/', 1)[-1], path=path, is_directory=False, size=size)


def pointer_bytes(content: bytes) -> bytes:
    return (
        f'version https://git-lfs.github.com/spec/v1\n'
        f'oid sha256:{hashlib.sha256(content).hexdigest()}\nsize {len(content)}\n'
    ).encode()


def batch_dict(content, *, href, headers=None, authenticated=True):
    obj = {
        'oid': hashlib.sha256(content).hexdigest(),
        'size': len(content),
        'actions': {'download': {'href': href, 'header': headers or {}}},
    }
    if authenticated:
        obj['authenticated'] = True
    return {'objects': [obj]}


def json_response(payload, status=200, headers=None):
    return Response(
        response=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        status=status,
        content_type='application/json; charset=utf-8',
        headers=headers,
    )


def make_downloader(httpserver, tmp_path, token=TOKEN, progress=None, max_retries=None,
                    backoff_base=None, backoff_cap=None, lfs_follow_redirects=None,
                    max_redirect_hops=None, raw_user_agent=None):
    cfg = (
        HubConfig(base_url=httpserver.url_for('/'), token=token, chunk_size=7,
                  max_retries=max_retries, backoff_base=backoff_base, backoff_cap=backoff_cap,
                  lfs_follow_redirects=lfs_follow_redirects, max_redirect_hops=max_redirect_hops,
                  raw_user_agent=raw_user_agent)
        .resolve(env={})
    )
    provider = GiteaProvider(cfg)
    return Downloader(cfg, provider, 'owner/repo', COMMIT, tmp_path, progress=progress)


@pytest.fixture
def object_server():
    server = HTTPServer(host='127.0.0.1', port=0)
    server.start()
    yield server
    server.clear()
    if server.is_running():
        server.stop()


# ---------------------------------------------------------------------------
# 普通文件下载
# ---------------------------------------------------------------------------


async def test_ordinary_stream_and_fixed_commit(httpserver, tmp_path):
    seen: dict[str, object] = {}

    def handler(request: Request) -> Response:
        seen['path'] = request.path
        seen['query'] = request.query_string.decode()
        seen['auth'] = request.headers.get('Authorization')
        seen['encoding'] = request.headers.get('Accept-Encoding')
        seen['ua'] = request.headers.get('User-Agent')
        # 小 chunk 覆盖跨 chunk 的字节数累计，禁止实现回退到整读。
        return Response(response=DATA, content_type='application/octet-stream')

    httpserver.expect_oneshot_request(RAW_RE).respond_with_handler(handler)
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = await downloader.download([entry('训练 #1/a.json', len(DATA))])
    assert result == [DownloadedFile(path='训练 #1/a.json', local=tmp_path / '0', size=len(DATA))]
    assert (tmp_path / '0').read_bytes() == DATA
    assert seen['path'] == '/api/v1/repos/owner/repo/raw/训练 #1/a.json'
    assert seen['query'] == f'ref={COMMIT}'
    assert seen['auth'] == f'token {TOKEN}'
    assert seen['encoding'] == 'identity'
    # raw 下载携带 raw_user_agent（网关按 UA 分流，S3 同款约束）。
    assert seen['ua'] == DEFAULT_RAW_USER_AGENT
    # .part 已替换，目录里只剩编号产物。
    assert list(tmp_path.iterdir()) == [tmp_path / '0']


async def test_raw_request_carries_configured_user_agent(httpserver, tmp_path):
    # raw_user_agent 配置化全链路：provider 组装 → downloader 发送 → 服务端可见。
    seen: dict[str, object] = {}

    def handler(request: Request) -> Response:
        seen['ua'] = request.headers.get('User-Agent')
        return Response(response=DATA, content_type='application/octet-stream')

    httpserver.expect_oneshot_request(RAW_RE).respond_with_handler(handler)
    async with make_downloader(httpserver, tmp_path, raw_user_agent='git/9.9.9 (custom)') as d:
        await d.download([entry('a.json', len(DATA))])
    assert seen['ua'] == 'git/9.9.9 (custom)'


async def test_rest_redirect_is_not_followed(httpserver, tmp_path):
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(
        Response(status=302, headers={'Location': 'https://elsewhere.example'})
    )
    async with make_downloader(httpserver, tmp_path) as downloader:
        with pytest.raises(GiteaDownloadError):
            await downloader.download([entry('a.json', len(DATA))])


async def test_download_failures_remove_partial(httpserver, tmp_path):
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=DATA[:-1]))
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=DATA + b'x'))
    async with make_downloader(httpserver, tmp_path) as downloader:
        for _ in range(2):
            with pytest.raises(GiteaDownloadSizeMismatch) as error:
                await downloader.download([entry('a.json', len(DATA))])
            assert TOKEN not in str(error.value)
            assert list(tmp_path.iterdir()) == []


async def test_connection_error_mid_stream(httpserver, tmp_path):
    # 服务端中途断连（httpx RemoteProtocolError）：映射为可重试错误；
    # max_retries=0 时由 with_retry 立即包成 InmindHubRetryExhausted（C12），
    # C11 起保留 .part + sidecar 供断点续传；异常不含原始细节。
    class _BrokenBody(_FakeResponse):
        async def aiter_bytes(self, chunk_size: int):
            yield b'partial'
            import httpx

            raise httpx.RemoteProtocolError('connection lost mid-body')

    stub = _StubClient([_BrokenBody(200)])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted) as error:
            await downloader._stream(
                'http://objects.example/data',
                tmp_path / '0',
                'a.json',
                len(DATA),
                headers={'Authorization': f'token {TOKEN}'},
            )
        assert TOKEN not in str(error.value)
        # C11：连接类失败保留碎片与 sidecar，供下次断点续传
        assert (tmp_path / '0.part').read_bytes() == b'partial'
        assert (tmp_path / '0.part.meta').exists()
        assert not (tmp_path / '0').exists()


async def test_response_cookie_not_propagated(httpserver, tmp_path):
    seen: list[str | None] = []

    def first(request: Request) -> Response:
        return Response(response=DATA, headers={'Set-Cookie': 'session=evil'})

    def second(request: Request) -> Response:
        seen.append(request.headers.get('Cookie'))
        return Response(response=DATA)

    httpserver.expect_oneshot_request(RAW_RE).respond_with_handler(first)
    httpserver.expect_oneshot_request(RAW_RE).respond_with_handler(second)
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = await downloader.download([entry('a.json', len(DATA)), entry('b.json', len(DATA))])
    assert len(result) == 2
    # 对象存储的 Cookie 不能跨文件传播。
    assert seen == [None]


async def test_401_403_mapping(httpserver, tmp_path):
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(status=401))
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(status=403))
    async with make_downloader(httpserver, tmp_path) as downloader:
        with pytest.raises(GiteaAuthenticationError):
            await downloader.download([entry('a.json', len(DATA))])
        with pytest.raises(GiteaPermissionDenied):
            await downloader.download([entry('a.json', len(DATA))])


# ---------------------------------------------------------------------------
# LFS 下载
# ---------------------------------------------------------------------------


def register_pointer_then_object(httpserver, ptr, object_payload, *, object_headers=None):
    """raw GET 返回 pointer，随后 LFS 实体 GET 返回 object_payload。"""
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(
        Response(response=ptr, content_type='application/octet-stream')
    )
    httpserver.expect_oneshot_request(re.compile(r'/lfs-object')).respond_with_response(
        Response(response=object_payload, headers=object_headers or {})
    )


async def test_mixed_lfs_and_repeated_oid_downloaded_once(httpserver, tmp_path):
    ptr = pointer_bytes(DATA)
    href = httpserver.url_for('/lfs-object')
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=DATA))
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=ptr))
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=ptr))
    seen_batch: dict[str, object] = {}

    def batch_handler(request: Request) -> Response:
        seen_batch['auth'] = request.headers.get('Authorization')
        seen_batch['body'] = json.loads(request.data)
        return json_response(
            batch_dict(DATA, href=href, headers={'Authorization': 'Bearer object-only'})
        )

    httpserver.expect_request(BATCH_URI).respond_with_handler(batch_handler)
    httpserver.expect_request('/lfs-object').respond_with_response(Response(response=DATA))
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = await downloader.download(
            [
                entry('normal.json', len(DATA)),
                entry('one.json', len(ptr)),
                entry('two.json', len(ptr)),
            ]
        )
    assert [row.path for row in result] == ['normal.json', 'one.json', 'two.json']
    assert (tmp_path / '1').read_bytes() == DATA
    # 同 oid 只下载一次，第二个文件复用同一编号产物。
    assert result[1].local == result[2].local == tmp_path / '1'
    # Batch 也只申请一次。
    assert seen_batch['auth'] == f'token {TOKEN}'
    assert seen_batch['body']['operation'] == 'download'
    assert seen_batch['body']['transfers'] == ['basic']


async def test_signed_href_gets_no_gitea_credentials(httpserver, object_server, tmp_path):
    ptr = pointer_bytes(DATA)
    seen: dict[str, str | None] = {}
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=ptr))
    httpserver.expect_request(BATCH_URI).respond_with_response(
        json_response(batch_dict(DATA, href=object_server.url_for('/data?signature=fake-secret')))
    )

    def object_handler(request: Request) -> Response:
        seen['auth'] = request.headers.get('Authorization')
        return Response(response=DATA)

    object_server.expect_request('/data').respond_with_handler(object_handler)
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = await downloader.download([entry('a.json', len(ptr))])
    assert result[0].local.read_bytes() == DATA
    # 跨源签名 URL 绝不自动携带 Gitea Token。
    assert seen['auth'] is None


async def test_same_origin_lfs_uses_token_fallback(httpserver, tmp_path):
    ptr = pointer_bytes(DATA)
    seen: dict[str, str | None] = {}
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=ptr))
    # authenticated 缺省为 False：同源且 action 未给 Authorization 时回退到 Gitea Token。
    httpserver.expect_request(BATCH_URI).respond_with_response(
        json_response(batch_dict(DATA, href=httpserver.url_for('/lfs-object'), authenticated=False))
    )

    def object_handler(request: Request) -> Response:
        seen['auth'] = request.headers.get('Authorization')
        return Response(response=DATA)

    httpserver.expect_request('/lfs-object').respond_with_handler(object_handler)
    async with make_downloader(httpserver, tmp_path) as downloader:
        await downloader.download([entry('a.json', len(ptr))])
    assert seen['auth'] == f'token {TOKEN}'


async def test_redirect_drops_action_headers_on_host_change(httpserver, object_server, tmp_path):
    ptr = pointer_bytes(DATA)
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=ptr))
    httpserver.expect_request(BATCH_URI).respond_with_response(
        json_response(
            batch_dict(
                DATA,
                href=httpserver.url_for('/lfs-object'),
                headers={'Authorization': 'Bearer object-only', 'X-Secret': 'hidden'},
            )
        )
    )
    # 同源 302 到跨源对象存储。
    httpserver.expect_request('/lfs-object').respond_with_response(
        Response(status=302, headers={'Location': object_server.url_for('/data')})
    )
    seen: dict[str, str | None] = {}

    def object_handler(request: Request) -> Response:
        seen['auth'] = request.headers.get('Authorization')
        seen['secret'] = request.headers.get('X-Secret')
        return Response(response=DATA)

    object_server.expect_request('/data').respond_with_handler(object_handler)
    async with make_downloader(httpserver, tmp_path) as downloader:
        await downloader.download([entry('a.json', len(ptr))])
    # 跨主机时不转发 action 中的任何自定义凭证头。
    assert seen['auth'] is None
    assert seen['secret'] is None


async def test_lfs_hash_mismatch(httpserver, tmp_path):
    ptr = pointer_bytes(DATA)
    register_pointer_then_object(httpserver, ptr, b'x' * len(DATA))
    httpserver.expect_request(BATCH_URI).respond_with_response(
        json_response(batch_dict(DATA, href=httpserver.url_for('/lfs-object')))
    )
    async with make_downloader(httpserver, tmp_path) as downloader:
        with pytest.raises(GiteaLfsHashMismatch):
            await downloader.download([entry('a.json', len(ptr))])
        # 与 LS 一致：.part 必清，pointer 文件可留待调用方临时目录统一回收。
        assert not (tmp_path / '0.part').exists()


async def test_lfs_object_error_does_not_leak_message(httpserver, tmp_path):
    ptr = pointer_bytes(DATA)
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=ptr))
    payload = batch_dict(DATA, href=httpserver.url_for('/lfs-object'))
    payload['objects'][0]['error'] = {'code': 404, 'message': f'inner {TOKEN}'}
    httpserver.expect_request(BATCH_URI).respond_with_response(json_response(payload))
    async with make_downloader(httpserver, tmp_path) as downloader:
        with pytest.raises(GiteaLfsObjectError) as error:
            await downloader.download([entry('a.json', len(ptr))])
        assert TOKEN not in str(error.value)


async def test_live_style_html_response_rejected(httpserver, tmp_path):
    # 真实联调发现：错误的反向代理路由可以返回 HTTP 200 HTML，仍必须拒绝作为 LFS 实体。
    ptr = pointer_bytes(DATA)
    register_pointer_then_object(httpserver, ptr, b'<html>wrong route</html>')
    httpserver.expect_request(BATCH_URI).respond_with_response(
        json_response(batch_dict(DATA, href=httpserver.url_for('/lfs-object')))
    )
    async with make_downloader(httpserver, tmp_path) as downloader:
        with pytest.raises(GiteaDownloadSizeMismatch):
            await downloader.download([entry('a.json', len(ptr))])


async def test_git_lfs_user_agent_reaches_object_route(httpserver, tmp_path):
    # 回归真实网关行为：普通客户端标识被分流到 HTML，git-lfs 标识才返回真实对象。
    ptr = pointer_bytes(DATA)
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=ptr))
    seen_ua: list[str | None] = []

    def batch_handler(request: Request) -> Response:
        seen_ua.append(request.headers.get('User-Agent'))
        return json_response(
            batch_dict(DATA, href=httpserver.url_for('/lfs-object'), headers={'user-agent': 'unrelated-client'})
        )

    httpserver.expect_request(BATCH_URI).respond_with_handler(batch_handler)

    def object_handler(request: Request) -> Response:
        seen_ua.append(request.headers.get('User-Agent'))
        if (request.headers.get('User-Agent') or '').startswith('git-lfs/'):
            return Response(response=DATA)
        return Response(response=b'<html>frontend</html>')

    httpserver.expect_request('/lfs-object').respond_with_handler(object_handler)
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = await downloader.download([entry('a.json', len(ptr))])
    assert result[0].local.read_bytes() == DATA
    # action 中同名字段不能覆盖 LFS UA（大小写不敏感，出现且仅出现一次 git-lfs 值）。
    assert seen_ua == [DEFAULT_LFS_USER_AGENT, DEFAULT_LFS_USER_AGENT]


async def test_oid_size_conflict_rejected(httpserver, tmp_path):
    # 两个 pointer 同 oid 但 size 声明不一致，不能静默复用。
    ptr_big = pointer_bytes(DATA)
    other = DATA + b'x'
    assert hashlib.sha256(DATA).hexdigest() != hashlib.sha256(other).hexdigest()
    # 构造同 oid 不同 size：手动改写 size 字段。
    lines = ptr_big.decode().splitlines()
    lines[2] = f'size {len(other)}'
    ptr_conflicting = ('\n'.join(lines) + '\n').encode()
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=ptr_big))
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(Response(response=ptr_conflicting))
    httpserver.expect_request(BATCH_URI).respond_with_response(
        json_response(batch_dict(DATA, href=httpserver.url_for('/lfs-object')))
    )
    httpserver.expect_request('/lfs-object').respond_with_response(Response(response=DATA))
    async with make_downloader(httpserver, tmp_path) as downloader:
        with pytest.raises(GiteaLfsInvalidPointer):
            await downloader.download([entry('a.json', len(ptr_big)), entry('b.json', len(ptr_conflicting))])


# ---------------------------------------------------------------------------
# Batch 响应校验
# ---------------------------------------------------------------------------


async def _lfs_action_for_href(httpserver, tmp_path, payload):
    """直接调用 _lfs_action，仅 batch 响应相关。"""
    httpserver.expect_request(BATCH_URI).respond_with_response(json_response(payload))
    async with make_downloader(httpserver, tmp_path) as downloader:
        return await downloader._lfs_action(
            {'oid': hashlib.sha256(DATA).hexdigest(), 'size': len(DATA)}, 'a.json'
        )


@pytest.mark.parametrize(
    'href',
    [
        'file:///etc/passwd',
        'https://user:password@objects.example/x',
        'http://host:bad/x',
        'https://objects.example/x#fragment',
        'ftp://objects.example/x',
        'https://objects.example/x\\evil',
    ],
)
async def test_bad_href_rejected(httpserver, tmp_path, href):
    payload = batch_dict(DATA, href=href)
    with pytest.raises(GiteaLfsInvalidResponse):
        await _lfs_action_for_href(httpserver, tmp_path, payload)


@pytest.mark.parametrize(
    'headers',
    [
        {'Cookie': 'session=evil'},
        {'Host': 'evil.example'},
        {'Proxy-Authorization': 'Basic eHVudA=='},
        {'X-Bad\nName': 'v'},
        {'X-Ok': 'bad\rvalue'},
    ],
)
async def test_bad_action_headers_rejected(httpserver, tmp_path, headers):
    payload = batch_dict(DATA, href=httpserver.url_for('/lfs-object'), headers=headers)
    with pytest.raises(GiteaLfsInvalidResponse):
        await _lfs_action_for_href(httpserver, tmp_path, payload)


async def test_batch_response_shapes_rejected(httpserver, tmp_path):
    bad_shapes = [
        {'objects': 'not-a-list'},
        {'transfer': 'custom', 'objects': []},
        {'hash_algo': 'md5', 'objects': []},
        {'objects': []},  # 个数必须为 1
        {'objects': [{'oid': 'b' * 64, 'size': len(DATA)}]},  # oid 与指针不一致
        {'objects': [{'oid': hashlib.sha256(DATA).hexdigest(), 'size': True}]},  # bool size
    ]
    for shape in bad_shapes:
        with pytest.raises(GiteaLfsInvalidResponse):
            await _lfs_action_for_href(httpserver, tmp_path, shape)


async def test_batch_missing_action_rejected(httpserver, tmp_path):
    # 200 但缺 download action。
    payload = {'objects': [{'oid': hashlib.sha256(DATA).hexdigest(), 'size': len(DATA)}]}
    with pytest.raises(GiteaLfsInvalidResponse):
        await _lfs_action_for_href(httpserver, tmp_path, payload)


async def test_batch_error_status_rejected(httpserver, tmp_path):
    # oneshot 优先匹配：503 先于 helper 注册的永久 200 处理器。
    httpserver.expect_oneshot_request(BATCH_URI).respond_with_response(json_response({}, status=503))
    with pytest.raises(GiteaLfsBatchError):
        await _lfs_action_for_href(httpserver, tmp_path, {})


# ---------------------------------------------------------------------------
# 重定向逐跳验证（stub 客户端，精确控制响应序列）
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status: int, headers: dict[str, str] | None = None):
        self.status_code = status
        self.headers = headers or {}

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def aiter_bytes(self, chunk_size: int):
        # 默认空实体。
        if False:
            yield b''


class _CookieJar:
    def clear(self) -> None:
        pass


class _StubClient:
    """只服务重定向验证：按序返回 FakeResponse，记录每次请求的 url 与 headers。"""

    def __init__(self, responses: list[_FakeResponse]):
        self.responses = list(responses)
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.cookies = _CookieJar()

    def stream(self, method: str, url: str, headers: dict[str, str] | None = None):
        self.requests.append((url, headers or {}))
        return self.responses.pop(0)

    async def aclose(self) -> None:
        pass


async def test_redirect_https_downgrade_rejected(httpserver, tmp_path):
    stub = _StubClient([_FakeResponse(302, {'Location': 'http://insecure.example/x'})])
    async with make_downloader(httpserver, tmp_path) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaLfsDownloadError):
            await downloader._stream(
                'https://objects.example/data', tmp_path / '0', 'a.bin', 10, headers={}, lfs=True
            )
    # 降级目标绝不发起请求。
    assert len(stub.requests) == 1


async def test_redirect_relative_location_resolved(httpserver, tmp_path):
    # 相对 Location 以当前 URL 为基准解析；同源重定向保留凭证头。
    stub = _StubClient(
        [
            _FakeResponse(302, {'Location': '/next'}),
            _FakeResponse(200),
        ]
    )
    async with make_downloader(httpserver, tmp_path) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await downloader._stream(
            httpserver.url_for('/start'),
            tmp_path / '0',
            'a.bin',
            0,
            headers={'Authorization': 'token tk'},
            lfs=True,
        )
    urls = [url for url, _ in stub.requests]
    assert urls[1] == httpserver.url_for('/next')
    assert stub.requests[1][1]['Authorization'] == 'token tk'


async def test_redirect_limit_enforced(httpserver, tmp_path):
    # 5 跳后仍重定向 → 报错，不再继续。
    responses = [_FakeResponse(302, {'Location': f'/r{i}'}) for i in range(6)]
    stub = _StubClient(responses)
    async with make_downloader(httpserver, tmp_path) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaLfsDownloadError):
            await downloader._stream(
                httpserver.url_for('/start'), tmp_path / '0', 'a.bin', 0, headers={}, lfs=True
            )
    # 第 6 个响应（hop == 5）直接报错，最多发出 6 次请求。
    assert len(stub.requests) == 6


# ---------------------------------------------------------------------------
# 匿名访问（公开仓库）
# ---------------------------------------------------------------------------


async def test_anonymous_download_sends_no_credentials(httpserver, tmp_path):
    seen: dict[str, str | None] = {}

    def handler(request: Request) -> Response:
        seen['auth'] = request.headers.get('Authorization')
        return Response(response=DATA)

    httpserver.expect_oneshot_request(RAW_RE).respond_with_handler(handler)
    async with make_downloader(httpserver, tmp_path, token=None) as downloader:
        result = await downloader.download([entry('a.json', len(DATA))])
    assert result[0].local.read_bytes() == DATA
    assert seen['auth'] is None
