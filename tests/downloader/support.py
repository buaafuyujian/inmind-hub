"""downloader 测试共享设施：常量、工厂、并发计量器与脚本化 stub。

原为各测试模块内的私有定义（test_core / test_concurrent / test_resume），
跨模块 import 测试模块本身是反模式，统一收口于此。

两个下载器工厂签名不同，如实保留：

- ``make_downloader``：chunk_size=7 的契约变体（resume/retry 依赖小 chunk 构造分段）；
- ``make_concurrent_downloader``：max_workers 必传的并发变体。
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from werkzeug import Request, Response

from inmind_hub.config import HubConfig
from inmind_hub.downloader import Downloader
from inmind_hub.providers import FileEntry, GiteaProvider
from tests.concurrency import ConcurrencyMeter

COMMIT = 'a' * 40
TOKEN = 'fake-gitea-secret'
DATA = b'[{"data":{"text":"first"}},{"data":{"text":"second"}}]'
BATCH_URI = '/owner/repo.git/info/lfs/objects/batch'
RAW_RE = re.compile(r'/api/v1/repos/owner/repo/raw/')
RAW_PATH_RE = re.compile(r'^/api/v1/repos/owner/repo/raw/(?P<path>.+)$')
# 并发测试负载；test_resume 模块另有私有 PAYLOAD（断点续传分段用），语义不同，勿合并。
PAYLOAD = b'x' * 64


def entry(path, size, git_sha=None):
    return FileEntry(name=path.rsplit('/', 1)[-1], path=path, is_directory=False, size=size, git_sha=git_sha)


def git_blob_sha(content: bytes, *, use_sha256=False) -> str:
    """构造测试文件的 Git blob SHA-1 或 SHA-256。"""
    digest = hashlib.sha256() if use_sha256 else hashlib.sha1()
    digest.update(f'blob {len(content)}\0'.encode('ascii'))
    digest.update(content)
    return digest.hexdigest()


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


def make_downloader(
    httpserver,
    tmp_path,
    token=TOKEN,
    progress=None,
    max_workers=None,
    max_retries=None,
    backoff_base=None,
    backoff_cap=None,
    lfs_follow_redirects=None,
    max_redirect_hops=None,
    raw_user_agent=None,
    download_lock_timeout=None,
    download_replace_retry_timeout=None,
    cache_dir=None,
    cache_lfs_dir=None,
    cache_size_threshold=None,
    lfs_download_batch_size=None,
    single_file_download_mode=None,
):
    cfg = HubConfig(
        base_url=httpserver.url_for('/'),
        token=token,
        chunk_size=7,
        max_workers=max_workers,
        max_retries=max_retries,
        backoff_base=backoff_base,
        backoff_cap=backoff_cap,
        lfs_follow_redirects=lfs_follow_redirects,
        max_redirect_hops=max_redirect_hops,
        raw_user_agent=raw_user_agent,
        download_lock_timeout=download_lock_timeout,
        download_replace_retry_timeout=download_replace_retry_timeout,
        cache_dir=cache_dir,
        cache_lfs_dir=cache_lfs_dir,
        cache_size_threshold=cache_size_threshold,
        lfs_download_batch_size=lfs_download_batch_size,
        single_file_download_mode=single_file_download_mode,
    ).resolve(env={})
    provider = GiteaProvider(cfg)
    return Downloader(cfg, provider, 'owner/repo', COMMIT, tmp_path, progress=progress)


def make_concurrent_downloader(
    server,
    tmp_path,
    *,
    max_workers,
    token=TOKEN,
    progress=None,
    max_retries=None,
    backoff_base=None,
    backoff_cap=None,
    download_lock_timeout=None,
    cache_dir=None,
    cache_lfs_dir=None,
    cache_size_threshold=None,
    lfs_download_batch_size=None,
):
    cfg = HubConfig(
        base_url=server.url_for('/'),
        token=token,
        max_workers=max_workers,
        max_retries=max_retries,
        backoff_base=backoff_base,
        backoff_cap=backoff_cap,
        download_lock_timeout=download_lock_timeout,
        cache_dir=cache_dir,
        cache_lfs_dir=cache_lfs_dir,
        cache_size_threshold=cache_size_threshold,
        lfs_download_batch_size=lfs_download_batch_size,
    ).resolve(env={})
    provider = GiteaProvider(cfg)
    return Downloader(cfg, provider, 'owner/repo', COMMIT, tmp_path, progress=progress)


def metered_raw_handler(meter: ConcurrencyMeter, payload: bytes):
    """永久 raw 处理器：记录并发、可选延迟后返回固定内容。"""

    def handler(request: Request) -> Response:
        meter.observe()
        try:
            if meter.delay:
                time.sleep(meter.delay)
            return Response(response=payload, content_type='application/octet-stream')
        finally:
            meter.leave()

    return handler


def register_pointer_then_object(httpserver, ptr, object_payload, *, object_headers=None):
    """raw GET 返回 pointer，随后 LFS 实体 GET 返回 object_payload。"""
    httpserver.expect_oneshot_request(RAW_RE).respond_with_response(
        Response(response=ptr, content_type='application/octet-stream')
    )
    httpserver.expect_oneshot_request(re.compile(r'/lfs-object')).respond_with_response(
        Response(response=object_payload, headers=object_headers or {})
    )


class FakeResponse:
    """只有状态码与响应头的空实体响应（重定向逐跳验证用）。"""

    def __init__(self, status: int, headers: dict[str, str] | None = None):
        self.status_code = status
        self.headers = headers or {}

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def aiter_bytes(self, chunk_size: int):
        # 默认空实体。
        if False:
            yield b''


class ScriptedResponse:
    """预编排的流式响应：按序吐出字节块，可选在块间抛出连接类异常。"""

    def __init__(
        self,
        status: int,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        error: Exception | None = None,
    ):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = chunks or []
        self._error = error

    async def __aenter__(self) -> ScriptedResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def aiter_bytes(self, chunk_size: int):
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error


class _CookieJar:
    def clear(self) -> None:
        pass


class StubClient:
    """只服务重定向验证：按序返回 FakeResponse，记录每次请求的 url 与 headers。"""

    def __init__(self, responses: list[FakeResponse]):
        self.responses = list(responses)
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.cookies = _CookieJar()

    def stream(self, method: str, url: str, headers: dict[str, str] | None = None):
        self.requests.append((url, headers or {}))
        return self.responses.pop(0)

    async def aclose(self) -> None:
        pass


class ScriptedClient:
    """按序返回预编排响应；记录每次请求的 url 与 headers 供断言。"""

    def __init__(self, responses: list[ScriptedResponse]):
        self.responses = list(responses)
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.cookies = _CookieJar()

    def stream(self, method: str, url: str, headers: dict[str, str] | None = None):
        self.requests.append((url, headers or {}))
        return self.responses.pop(0)

    async def aclose(self) -> None:
        pass
