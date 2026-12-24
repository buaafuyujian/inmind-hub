"""下载编排：目录树落位、pointer 识别、LFS 实体替换、并发调度、结果汇总。

Downloader 不直接处理网络细节，它只做五件事：

1. 按仓库相对路径生成本地目标文件（``directory/<path>``）；
2. 先按 REST raw 地址下载（可能是普通文件，也可能只是 LFS pointer）；
3. 读到 pointer 时改用 LFS Batch 下载真实实体；同一 oid 只下载一次，
   重复出现的 pointer 从首个产物复制到各自路径（并发去重表 registry）；
4. 以 ``config.max_workers`` 个协程并发推进各文件（client 工作池限流）；
5. 汇总为 DownloadedFile 列表返回。

为什么要"先下 raw 再识别 pointer"：Gitea 的 raw 端点对 LFS 文件返回的是
pointer 文本而不是实体，pointer 只有 100+ 字节，这一跳成本很低；而是否
走 LFS 由仓库 .gitattributes 决定，SDK 无法也不应预先知道。

并发语义（C10，相对串行版的唯一行为变化是"速度"）：

- 并发度 = ``config.max_workers``（默认 4）；池化客户端互不共享
  （transfer 每跳清 cookie jar），池大小即并发上限。
- 任一文件失败即 fail-fast：取消其余在途任务、未开始的不再下载，
  向上抛"序号最小"的那个失败（带 path，与串行版先撞上的错误一致）。
- 同一 oid 的并发 pointer：owner 下载、waiter 复用（见 registry 模块）。
- download() 自身被取消时同样取消全部任务并等待收尾，不泄漏协程。

安全/可移植约定（对应 Label Studio 契约）：

- 仓库路径经 local_paths 校验后拼接，拒绝目录逃逸、Windows 非法名称和路径冲突；
- 返回值不含服务地址、Token 或 LFS 授权头；
- 既有单文件契约测试依赖 ``_client``/``_stream``/``_lfs_action`` 的委托
  形式，新增 client 参数仅服务并发路径，默认行为不变。
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from ..config import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_DOWNLOAD_LOCK_TIMEOUT,
    DEFAULT_LFS_USER_AGENT,
    DEFAULT_MAX_WORKERS,
    HubConfig,
)
from ..errors import GiteaDownloadError, GiteaLfsInvalidPointer, GiteaLfsInvalidResponse
from ..http import create_async_client
from ..lfs import LfsPointer, read_pointer_document
from ..paths import valid_commit, valid_relative_path
from ..pool import ClientPool
from ..progress import TransferHandle
from ..providers.base import FileEntry, RepoBackend, TransportProvider
from ..retry import RetryPolicy
from .batch import LfsBatchRequester
from .cache import LfsCache
from .directory_lock import directory_lock
from .local_paths import destination_for, plan_destinations
from .manifest import (
    MANIFEST_RELATIVE_PATH,
    ManifestEntry,
    file_sha256,
    load_manifest,
    manifest_entry_matches,
    write_manifest,
)
from .registry import OidRegistry
from .rules import MAX_REDIRECT_HOPS
from .transfer import stream_file_to_disk


@dataclass(frozen=True)
class DownloadedFile:
    """单个下载产物；local 为目录树中的本地路径，path 为仓库相对路径。"""

    path: str
    local: Path
    size: int


def _raise_not_file(path: str) -> int:
    """FileEntry.size 缺失（目录条目）时给出明确错误，而不是隐式写空文件。"""
    # 条目类型是确定性事实，重试无意义
    raise GiteaDownloadError('所选条目不是可下载的普通文件', path=path, retryable=False)


def _copy_file(source: Path, destination: Path) -> None:
    """把去重命中的实体复制到另一个仓库路径，保持各返回产物相互独立。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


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
            raise GiteaLfsInvalidResponse('仓库名必须是 owner/repo 形式')
        if not valid_commit(commit):
            raise GiteaLfsInvalidResponse('commit 必须是完整提交哈希')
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
        self._download_lock_timeout = (
            DEFAULT_DOWNLOAD_LOCK_TIMEOUT if config.download_lock_timeout is None else config.download_lock_timeout
        )
        # 重试策略快照（None 字段回落 retry 模块默认）；上传器 C15 复用同一策略
        self._retry = RetryPolicy.from_config(config)
        self._cache = LfsCache(Path(config.cache_dir), self._download_lock_timeout) if config.cache_dir else None
        # progress=None 时创建私有句柄（默认隔离，多下载器并发互不干扰）；
        # 显式传入同一句柄则是调用方主动要求的聚合视图。
        self.progress = progress if progress is not None else TransferHandle()
        self._skip_existing = skip_existing
        self._manifest: dict[str, ManifestEntry] = {}
        self._records: dict[str, ManifestEntry] = {}
        self._client = create_async_client(config)
        transport = provider if isinstance(provider, TransportProvider) else None
        self._batch = LfsBatchRequester(
            self._client,
            base=self._base,
            repo_quoted=self._repo_quoted,
            token=self._token,
            lfs_user_agent=self._lfs_ua,
            url=transport.lfs_batch_url(repo) if transport is not None else None,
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
        )

    async def _lfs_action(
        self,
        pointer: LfsPointer,
        path: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[str, dict[str, str]]:
        """委托 LfsBatchRequester；保留方法以兼容既有契约测试。

        client 为 None（默认）时复用构造期的 batch 请求器；并发路径为池
        客户端临时构造请求器（构造只是拼 URL，无网络副作用）。
        """
        if client is None or client is self._client:
            return await self._batch.request_download_action(pointer, path=path)
        transport = self._provider if isinstance(self._provider, TransportProvider) else None
        requester = LfsBatchRequester(
            client,
            base=self._base,
            repo_quoted=self._repo_quoted,
            token=self._token,
            lfs_user_agent=self._lfs_ua,
            url=transport.lfs_batch_url(self._repo) if transport is not None else None,
            auth_headers=transport.lfs_auth_headers() if transport is not None else None,
            retry=self._retry,
        )
        return await requester.request_download_action(pointer, path=path)

    async def _prepare_entries(self, files: Iterable[FileEntry]) -> list[FileEntry]:
        entries = list(files)
        reserved = MANIFEST_RELATIVE_PATH.parts[0]
        if any(entry.path == reserved or entry.path.startswith(f'{reserved}/') for entry in entries):
            raise ValueError(f'仓库路径使用了下载元数据保留目录: {reserved}/')
        plan_destinations(self.directory, (entry.path for entry in entries))
        self._manifest = (
            await asyncio.to_thread(load_manifest, self.directory, self._commit) if self._skip_existing else {}
        )
        self._records = {}
        return entries

    async def _save_manifest(self, results: Iterable[DownloadedFile]) -> None:
        if not self._skip_existing:
            return
        # 清单是该 commit 的累积核验记录：部分下载只更新本次成功路径，保留其他路径。
        records = dict(self._manifest)
        for result in results:
            if result.path in self._records:
                records[result.path] = self._records[result.path]
        await asyncio.to_thread(write_manifest, self.directory, self._commit, records)

    async def download(self, files: Iterable[FileEntry]) -> list[DownloadedFile]:
        """完整下载所有文件后才返回；同一目标目录的本地事务跨进程互斥。

        固定数量的 worker 并发领取文件，失败 fail-fast：抛序号最小的
        失败（带 path），未开始的文件不再下载。
        """
        async with directory_lock(self.directory, self._download_lock_timeout):
            entries = await self._prepare_entries(files)
            if not entries:
                return []
            # 池大小取 min(max_workers, 文件数)：小批次不空转客户端，池即限流器。
            # max_workers=1 时池与任务调度是纯开销，直接走已加锁的串行路径。
            if self._max_workers == 1:
                return await self._download_serial(entries)
            return await self._download_concurrent(entries)

    async def _download_concurrent(self, entries: list[FileEntry]) -> list[DownloadedFile]:
        """在目录锁内执行并发下载；调用方负责完成条目准备。"""
        worker_count = min(self._max_workers, len(entries))
        pool = ClientPool(self._config, worker_count)
        registry = OidRegistry()
        results: list[DownloadedFile | None] = [None] * len(entries)
        failures: dict[int, BaseException] = {}
        next_index = 0

        async def worker() -> None:
            """循环领取文件，避免为整个清单预建协程。"""
            nonlocal next_index
            while next_index < len(entries):
                # 单事件循环内领取与递增之间没有 await，无需额外加锁。
                index = next_index
                next_index += 1
                try:
                    await self._run_one(index, entries[index], registry, pool, results)
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    failures[index] = exc
                    raise

        try:
            tasks = [asyncio.ensure_future(worker()) for _ in range(worker_count)]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            except BaseException:
                # download() 自身被取消（或 wait 出现异常）：取消全部 worker 并
                # 等待收尾，避免泄漏在途协程，原异常继续向上传播。
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            # fail-fast：取消其余 worker，并等待所有 worker 收尾。
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # 多个文件几乎同时失败时，按文件序号取最小的真实异常抛出。
            if failures:
                raise failures[min(failures)]
            # 无失败时全部任务已完成；results 按下标落位，天然保序。
            completed = [result for result in results if result is not None]
            await self._save_manifest(completed)
            return completed
        finally:
            await pool.aclose()

    async def download_serial(self, files: Iterable[FileEntry]) -> list[DownloadedFile]:
        """串行下载；直接调用时与并发入口共用同一目录锁。"""
        async with directory_lock(self.directory, self._download_lock_timeout):
            entries = await self._prepare_entries(files)
            return await self._download_serial(entries)

    async def _download_serial(self, entries: list[FileEntry]) -> list[DownloadedFile]:
        """在目录锁内逐文件 await，输入必须由 _prepare_entries() 准备。"""
        if not entries:
            return []
        registry = OidRegistry()
        results: list[DownloadedFile] = []
        for entry in entries:
            results.append(await self._download_one(entry, registry, self._client))
        await self._save_manifest(results)
        return results

    async def _run_one(
        self,
        index: int,
        entry: FileEntry,
        registry: OidRegistry,
        pool: ClientPool,
        results: list[DownloadedFile | None],
    ) -> None:
        """从池中检出客户端、下载单个文件、结果按下标落位。"""
        async with pool.checkout() as client:
            results[index] = await self._download_one(entry, registry, client)

    async def _download_one(
        self,
        entry: FileEntry,
        registry: OidRegistry,
        client: httpx.AsyncClient,
    ) -> DownloadedFile:
        """下载单个条目：raw 落盘 → pointer 识别 → LFS 实体替换（或复用）。"""
        path = entry.path
        size = entry.size if type(entry.size) is int else _raise_not_file(path)
        destination = destination_for(self.directory, path)
        cached = self._manifest.get(path)
        if cached is not None and await asyncio.to_thread(
            manifest_entry_matches, cached, destination, expected_git_sha=entry.git_sha
        ):
            self.progress.file_start(self._repo, path, cached['size'])
            self.progress.file_skip(self._repo, path)
            self._records[path] = cached
            return DownloadedFile(path=path, local=destination, size=cached['size'])
        self.progress.file_start(self._repo, path, size)
        try:
            url, headers = self._provider.file_download_url(self._repo, self._commit, path)
            await self._stream(
                url,
                destination,
                path,
                size,
                headers={**headers, 'Accept-Encoding': 'identity'},
                git_sha=entry.git_sha,
                on_bytes=lambda count: self.progress.file_bytes(self._repo, path, count),
                client=client,
            )
            pointer, pointer_document = await read_pointer_document(destination, path=path)
            pointer_text: str | None = None
            if pointer:
                assert pointer_document is not None
                pointer_text = pointer_document.decode('ascii')
                destination = await self._materialize_lfs(pointer, destination, registry, path, client)
            local_size = destination.stat().st_size
            digest = await asyncio.to_thread(file_sha256, destination)
            self._records[path] = {
                'size': local_size,
                'sha256': digest,
                'lfs': pointer is not None,
                'pointer': pointer_text,
            }
        except Exception:
            # 观测与传输解耦：进度条坏了不该影响下载结果，反之亦然。
            self.progress.file_failed(self._repo, path)
            raise
        self.progress.file_done(self._repo, path)
        return DownloadedFile(path=path, local=destination, size=local_size)

    async def _materialize_lfs(
        self,
        pointer: LfsPointer,
        destination: Path,
        registry: OidRegistry,
        path: str,
        client: httpx.AsyncClient,
    ) -> Path:
        """把 pointer 文件替换为真实 LFS 实体；同一 oid 只下载一次。

        owner（首个登记者）唯一负责 batch + 实体下载，成功后发布产物路径；
        waiter 等待 owner 的结果：成功则把产物复制到本 entry 的目录树路径
        并上报 file_skip；失败则拿到同一异常上抛（owner 已注销
        登记，后续 entry 可重试）。大小声明不一致说明 pointer 被篡改。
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
                raise GiteaLfsInvalidPointer('同一 LFS 对象的大小声明不一致', path=path)
            # 重复对象零流量完成：注销进度条目，实体字节只由 owner 统计一次。
            self.progress.file_skip(self._repo, path)
            await asyncio.to_thread(_copy_file, real_file, destination)
            return destination
        # pointer 阶段只是探路（131 字节左右）：进度目标切换为实体大小，已收
        # 的 pointer 字节不计入（可忽略开销），让 UI 显示"实体下载进度"。
        self.progress.file_resize(self._repo, path, pointer['size'])
        try:
            # Batch 申请也属于 owner 职责：这一步失败/取消时同样必须释放登记，
            # 否则同 oid 的 waiter 会永远等不到结果。
            href, action_headers = await self._lfs_action(pointer, path, client=client)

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
