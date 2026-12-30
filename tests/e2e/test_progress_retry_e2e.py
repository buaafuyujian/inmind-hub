"""真实 Gitea 上的下载进展续期：客户端注入读中断，仓库提供实际内容与 Range 响应。

只写随机临时分支并在测试结束后删除；普通仓库不落 LFS 实体，LFS 仓库保留
内容寻址测试对象（与既有上传 e2e 相同）。不输出或记录签名 URL、认证头、正文。
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import pytest

import inmind_hub
from inmind_hub.config import HubConfig
from inmind_hub.sync import upload as sync_upload
from tests.e2e.support import delete_branch

pytestmark = pytest.mark.e2e

REPO_ENV = 'INMIND_HUB_E2E_REPO'
LFS_REPO_ENV = 'INMIND_HUB_E2E_LFS_REPO'
AUTHOR = ('inmind-hub e2e', 'e2e@inmind-hub.local')
CHUNK_SIZE = 256 * 1024

pytest.skip(
    '需要真实 Gitea 环境：设置 INMIND_HUB_BASE_URL 与 INMIND_HUB_TOKEN',
    allow_module_level=True,
) if not (os.environ.get('INMIND_HUB_BASE_URL') and os.environ.get('INMIND_HUB_TOKEN')) else None


class _RedactedHubConfig(HubConfig):
    def __repr__(self) -> str:
        return 'HubConfig(base_url=<redacted>, token=<redacted>)'


@pytest.fixture(scope='module')
def config() -> HubConfig:
    return _RedactedHubConfig(
        base_url=os.environ['INMIND_HUB_BASE_URL'],
        token=os.environ['INMIND_HUB_TOKEN'],
        chunk_size=CHUNK_SIZE,
        max_retries=1,
        backoff_base=0.05,
        backoff_cap=0.1,
        max_workers=1,
    ).resolve(env={})


@pytest.fixture(scope='module')
def repo() -> str:
    return os.environ.get(REPO_ENV, 'fyjuser/fyj-test')


@pytest.fixture(scope='module')
def lfs_repo() -> str:
    return os.environ.get(LFS_REPO_ENV, 'fyjuser/fyj-test-label-lfs')


@pytest.fixture()
def temp_regular_branch(config: HubConfig, repo: str):
    branch = f'progress-retry-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, repo, branch, missing_ok=True)


@pytest.fixture()
def temp_lfs_branch(config: HubConfig, lfs_repo: str):
    branch = f'progress-retry-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, lfs_repo, branch, missing_ok=True)


@dataclass(frozen=True)
class _InterruptedAttempt:
    range_header: str | None
    status: int
    limit: int | None


class _InterruptingStream(httpx.AsyncByteStream):
    """真实响应已到达客户端后，只交付前 limit 字节再注入一次读中断。"""

    def __init__(self, inner: httpx.AsyncByteStream, limit: int):
        self._inner = inner
        self._limit = limit

    async def __aiter__(self) -> AsyncIterator[bytes]:
        delivered = 0
        async for chunk in self._inner:
            remaining = self._limit - delivered
            if remaining <= 0:
                break
            part = chunk[:remaining]
            if part:
                delivered += len(part)
                yield part
            if delivered >= self._limit:
                break
        if delivered == self._limit:
            raise httpx.ReadError('injected read interruption after confirmed progress')

    async def aclose(self) -> None:
        await self._inner.aclose()


class _ProgressFaultInjector:
    """只针对已上传测试文件的成功 GET 响应注入两次中断，不记录 URL 或正文。"""

    def __init__(self, raw_path: str, *, lfs: bool, expected_size: int, limits: tuple[int, ...]) -> None:
        self._raw_path = raw_path
        self._lfs = lfs
        self._expected_size = expected_size
        self._armed = False
        self._limits = limits
        self._granted = 0
        self.attempts: list[_InterruptedAttempt] = []

    def _is_target(self, request: httpx.Request, response: httpx.Response) -> bool:
        if request.method != 'GET' or response.status_code not in (200, 206):
            return False
        path = request.url.path
        if not self._lfs:
            return path == self._raw_path
        if path == self._raw_path:
            # LFS 文件的 raw GET 只交付短 pointer，不截断；之后的实体 GET 才注入。
            self._armed = True
            return False
        return self._armed and not path.startswith('/api/v1/')

    def _malformed_lfs_range(self, response: httpx.Response) -> bool:
        """真实存储若返回无效 206，SDK 会丢弃 Range 全量回退，不能把它算作进展。"""
        if not self._lfs or response.status_code != 206:
            return False
        value = response.headers.get('content-range', '')
        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', value)
        if match is None:
            return True
        start, end, total = (int(group) for group in match.groups())
        return start != CHUNK_SIZE or total != self._expected_size or start > end or end >= self._expected_size

    def intercept(self, request: httpx.Request, response: httpx.Response) -> int | None:
        if not self._is_target(request, response):
            return None
        limit = None
        if self._granted < len(self._limits) and not self._malformed_lfs_range(response):
            limit = self._limits[self._granted]
            self._granted += 1
        self.attempts.append(
            _InterruptedAttempt(
                range_header=request.headers.get('range'),
                status=response.status_code,
                limit=limit,
            )
        )
        return limit


def _install_faults(monkeypatch, injector: _ProgressFaultInjector) -> None:
    real_handle = httpx.AsyncHTTPTransport.handle_async_request

    async def injecting_handle(transport, request):
        response = await real_handle(transport, request)
        limit = injector.intercept(request, response)
        if limit is not None:
            response.stream = _InterruptingStream(response.stream, limit)
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', injecting_handle)


def _assert_renewed_then_completed(injector: _ProgressFaultInjector) -> None:
    attempts = injector.attempts
    interrupted = [attempt for attempt in attempts if attempt.limit is not None]
    assert len(interrupted) == 2
    assert interrupted[0].limit == CHUNK_SIZE
    assert attempts[0].range_header is None
    assert attempts[0].status == 200
    assert attempts[-1].limit is None
    return interrupted


def _assert_no_partial_files(target) -> None:
    assert not (target / '.inmind_hub' / 'sync').exists()
    assert [path.name for path in target.rglob('*.part*')] == []


def test_real_raw_download_renews_budget_after_interrupted_progress(
    config, repo, temp_regular_branch, tmp_path, monkeypatch
):
    path = 'payload/progress-regular.txt'
    content = bytes(range(256)) * (4 * 1024) + uuid.uuid4().bytes
    source = tmp_path / 'regular-source.txt'
    source.write_bytes(content)
    uploaded = sync_upload(
        config,
        repo,
        temp_regular_branch,
        {path: source},
        message='progress retry e2e: raw baseline',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    assert uploaded.uploaded == 0

    injector = _ProgressFaultInjector(
        f'/api/v1/repos/{repo}/raw/{path}', lfs=False, expected_size=len(content), limits=(CHUNK_SIZE, CHUNK_SIZE * 2)
    )
    _install_faults(monkeypatch, injector)
    target = tmp_path / 'regular-target'
    result = inmind_hub.download(config, repo, temp_regular_branch, target)

    assert path in {item.path for item in result}
    assert (target / path).read_bytes() == content
    interrupted = _assert_renewed_then_completed(injector)
    second = interrupted[1]
    assert second.status in (200, 206)
    assert second.range_header == f'bytes={CHUNK_SIZE}-'
    # 第二次若为 206 从第一检查点追加 2 块；若服务器忽略 Range 返回 200，
    # 重写仍越过旧最高位置 1 块。两种真实响应都应让最终请求从新的偏移继续。
    expected_offset = (second.limit or 0) + (CHUNK_SIZE if second.status == 206 else 0)
    assert injector.attempts[-1].range_header == f'bytes={expected_offset}-'
    _assert_no_partial_files(target)


def test_real_lfs_download_renews_budget_after_interrupted_progress(
    config, lfs_repo, temp_lfs_branch, tmp_path, monkeypatch
):
    path = 'payload/progress-image.png'
    content = bytes(range(256)) * (4 * 1024) + uuid.uuid4().bytes
    source = tmp_path / 'lfs-source.png'
    source.write_bytes(content)
    uploaded = sync_upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        {path: source},
        message='progress retry e2e: lfs baseline',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
    )
    assert uploaded.uploaded == 1
    assert uploaded.bytes_sent == len(content)

    injector = _ProgressFaultInjector(
        f'/api/v1/repos/{lfs_repo}/raw/{path}',
        lfs=True,
        expected_size=len(content),
        limits=(CHUNK_SIZE, CHUNK_SIZE * 3),
    )
    _install_faults(monkeypatch, injector)
    target = tmp_path / 'lfs-target'
    result = inmind_hub.download(config, lfs_repo, temp_lfs_branch, target)

    assert path in {item.path for item in result}
    assert (target / path).read_bytes() == content
    interrupted = _assert_renewed_then_completed(injector)
    second = interrupted[1]
    assert second.limit == CHUNK_SIZE * 3
    if second.status == 206:
        assert second.range_header == f'bytes={CHUNK_SIZE}-'
    else:
        # 服务器直接忽略 Range，或无效 206 被 SDK 丢弃后全量回退，都会是无 Range 的 200。
        assert second.range_header in (None, f'bytes={CHUNK_SIZE}-')
    _assert_no_partial_files(target)
