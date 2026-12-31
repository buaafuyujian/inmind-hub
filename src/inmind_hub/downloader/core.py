"""下载传输与核验：按策略给出的明确目标下载，返回已验证产物与身份记录。

Downloader 只负责传输、校验、并发和进度，不决定哪些路径可复用、是否清理
其他文件或 manifest 如何提交；这些由 ``policy`` 与 ``publication`` 分层处理。

为什么要"先下 raw 再识别 pointer"：Gitea 的 raw 端点对 LFS 文件返回的是
pointer 文本而不是实体，pointer 只有 100+ 字节，这一跳成本很低；而是否
走 LFS 由仓库 .gitattributes 决定，SDK 无法也不应预先知道。

调度分为有界窗口内的准备、批量协商和实体物化三个阶段：普通文件与 LFS pointer
先完成校验，窗口内不同 OID 按 ``lfs_download_batch_size`` 一次申请下载 action，
再进入 owner/waiter 实体下载。串行与并发共用该流程，后者仅并行准备与物化。

并发与失败语义（C10）：

- 并发度 = ``config.max_workers``（默认 4）；池化客户端互不共享
  （transfer 每跳清 cookie jar），池大小即并发上限。
- 每个文件的实体可重试失败只在自身重试并退避，其他文件继续；共享 Batch 的
  临时失败也只重试该共享请求。失败预算耗尽或结构/对象错误才 fail-fast：
  取消其余在途任务、未开始的不再下载，向上抛"序号最小"的最终失败。
- 同一 oid 的并发 pointer：owner 下载、waiter 复用（见 registry 模块）。
- download() 自身被取消时同样取消全部任务并等待收尾，不泄漏协程。

安全约定：异常与返回值不含服务地址、Token 或 LFS 授权头；本地路径与目录
发布边界由策略和目录事务负责。低层 ``download``/``download_serial`` 保持
增量兼容语义，公共门面按调用形态选择策略。
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import quote

import httpx

from ..config import (
    DEFAULT_CACHE_SIZE_THRESHOLD,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_DOWNLOAD_LOCK_TIMEOUT,
    DEFAULT_DOWNLOAD_REPLACE_RETRY_TIMEOUT,
    DEFAULT_LFS_DOWNLOAD_BATCH_SIZE,
    DEFAULT_LFS_USER_AGENT,
    DEFAULT_MAX_WORKERS,
    HubConfig,
    SingleFileDownloadMode,
)
from ..errors import (
    DownloadError,
    DownloadHashMismatch,
    DownloadSizeMismatch,
    InmindHubRetryExhausted,
    LfsDownloadError,
    LfsHashMismatch,
    LfsInvalidPointer,
    LfsInvalidResponse,
    LfsObjectError,
)
from ..http import create_async_client
from ..lfs import LfsPointer, read_pointer_document
from ..paths import valid_commit, valid_relative_path
from ..pool import ClientPool
from ..progress import TransferHandle
from ..providers.base import FileEntry, RepoBackend, TransportProvider
from ..retry import RetryPolicy
from .artifacts import DownloadedFile, FetchReport, FetchRequest, VerifiedArtifact
from .batch import DownloadActions, LfsBatchRequester
from .cache import LfsCache, RegularFileCache
from .manifest import ManifestEntry, file_sha256
from .registry import OidRegistry
from .rules import MAX_REDIRECT_HOPS
from .transfer import stream_file_to_disk

_COLLECTIBLE_DOWNLOAD_ERRORS = (
    DownloadError,
    DownloadSizeMismatch,
    DownloadHashMismatch,
    LfsDownloadError,
    LfsHashMismatch,
    LfsInvalidPointer,
    LfsObjectError,
    InmindHubRetryExhausted,
    OSError,
)


def _is_collectible_download_error(exc: BaseException) -> bool:
    """仅可归属到具体文件的最终错误可被容错收集，其余一律保持全局抛出。"""
    return isinstance(exc, _COLLECTIBLE_DOWNLOAD_ERRORS)


def _raise_not_file(path: str) -> int:
    """FileEntry.size 缺失（目录条目）时给出明确错误，而不是隐式写空文件。"""
    # 条目类型是确定性事实，重试无意义
    raise DownloadError('所选条目不是可下载的普通文件', path=path, retryable=False)


def _copy_file(source: Path, destination: Path) -> None:
    """把去重命中的实体复制到另一个仓库路径，保持各返回产物相互独立。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


