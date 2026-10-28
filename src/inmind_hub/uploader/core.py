"""上传编排：去重过滤、分批申请、逐对象传输（PUT/skip/verify）、进度事件。

对应下载侧 ``downloader/core.py``。LfsUploader 只负责编排与状态，不直接实现
网络细节：Batch 交互委托给 ``batch.LfsBatchRequester``，单对象传输委托给
``transfer.put_entity`` / ``transfer.verify_object``，动作决策（校验 + 凭证）
委托给 ``rules.decide_action``，并发限流委托给 ``pool.ClientPool``。

并发与重试（C15）：

- ``config.max_workers == 1`` 走串行路径（逐对象 await，确定性行为，
  调试/限速场景友好）；大于 1 时 batch 申请保持整批串行（整批校验语义
  不变），组内各对象的 PUT/verify 用 asyncio 并发推进，失败 fail-fast
  （取消未开始/在途任务，抛带 path 的最小序号失败，与下载侧一致）；
- PUT/verify 接入 ``retry.with_retry``（与下载侧 C12 同一 RetryPolicy）：
  PUT 没有 Range 续传语义，每次重试从头重发。进度上每次尝试先重新
  file_start（句柄会回滚上一轮计数，done <= total 恒成立），
  file_failed 只在最终失败时发一次。重试放在本模块而非 transfer 的
  原因：进度生命周期（start 回滚）必须与重试闭包同层。

范围说明：本模块只负责"LFS 实体就绪"；pointer 生成、本地文件扫描与
分支创建/覆盖由 ``orchestrate.upload_files`` 全链路编排（C15）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from ..config import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_LFS_BATCH_SIZE,
    DEFAULT_LFS_USER_AGENT,
    DEFAULT_MAX_WORKERS,
    HubConfig,
)
from ..errors import GiteaLfsUploadError
from ..http import create_async_client
from ..lfs import LfsActionMap
from ..paths import valid_relative_path
from ..pool import ClientPool
from ..progress import TransferHandle
from ..providers.base import TransportProvider
from ..retry import RetryPolicy, with_retry
from . import batch as _batch
from . import rules as _rules
from . import transfer as _transfer


@dataclass(frozen=True)
class UploadArtifact:
    """待上传的单个文件；lfs 标志由调用方按宿主规则判定（SDK 提供 config.is_lfs_path）。"""

    local_path: Path
    path: str  # 仓库相对路径（本模块只用于进度归属与错误信息）
    size: int
    sha256: str
    lfs: bool = False


@dataclass(frozen=True)
class UploadResult:
    """upload() 汇总：实际 PUT 的对象数、服务端已有而跳过的数、发送字节总数。"""

    uploaded: int
    skipped: int
    bytes_sent: int


class LfsUploader:
    """LFS 实体上传器；构造后须用 async with 或手动 aclose() 释放。"""

    def __init__(
        self,
        config: HubConfig,
        repo: str,
        branch: str,
        progress: TransferHandle | None = None,
        provider: TransportProvider | None = None,
    ):
        if not valid_relative_path(repo) or len(repo.split('/')) != 2:
            raise GiteaLfsUploadError('仓库名必须是 owner/repo 形式')
        if not _rules.valid_branch_name(branch):
            raise GiteaLfsUploadError('分支名不合法')
        if not config.base_url:
            raise ValueError('config.base_url 不能为空（需先 resolve()）')
        self._config = config
        self._repo = repo
        self._branch = branch
        base = config.base_url.rstrip('/')
        self._token = config.token
        # or 兜底防御未 resolve 的 config（约定先 resolve，双保险），常量与 config.py 单源
        self._lfs_ua = config.lfs_user_agent or DEFAULT_LFS_USER_AGENT
        self._chunk_size = config.chunk_size or DEFAULT_CHUNK_SIZE
        self._batch_size = config.lfs_batch_size or DEFAULT_LFS_BATCH_SIZE
        # 并发度（C15）：1 = 串行路径；大于 1 = 组内并发，池大小即上限。
        self._max_workers = max(1, config.max_workers or DEFAULT_MAX_WORKERS)
        # 重试策略快照（None 字段回落 retry 模块默认）；与下载器同一策略（C12）。
        self._retry = RetryPolicy.from_config(config)
        # 同源判断基准，构造时算一次。
        batch_url = provider.lfs_batch_url(repo) if provider is not None else None
        self._auth_headers = provider.lfs_auth_headers() if provider is not None else None
        self._base_origin = _rules.origin(batch_url or base)
        # 不传 progress 时自建私有句柄，多个上传器互不干扰（与下载器同一约定）。
        self.progress = progress if progress is not None else TransferHandle()
        self._client = create_async_client(config)
        self._batch = _batch.LfsBatchRequester(
            self._client,
            base=base,
            repo_quoted=quote(repo, safe='/'),
            token=self._token,
            lfs_user_agent=self._lfs_ua,
            branch=branch,
            url=batch_url,
            auth_headers=self._auth_headers,
        )

    # ---- 生命周期 ----

    async def __aenter__(self) -> LfsUploader:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- 编排 ----

    @staticmethod
    def _collect_items(artifacts: Iterable[UploadArtifact]) -> list[UploadArtifact]:
        """去重 + 过滤（纯函数，便于单测）。

        - 非 LFS 项：实体不走 LFS 对象存储，跳过（文本由提交器写进 git）。
        - 零字节：pointer 即空文件，没有实体可传，完全不发起请求
          （LS test_existing_object_and_zero_byte_do_not_put）。
        - sha256 去重：同一实体重复传入只申请/上传一次，batch body 只剩一份。
        """
        unique = {item.sha256: item for item in artifacts if item.lfs and item.size > 0}
        return list(unique.values())

    async def upload(self, artifacts: Iterable[UploadArtifact]) -> UploadResult:
        """上传全部 LFS 实体后才返回；同一 sha256 只传一次。

        max_workers == 1 走串行路径；大于 1 时 batch 申请整批串行、
        组内各对象并发传输（fail-fast，语义与下载侧一致）。
        """
        items = self._collect_items(artifacts)
        if not items:
            return UploadResult(uploaded=0, skipped=0, bytes_sent=0)
        if self._max_workers == 1:
            return await self.upload_serial(items)
        return await self._upload_concurrent(items)

    async def upload_serial(self, artifacts: Iterable[UploadArtifact]) -> UploadResult:
        """串行上传：逐对象 await，与并发版共用同一批申请/传输/重试逻辑。

        保留独立串行实现（而非并发池退化）的原因：
        - 调试与限速场景需要确定性的逐对象行为；
        - 失败语义天然与并发 fail-fast 一致（先撞上的错误先抛）；
        - max_workers=1 时 upload() 会自动路由到这里。
        """
        items = list(artifacts)
        if not items:
            return UploadResult(uploaded=0, skipped=0, bytes_sent=0)
        uploaded = skipped = 0
        bytes_sent = 0
        for offset in range(0, len(items), self._batch_size):
            group = items[offset : offset + self._batch_size]
            # 整批校验通过后才开始 PUT：缺失对象不能被误判为已存在。
            for item, actions in await self._request_batch(group):
                sent, was_skipped = await self._transfer_one(item, actions, self._client)
                bytes_sent += sent
                if was_skipped:
                    skipped += 1
                else:
                    uploaded += 1
        return UploadResult(uploaded=uploaded, skipped=skipped, bytes_sent=bytes_sent)

    async def _upload_concurrent(self, items: list[UploadArtifact]) -> UploadResult:
        """并发上传：分批串行申请，组内对象并发传输，失败 fail-fast。"""
        uploaded = skipped = 0
        bytes_sent = 0
        for offset in range(0, len(items), self._batch_size):
            group = items[offset : offset + self._batch_size]
            pairs = await self._request_batch(group)
            for sent, was_skipped in await self._run_group(pairs):
                bytes_sent += sent
                if was_skipped:
                    skipped += 1
                else:
                    uploaded += 1
        return UploadResult(uploaded=uploaded, skipped=skipped, bytes_sent=bytes_sent)

    async def _run_group(self, pairs: list[tuple[UploadArtifact, LfsActionMap]]) -> list[tuple[int, bool]]:
        """组内并发传输一批对象；池大小取 min(max_workers, 对象数)。

        失败 fail-fast：取消未开始/在途任务，多个任务几乎同时失败时
        抛最小序号的那个（与串行版"先撞上的错误先抛"语义一致）。
        """
        pool = ClientPool(self._config, min(self._max_workers, len(pairs)))
        results: list[tuple[int, bool] | None] = [None] * len(pairs)
        try:
            tasks = [
                asyncio.ensure_future(self._run_pair(index, pair, pool, results)) for index, pair in enumerate(pairs)
            ]
            try:
                _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            except BaseException:
                # upload() 自身被取消（或 wait 出现异常）：取消全部任务并
                # 等待收尾，避免泄漏在途协程，原异常继续向上传播。
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            # fail-fast：取消未开始/在途的任务；已完成的成功对象不受影响。
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in tasks:
                if task.cancelled():
                    continue
                failure = task.exception()
                if failure is not None:
                    raise failure
            # 无失败时全部任务已完成；results 按下标落位，天然保序。
            return [result for result in results if result is not None]
        finally:
            await pool.aclose()

    async def _run_pair(
        self,
        index: int,
        pair: tuple[UploadArtifact, LfsActionMap],
        pool: ClientPool,
        results: list[tuple[int, bool] | None],
    ) -> None:
        """从池中检出客户端、传输单个对象、结果按下标落位。"""
        item, actions = pair
        async with pool.checkout() as client:
            results[index] = await self._transfer_one(item, actions, client)

    async def _transfer_one(
        self, item: UploadArtifact, actions: LfsActionMap, client: httpx.AsyncClient
    ) -> tuple[int, bool]:
        """按 actions 组合 PUT / 跳过 / verify；返回 (发送字节数, 是否跳过)。

        PUT 成功在前、verify 在后：verify 是"实体已就位"的二次确认，
        实体都没传成功时谈 verify 没有意义。
        """
        if 'upload' in actions:
            sent = await self._put(item, actions['upload'], client)
        else:
            return 0, True  # 服务端已有该对象，零流量跳过
        if 'verify' in actions:
            await self._verify(item, actions['verify'], client)
        return sent, False

    # ---- 委托：Batch 申请与单对象传输（保留方法以与下载侧结构对齐）----

    async def _request_batch(self, group: list[UploadArtifact]) -> list[tuple[UploadArtifact, LfsActionMap]]:
        """委托 batch.LfsBatchRequester；保留方法以与下载侧结构对齐。"""
        return await self._batch.request_upload_actions(group)

    async def _put(self, item: UploadArtifact, action: object, client: httpx.AsyncClient) -> int:
        """PUT 实体（含退避重试）；进度生命周期 start→bytes→done/failed 由本方法维护。

        重试闭包内每次尝试重新 file_start：句柄会回滚上一轮计数，重发
        字节重新累计，done <= total 恒成立；file_failed 只在最终失败
        （含重试耗尽）时发一次。
        """
        plan = _rules.decide_action(
            action,
            item.path,
            verify=False,
            token=self._token,
            base_origin=self._base_origin,
            auth_headers=self._auth_headers,
            lfs_user_agent=self._lfs_ua,
        )

        async def attempt() -> int:
            self.progress.file_start(self._repo, item.path, item.size)
            return await _transfer.put_entity(
                client,
                plan.url,
                plan.headers,
                local_path=item.local_path,
                size=item.size,
                path=item.path,
                chunk_size=self._chunk_size,
                on_bytes=self._tick(item),
            )

        try:
            sent = await with_retry(
                attempt,
                max_retries=self._retry.max_retries,
                base=self._retry.base,
                cap=self._retry.cap,
            )
        except Exception:
            # 观测与传输解耦：进度条坏了不该影响上传结果，反之亦然。
            self.progress.file_failed(self._repo, item.path)
            raise
        self.progress.file_done(self._repo, item.path)
        return sent

    async def _verify(self, item: UploadArtifact, action: object, client: httpx.AsyncClient) -> None:
        """verify 二次确认（含退避重试）；无进度事件（done 已由 _put 发出）。"""
        plan = _rules.decide_action(
            action,
            item.path,
            verify=True,
            token=self._token,
            base_origin=self._base_origin,
            auth_headers=self._auth_headers,
            lfs_user_agent=self._lfs_ua,
        )
        await with_retry(
            lambda: _transfer.verify_object(
                client,
                plan.url,
                plan.headers,
                oid=item.sha256,
                size=item.size,
                path=item.path,
            ),
            max_retries=self._retry.max_retries,
            base=self._retry.base,
            cap=self._retry.cap,
        )

    # ---- 小工具 ----

    def _tick(self, item: UploadArtifact):
        """构造逐 chunk 进度回调；PUT 的上行进度与下载的下行进度共用同一套语义。"""

        def tick(count: int) -> None:
            self.progress.file_bytes(self._repo, item.path, count)

        return tick