@dataclass(frozen=True)
class _PendingLfs:
    """已取得并校验 pointer、等待批量协商后物化实体的文件。"""

    request: FetchRequest
    pointer: LfsPointer
    pointer_text: str


class Downloader:
    """只读远程服务的并发下载器；构造后须用 async with 或手动 aclose() 释放。"""

    def __init__(
        self,
        config: HubConfig,
        provider: RepoBackend,
        repo: str,
        commit: str,
        directory: str | Path,
        progress: TransferHandle | None = None,
        skip_existing: bool = True,
    ):
        # 入参先于网络使用校验，错误尽早暴露且不带任何凭证。
        if not valid_relative_path(repo) or len(repo.split('/')) != 2:
            raise LfsInvalidResponse('仓库名必须是 owner/repo 形式')
        if not valid_commit(commit):
            raise LfsInvalidResponse('commit 必须是完整提交哈希')
        if not config.base_url:
            raise ValueError('config.base_url 不能为空（需先 resolve()）')
        self._config = config
        self._provider = provider
        self._repo = repo
        self._repo_quoted = quote(repo, safe='/')
        self._commit = commit
        self.directory = Path(directory)
        # 目标目录自动创建（含父级）：同步/异步、串行/并发所有入口共用这一处
        self.directory.mkdir(parents=True, exist_ok=True)
        self._base = config.base_url.rstrip('/')
        self._token = config.token
        # or 兜底防御未 resolve 的 config（约定先 resolve，双保险），常量与 config.py 单源
        self._lfs_ua = config.lfs_user_agent or DEFAULT_LFS_USER_AGENT
        self._chunk_size = config.chunk_size or DEFAULT_CHUNK_SIZE
        # C18 重定向行为配置化：显式 False 必须用 is not None 判定（or 会把 False 吞成 True）
        self._follow_lfs_redirects = True if config.lfs_follow_redirects is None else config.lfs_follow_redirects
        self._max_redirect_hops = config.max_redirect_hops or MAX_REDIRECT_HOPS
        self._max_workers = max(1, config.max_workers or DEFAULT_MAX_WORKERS)
        self._download_batch_size = max(1, config.lfs_download_batch_size or DEFAULT_LFS_DOWNLOAD_BATCH_SIZE)
        self._download_lock_timeout = (
            DEFAULT_DOWNLOAD_LOCK_TIMEOUT if config.download_lock_timeout is None else config.download_lock_timeout
        )
        self._download_replace_retry_timeout = (
            DEFAULT_DOWNLOAD_REPLACE_RETRY_TIMEOUT
            if config.download_replace_retry_timeout is None
            else config.download_replace_retry_timeout
        )
        # 重试策略快照（None 字段回落 retry 模块默认）；上传器 C15 复用同一策略
        self._retry = RetryPolicy.from_config(config)
        mode = config.single_file_download_mode
        self._single_file_download_mode = mode if mode is not None else SingleFileDownloadMode.RESUMABLE
        lfs_cache_dir = config.cache_lfs_dir or config.cache_dir
        self._cache = (
            LfsCache(
                Path(lfs_cache_dir),
                self._download_lock_timeout,
                replace_retry_timeout=self._download_replace_retry_timeout,
            )
            if lfs_cache_dir
            else None
        )
        self._regular_cache: RegularFileCache | None = None
        if config.cache_dir:
            threshold = (
                config.cache_size_threshold if config.cache_size_threshold is not None else DEFAULT_CACHE_SIZE_THRESHOLD
            )
            self._regular_cache = RegularFileCache(
                Path(config.cache_dir),
                threshold,
                self._download_lock_timeout,
                replace_retry_timeout=self._download_replace_retry_timeout,
            )
        # progress=None 时创建私有句柄（默认隔离，多下载器并发互不干扰）；
        # 显式传入同一句柄则是调用方主动要求的聚合视图。
        self.progress = progress if progress is not None else TransferHandle()
        self._skip_existing = skip_existing
        self._client = create_async_client(config)
        self._batch = self._make_batch_requester(self._client)

    def _make_batch_requester(self, client: httpx.AsyncClient) -> LfsBatchRequester:
        transport = self._provider if isinstance(self._provider, TransportProvider) else None
        return LfsBatchRequester(
            client,
            base=self._base,
            repo_quoted=self._repo_quoted,
            token=self._token,
            lfs_user_agent=self._lfs_ua,
            url=transport.lfs_batch_url(self._repo) if transport is not None else None,
            auth_headers=transport.lfs_auth_headers() if transport is not None else None,
            retry=self._retry,
        )

    async def __aenter__(self) -> Downloader:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _stream(
        self,
        url: str,
        destination: Path,
        path: str,
        size: int,
        *,
        headers: dict[str, str],
        oid: str | None = None,
        git_sha: str | None = None,
        lfs: bool = False,
        on_bytes: Callable[[int], None] | None = None,
        client: httpx.AsyncClient | None = None,
        part_suffix: str = '.part',
    ) -> None:
        """委托 transfer.stream_file_to_disk；保留方法以兼容既有契约测试。

        client 为 None（默认）时使用 self._client；并发路径传入池客户端，
        两者互不共享（transfer 每跳清 cookie jar）。part_suffix 见
        transfer 的同名参数：LFS 实体用 ``.lfs.part`` 与 pointer 阶段隔离。
        retry 策略为构造期 config 快照（self._retry），调用方不可逐次覆盖。
        """
        await stream_file_to_disk(
            client if client is not None else self._client,
            url,
            destination,
            path=path,
            size=size,
            headers=headers,
            oid=oid,
            git_sha=git_sha,
            lfs=lfs,
            lfs_user_agent=self._lfs_ua,
            chunk_size=self._chunk_size,
            on_bytes=on_bytes,
            part_suffix=part_suffix,
            retry=self._retry,
            follow_lfs_redirects=self._follow_lfs_redirects,
            max_redirect_hops=self._max_redirect_hops,
            mode=self._single_file_download_mode,
            replace_retry_timeout=self._download_replace_retry_timeout,
        )

    async def _lfs_action(
        self,
        pointer: LfsPointer,
        path: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[str, dict[str, str]]:
        """申请单个对象的下载 action；保留方法以兼容既有调用与契约测试。"""
        actions = await self._lfs_actions([pointer], paths={pointer['oid']: path}, client=client)
        return actions[pointer['oid']]

    async def _lfs_actions(
        self,
        pointers: Sequence[LfsPointer],
        *,
        paths: dict[str, str],
        client: httpx.AsyncClient | None = None,
    ) -> DownloadActions:
        """按有界对象列表申请下载 action。

        client 为 None（默认）时复用构造期的 batch 请求器；并发路径为池
        客户端临时构造请求器（构造只是拼 URL，无网络副作用）。
        """
        if client is None or client is self._client:
            return await self._batch.request_download_actions(pointers, paths=paths)
        return await self._make_batch_requester(client).request_download_actions(pointers, paths=paths)

    @property
    def lock_timeout(self) -> float:
        return self._download_lock_timeout

    @property
    def skip_existing(self) -> bool:
        return self._skip_existing

    @property
    def commit(self) -> str:
        return self._commit

    def report_cache_hit(self, path: str, size: int) -> None:
        """进度语义：已核验本地文件从实际网络流量中注销。"""
        self.progress.file_start(self._repo, path, size)
        self.progress.file_skip(self._repo, path)

    async def download(self, files: Iterable[FileEntry]) -> list[DownloadedFile]:
        """低层下载入口保持默认增量语义；公共门面会按调用形态选择策略。"""
        from .policy import IncrementalSyncPolicy

        return await IncrementalSyncPolicy(skip_existing=self._skip_existing).run(self, files)

    async def download_serial(self, files: Iterable[FileEntry]) -> list[DownloadedFile]:
        """兼容直接串行下载：保持增量语义和逐文件顺序。"""
        from .policy import IncrementalSyncPolicy

        return await IncrementalSyncPolicy(skip_existing=self._skip_existing, serial=True).run(self, files)

    async def fetch(self, requests: Sequence[FetchRequest], *, serial: bool = False) -> list[VerifiedArtifact]:
        """只负责把请求下载到指定位置并核验，不决定清单位置或目录清理。"""
        if not requests:
            return []
        if serial or self._max_workers == 1:
            return await self._fetch_serial(requests)
        return await self._fetch_concurrent(requests)

    async def fetch_report(self, requests: Sequence[FetchRequest], *, serial: bool = False) -> FetchReport:
        """容错传输：保留每个请求的输入序号，收集文件级最终失败并继续其余请求。"""
        if not requests:
            return FetchReport(artifacts=(), failures=())
        if serial or self._max_workers == 1:
            return await self._fetch_serial_tolerant(requests)
        return await self._fetch_concurrent_tolerant(requests)

    async def _fetch_serial_tolerant(self, requests: Sequence[FetchRequest]) -> FetchReport:
        registry = OidRegistry()
        artifacts: list[tuple[int, VerifiedArtifact]] = []
        failures: list[tuple[int, Exception]] = []
        window_size = max(self._download_batch_size, 1)
        for offset in range(0, len(requests), window_size):
            window = list(requests[offset : offset + window_size])
            prepared: list[VerifiedArtifact | _PendingLfs | None] = [None] * len(window)
            for position, request in enumerate(window):
                try:
                    prepared[position] = await self._prepare_one(request, self._client)
                except Exception as exc:
                    if not _is_collectible_download_error(exc):
                        self._fail_pending(prepared)
                        raise
                    failures.append((offset + position, exc))
            pending = [(position, item) for position, item in enumerate(prepared) if isinstance(item, _PendingLfs)]
            if pending:
                try:
                    actions, action_failures = await self._request_actions_tolerant(pending, self._client)
                except BaseException:
                    self._fail_pending(prepared)
                    raise
                for position, error in action_failures:
                    item = prepared[position]
                    assert isinstance(item, _PendingLfs)
                    self.progress.file_failed(self._repo, item.request.entry.path)
                    prepared[position] = None
                    failures.append((offset + position, error))
                for position, item in pending:
                    if prepared[position] is not item:
                        continue
                    try:
                        prepared[position] = await self._finish_lfs(
                            item, actions[item.pointer['oid']], registry, self._client
                        )
                    except Exception as exc:
                        if not _is_collectible_download_error(exc):
                            self._fail_pending(prepared)
                            raise
                        prepared[position] = None
                        failures.append((offset + position, exc))
            for position, item in enumerate(prepared):
                if isinstance(item, VerifiedArtifact):
                    artifacts.append((offset + position, item))
        return FetchReport(artifacts=tuple(artifacts), failures=tuple(failures))

    async def _fetch_concurrent_tolerant(self, requests: Sequence[FetchRequest]) -> FetchReport:
        worker_count = min(self._max_workers, len(requests))
        pool = ClientPool(self._config, worker_count)
        registry = OidRegistry()
        artifacts: list[tuple[int, VerifiedArtifact]] = []
        failures: list[tuple[int, Exception]] = []
        window_size = max(self._download_batch_size, worker_count)
        try:
            for offset in range(0, len(requests), window_size):
                window = list(requests[offset : offset + window_size])
                prepared: list[VerifiedArtifact | _PendingLfs | None] = [None] * len(window)
                try:
                    await self._prepare_window_tolerant(window, pool, worker_count, prepared, offset, failures)
                except BaseException:
                    self._fail_pending(prepared)
                    raise
                pending = [(position, item) for position, item in enumerate(prepared) if isinstance(item, _PendingLfs)]
                if pending:
                    try:
                        async with pool.checkout() as batch_client:
                            actions, action_failures = await self._request_actions_tolerant(pending, batch_client)
                    except BaseException:
                        self._fail_pending(prepared)
                        raise
                    for position, error in action_failures:
                        item = prepared[position]
                        assert isinstance(item, _PendingLfs)
                        self.progress.file_failed(self._repo, item.request.entry.path)
                        prepared[position] = None
                        failures.append((offset + position, error))
                    remaining = [(position, item) for position, item in pending if prepared[position] is item]
                    if remaining:
                        try:
                            await self._finish_window_tolerant(
                                prepared, remaining, actions, registry, pool, worker_count, offset, failures
                            )
                        except BaseException:
                            self._fail_pending(prepared)
                            raise
                for position, item in enumerate(prepared):
                    if isinstance(item, VerifiedArtifact):
                        artifacts.append((offset + position, item))
        finally:
            await pool.aclose()
        return FetchReport(artifacts=tuple(artifacts), failures=tuple(failures))

    async def _prepare_window_tolerant(
        self,
        window: Sequence[FetchRequest],
        pool: ClientPool,
        worker_count: int,
        prepared: list[VerifiedArtifact | _PendingLfs | None],
        offset: int,
        failures: list[tuple[int, Exception]],
    ) -> None:
        next_index = 0

        async def worker() -> None:
            nonlocal next_index
            while next_index < len(window):
                index = next_index
                next_index += 1
                try:
                    await self._run_one(index, window[index], pool, prepared)
                except Exception as exc:
                    if not _is_collectible_download_error(exc):
                        raise
                    failures.append((offset + index, exc))

        tasks = [asyncio.ensure_future(worker()) for _ in range(min(worker_count, len(window)))]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _finish_window_tolerant(
        self,
        prepared: list[VerifiedArtifact | _PendingLfs | None],
        pending: Sequence[tuple[int, _PendingLfs]],
        actions: DownloadActions,
        registry: OidRegistry,
        pool: ClientPool,
        worker_count: int,
        offset: int,
        failures: list[tuple[int, Exception]],
    ) -> None:
        next_pending = 0

        async def worker() -> None:
            nonlocal next_pending
            while next_pending < len(pending):
                position, item = pending[next_pending]
                next_pending += 1
                try:
                    async with pool.checkout() as client:
                        prepared[position] = await self._finish_lfs(
                            item, actions[item.pointer['oid']], registry, client
                        )
                except Exception as exc:
                    if not _is_collectible_download_error(exc):
                        raise
                    prepared[position] = None
                    failures.append((offset + position, exc))

        tasks = [asyncio.ensure_future(worker()) for _ in range(min(worker_count, len(pending)))]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _request_actions_tolerant(
        self,
        pending: Sequence[tuple[int, _PendingLfs]],
        client: httpx.AsyncClient,
    ) -> tuple[DownloadActions, list[tuple[int, Exception]]]:
        """按 OID 分组后容错协商：对象级错误/共享重试耗尽只归属受影响路径。"""
        grouped: dict[str, list[tuple[int, _PendingLfs]]] = {}
        failures: list[tuple[int, Exception]] = []
        for position, item in pending:
            oid = item.pointer['oid']
            group = grouped.setdefault(oid, [])
            if group and group[0][1].pointer['size'] != item.pointer['size']:
                failures.append((position, LfsInvalidPointer(path=item.request.entry.path)))
                continue
            group.append((position, item))
        actions: DownloadActions = {}
        entries = [(oid, group) for oid, group in grouped.items() if group]
        for chunk_offset in range(0, len(entries), max(self._download_batch_size, 1)):
            chunk = entries[chunk_offset : chunk_offset + max(self._download_batch_size, 1)]
            pointers = [group[0][1].pointer for _, group in chunk]
            paths = {oid: group[0][1].request.entry.path for oid, group in chunk}
            requester = self._batch if client is self._client else self._make_batch_requester(client)
            try:
                chunk_actions, failed = await requester.request_download_actions_report(pointers, paths=paths)
            except InmindHubRetryExhausted as exc:
                for _, group in chunk:
                    for position, _item in group:
                        failures.append((position, exc))
                continue
            actions.update(chunk_actions)
            for oid, error in failed.items():
                for position, _item in grouped[oid]:
                    failures.append((position, error))
        return actions, failures

    async def _fetch_serial(self, requests: Sequence[FetchRequest]) -> list[VerifiedArtifact]:
        """按有界窗口准备普通文件与 pointer，批量协商后再逐项物化。"""
        registry = OidRegistry()
        results: list[VerifiedArtifact] = []
        window_size = max(self._download_batch_size, 1)
        for offset in range(0, len(requests), window_size):
            window = list(requests[offset : offset + window_size])
            prepared: list[VerifiedArtifact | _PendingLfs] = []
            try:
                for request in window:
                    prepared.append(await self._prepare_one(request, self._client))
            except Exception:
                self._fail_pending(prepared)
                raise
            pending = [item for item in prepared if isinstance(item, _PendingLfs)]
            if pending:
                try:
                    actions = await self._request_actions(pending, self._client)
                    for position, item in enumerate(prepared):
                        if isinstance(item, _PendingLfs):
                            prepared[position] = await self._finish_lfs(
                                item, actions[item.pointer['oid']], registry, self._client
                            )
                except Exception:
                    self._fail_pending(pending)
                    raise
            results.extend(cast(list[VerifiedArtifact], prepared))
        return results

    async def _fetch_concurrent(self, requests: Sequence[FetchRequest]) -> list[VerifiedArtifact]:
        """窗口内先并发准备并批量协商，再按原客户端池并发物化实体。"""
        worker_count = min(self._max_workers, len(requests))
        pool = ClientPool(self._config, worker_count)
        registry = OidRegistry()
        results: list[VerifiedArtifact | None] = [None] * len(requests)
        window_size = max(self._download_batch_size, worker_count)
        try:
            for offset in range(0, len(requests), window_size):
                window = list(requests[offset : offset + window_size])
                prepared: list[VerifiedArtifact | _PendingLfs | None] = [None] * len(window)
                try:
                    await self._prepare_window(window, pool, worker_count, prepared)
                except Exception:
                    self._fail_pending(prepared)
                    raise
                pending = [item for item in prepared if isinstance(item, _PendingLfs)]
                if pending:
                    try:
                        async with pool.checkout() as batch_client:
                            actions = await self._request_actions(pending, batch_client)
                    except Exception:
                        self._fail_pending(pending)
                        raise
                    try:
                        window_results = await self._finish_window(prepared, actions, registry, pool, worker_count)
                    except Exception:
                        self._fail_pending(pending)
                        raise
                else:
                    window_results = cast(list[VerifiedArtifact], prepared)
                results[offset : offset + len(window)] = window_results
        finally:
            await pool.aclose()
        return [result for result in results if result is not None]

    async def _prepare_window(
        self,
        window: Sequence[FetchRequest],
        pool: ClientPool,
        worker_count: int,
        prepared: list[VerifiedArtifact | _PendingLfs | None],
    ) -> None:
        failures: dict[int, BaseException] = {}
        next_index = 0

        async def worker() -> None:
            nonlocal next_index
            while next_index < len(window):
                index = next_index
                next_index += 1
                try:
                    await self._run_one(index, window[index], pool, prepared)
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    failures[index] = exc
                    raise

        tasks = [asyncio.ensure_future(worker()) for _ in range(worker_count)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if failures:
            raise failures[min(failures)]

    async def _run_one(
        self,
        index: int,
        request: FetchRequest,
        pool: ClientPool,
        prepared: list[VerifiedArtifact | _PendingLfs | None],
    ) -> None:
        async with pool.checkout() as client:
            prepared[index] = await self._prepare_one(request, client)

    async def _prepare_one(
        self,
        request: FetchRequest,
        client: httpx.AsyncClient,
    ) -> VerifiedArtifact | _PendingLfs:
        """下载普通文件或取得 LFS pointer；LFS 实体留待批量协商后物化。"""
        entry = request.entry
        path = entry.path
        size = entry.size if type(entry.size) is int else _raise_not_file(path)
        destination = request.destination
        self.progress.file_start(self._repo, path, size)
        try:
            regular_cache = self._regular_cache
            git_sha = entry.git_sha
            cacheable = regular_cache is not None and regular_cache.cacheable(size, git_sha)
            cache_hit = False
            if cacheable:
                assert regular_cache is not None and isinstance(git_sha, str)
                async with regular_cache.lock(git_sha):
                    cached = await asyncio.to_thread(regular_cache.valid_object, git_sha, size)
                    if cached is not None:
                        await asyncio.to_thread(
                            regular_cache.copy_verified,
                            cached,
                            destination,
                            size=size,
                            git_sha=git_sha,
                            path=path,
                        )
                        cache_hit = True
                if cache_hit:
                    self.progress.file_skip(self._repo, path)
            if not cache_hit:
                url, headers = self._provider.file_download_url(self._repo, self._commit, path)
                await self._stream(
                    url,
                    destination,
                    path,
                    size,
                    headers={**headers, 'Accept-Encoding': 'identity'},
                    git_sha=git_sha,
                    on_bytes=lambda count: self.progress.file_bytes(self._repo, path, count),
                    client=client,
                )
            pointer, pointer_document = await read_pointer_document(destination, path=path)
            if pointer is not None:
                assert pointer_document is not None
                return _PendingLfs(request, pointer, pointer_document.decode('ascii'))
            if cacheable and not cache_hit:
                assert regular_cache is not None and isinstance(git_sha, str)
                async with regular_cache.lock(git_sha):
                    cached = await asyncio.to_thread(regular_cache.valid_object, git_sha, size)
                    if cached is None:
                        target = regular_cache.object_path(git_sha)
                        await asyncio.to_thread(
                            regular_cache.copy_verified,
                            destination,
                            target,
                            size=size,
                            git_sha=git_sha,
                            path=path,
                        )
            local_size = destination.stat().st_size
            digest = await asyncio.to_thread(file_sha256, destination)
            record: ManifestEntry = {
                'size': local_size,
                'sha256': digest,
                'lfs': False,
                'pointer': None,
            }
        except Exception:
            self.progress.file_failed(self._repo, path)
            raise
        self.progress.file_done(self._repo, path)
        return VerifiedArtifact(path=path, destination=destination, size=local_size, record=record)

    async def _request_actions(self, pending: Sequence[_PendingLfs], client: httpx.AsyncClient) -> DownloadActions:
        """按 OID 去重并校验大小冲突，按下载批次大小申请 action。"""
        grouped: dict[str, list[_PendingLfs]] = {}
        for item in pending:
            oid = item.pointer['oid']
            group = grouped.setdefault(oid, [])
            if group and group[0].pointer['size'] != item.pointer['size']:
                raise LfsInvalidPointer(path=item.request.entry.path)
            group.append(item)
        actions: DownloadActions = {}
        entries = list(grouped.items())
        for offset in range(0, len(entries), self._download_batch_size):
            chunk = entries[offset : offset + self._download_batch_size]
            pointers = [group[0].pointer for _, group in chunk]
            paths = {oid: group[0].request.entry.path for oid, group in chunk}
            actions.update(await self._lfs_actions(pointers, paths=paths, client=client))
        return actions

    async def _finish_lfs(
        self,
        pending: _PendingLfs,
        action: tuple[str, dict[str, str]],
        registry: OidRegistry,
        client: httpx.AsyncClient,
    ) -> VerifiedArtifact:
        """按已协商 action 物化一个 LFS 路径，保留 owner/waiter 与进度收尾。"""
        entry = pending.request.entry
        path = entry.path
        try:
            destination = await self._materialize_lfs(
                pending.pointer,
                pending.request.destination,
                registry,
                path,
                client,
                action=action,
            )
            local_size = destination.stat().st_size
            digest = await asyncio.to_thread(file_sha256, destination)
            record: ManifestEntry = {
                'size': local_size,
                'sha256': digest,
                'lfs': True,
                'pointer': pending.pointer_text,
            }
        except Exception:
            self.progress.file_failed(self._repo, path)
            raise
        self.progress.file_done(self._repo, path)
        return VerifiedArtifact(path=path, destination=destination, size=local_size, record=record)

    async def _finish_window(
        self,
        prepared: Sequence[VerifiedArtifact | _PendingLfs | None],
        actions: DownloadActions,
        registry: OidRegistry,
        pool: ClientPool,
        worker_count: int,
    ) -> list[VerifiedArtifact]:
        artifacts: list[VerifiedArtifact | None] = [
            item if isinstance(item, VerifiedArtifact) else None for item in prepared
        ]
        positions = [index for index, item in enumerate(prepared) if isinstance(item, _PendingLfs)]
        failures: dict[int, BaseException] = {}
        next_position = 0

        async def worker() -> None:
            nonlocal next_position
            while next_position < len(positions):
                position = positions[next_position]
                next_position += 1
                item = prepared[position]
                assert isinstance(item, _PendingLfs)
                try:
                    async with pool.checkout() as client:
                        artifacts[position] = await self._finish_lfs(
                            item, actions[item.pointer['oid']], registry, client
                        )
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    failures[position] = exc
                    raise

        tasks = [asyncio.ensure_future(worker()) for _ in range(min(worker_count, len(positions)))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if failures:
            raise failures[min(failures)]
        return [artifact for artifact in artifacts if artifact is not None]

    def _fail_pending(self, prepared: Iterable[VerifiedArtifact | _PendingLfs | None]) -> None:
        """登记后尚未完成物化的 LFS 进度在窗口失败时统一注销。"""
        for item in prepared:
            if isinstance(item, _PendingLfs):
                self.progress.file_failed(self._repo, item.request.entry.path)

    async def _materialize_lfs(
        self,
        pointer: LfsPointer,
        destination: Path,
        registry: OidRegistry,
        path: str,
        client: httpx.AsyncClient,
        *,
        action: tuple[str, dict[str, str]] | None = None,
    ) -> Path:
        """把 pointer 文件替换为真实 LFS 实体；同一 oid 只下载一次。

        owner（首个登记者）唯一负责实体下载，成功后发布产物路径；
        waiter 等待 owner 的结果：成功则把产物复制到本 entry 的目录树路径
        并上报 file_skip；失败则拿到同一异常上抛（owner 已注销
        登记，后续 entry 可重试）。action 由编排层批量取得；直接调用时可由
        owner 现场申请。大小声明不一致说明 pointer 被篡改。
        """
        oid = pointer['oid']
        is_owner, pending = await registry.start_or_wait(oid)
        if not is_owner:
            await pending.event.wait()
            if pending.error is not None:
                raise pending.error
            assert pending.result is not None
            real_file, real_size = pending.result
            if real_size != pointer['size']:
                raise LfsInvalidPointer('同一 LFS 对象的大小声明不一致', path=path)
            # 重复对象零流量完成：注销进度条目，实体字节只由 owner 统计一次。
            self.progress.file_skip(self._repo, path)
            await asyncio.to_thread(_copy_file, real_file, destination)
            return destination
        # pointer 阶段只是探路（131 字节左右）：进度目标切换为实体大小，已收
        # 的 pointer 字节不计入（可忽略开销），让 UI 显示"实体下载进度"。
        self.progress.file_resize(self._repo, path, pointer['size'])
        try:
            # 现场申请失败/取消时也必须释放登记，否则同 oid 的 waiter 会永远等不到结果。
            href, action_headers = (
                action if action is not None else await self._lfs_action(pointer, path, client=client)
            )

            async def download_entity(target: Path) -> None:
                await self._stream(
                    href,
                    target,
                    path,
                    pointer['size'],
                    headers=action_headers,
                    oid=oid,
                    lfs=True,
                    on_bytes=lambda count: self.progress.file_bytes(self._repo, path, count),
                    client=client,
                    # 实体碎片与 raw pointer 使用不同后缀，支持各自独立续传。
                    part_suffix='.lfs.part',
                )

            if self._cache is None:
                await download_entity(destination)
            else:
                async with self._cache.lock(oid):
                    cached = await asyncio.to_thread(self._cache.valid_object, oid, pointer['size'])
                    cache_hit = cached is not None
                    if cached is None:
                        cached = self._cache.object_path(oid)
                        await download_entity(cached)
                    # 即使缓存读取后源文件被外部修改，复制后的 OID 复核也会拒绝污染目标。
                    await asyncio.to_thread(
                        self._cache.copy_verified,
                        cached,
                        destination,
                        size=pointer['size'],
                        oid=oid,
                        path=path,
                    )
                    if cache_hit:
                        self.progress.file_skip(self._repo, path)
        except BaseException as exc:
            # 失败不缓存：注销登记让后续 entry 重试，并唤醒已在等待的 waiter。
            await registry.release(oid)
            pending.error = exc
            pending.event.set()
            raise
        pending.result = (destination, pointer['size'])
        pending.event.set()
        return destination
