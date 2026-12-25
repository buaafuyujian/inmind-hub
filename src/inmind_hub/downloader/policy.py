"""下载落地策略：决定本地复用、目录更新和 manifest 提交，不实现网络细节。

公共入口按调用形态选择实现，目前不增加公开模式参数：
- 显式 ``paths``：增量保留策略，只写选中路径并累积清单；
- ``paths=None``：强制全量策略，经暂存、校验和可恢复事务实现精确镜像。
"""

from __future__ import annotations

import asyncio
import os
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Iterable
from typing import TYPE_CHECKING, TypeVar

from .artifacts import DownloadedFile, FetchRequest
from .directory_lock import directory_lock
from .local_paths import destination_for, plan_destinations, plan_relative_paths, relative_destination
from .manifest import (
    MANIFEST_RELATIVE_PATH,
    ManifestEntry,
    load_manifest,
    manifest_entry_matches,
    write_manifest,
)
from .publication import PublicationTransaction, regular_file

if TYPE_CHECKING:
    from ..providers.base import FileEntry
    from .core import Downloader

T = TypeVar('T')


async def _run_to_completion(awaitable: Awaitable[T]) -> T:
    """等待工作线程副作用真正结束；取消在完成或失败后继续传播。"""
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


def _validate_entries(downloader: Downloader, entries: list[FileEntry], *, allow_local_conflicts: bool) -> None:
    reserved = os.path.normcase(MANIFEST_RELATIVE_PATH.parts[0])
    if any(
        os.path.normcase(entry.path) == reserved or os.path.normcase(entry.path).startswith(reserved + os.sep)
        for entry in entries
    ):
        raise ValueError(f'仓库路径使用了下载元数据保留目录: {reserved}/')
    if allow_local_conflicts:
        plan_relative_paths(entry.path for entry in entries)
    else:
        plan_destinations(downloader.directory, (entry.path for entry in entries))


class DownloadSyncPolicy(ABC):
    """内部下载同步策略接口；扩展模式复用统一加锁和事务恢复生命周期。"""

    async def run(self, downloader: Downloader, files: Iterable[FileEntry]) -> list[DownloadedFile]:
        entries = list(files)
        async with directory_lock(downloader.directory, downloader.lock_timeout):
            await _run_to_completion(asyncio.to_thread(PublicationTransaction.recover, downloader.directory))
            return await self._run_locked(downloader, entries)

    @abstractmethod
    async def _run_locked(self, downloader: Downloader, entries: list[FileEntry]) -> list[DownloadedFile]:
        """在目录锁内执行策略；任何遗留发布事务已恢复或清理。"""


class IncrementalSyncPolicy(DownloadSyncPolicy):
    """直接更新选中路径，保留其他本地内容并累积当前 commit 的清单。"""

    def __init__(self, *, skip_existing: bool = True, serial: bool = False):
        self._skip_existing = skip_existing
        self._serial = serial

    async def _run_locked(self, downloader: Downloader, entries: list[FileEntry]) -> list[DownloadedFile]:
        _validate_entries(downloader, entries, allow_local_conflicts=False)
        if not entries:
            return []
        manifest = (
            await asyncio.to_thread(load_manifest, downloader.directory, downloader.commit)
            if self._skip_existing
            else {}
        )
        results: list[DownloadedFile | None] = [None] * len(entries)
        records: dict[str, ManifestEntry] = {}
        requests: list[FetchRequest] = []
        slots: list[int] = []
        for index, entry in enumerate(entries):
            destination = destination_for(downloader.directory, entry.path)
            cached = manifest.get(entry.path)
            if (
                self._skip_existing
                and cached is not None
                and await asyncio.to_thread(manifest_entry_matches, cached, destination, expected_git_sha=entry.git_sha)
            ):
                downloader.report_cache_hit(entry.path, cached['size'])
                records[entry.path] = cached
                results[index] = DownloadedFile(path=entry.path, local=destination, size=cached['size'])
                continue
            requests.append(FetchRequest(entry=entry, destination=destination))
            slots.append(index)
        for index, artifact in zip(slots, await downloader.fetch(requests, serial=self._serial), strict=True):
            records[artifact.path] = artifact.record
            results[index] = DownloadedFile(
                path=artifact.path,
                local=relative_destination(downloader.directory, artifact.path),
                size=artifact.size,
            )
        if self._skip_existing:
            merged = dict(manifest)
            merged.update(records)
            await _run_to_completion(asyncio.to_thread(write_manifest, downloader.directory, downloader.commit, merged))
        return [result for result in results if result is not None]


class ExactSyncPolicy(DownloadSyncPolicy):
    """强制全量：除 ``.inmind_hub`` 外，正式目录与当前远端普通文件树一致。"""

    def __init__(self, *, skip_existing: bool = True, serial: bool = False):
        self._skip_existing = skip_existing
        self._serial = serial

    async def _run_locked(self, downloader: Downloader, entries: list[FileEntry]) -> list[DownloadedFile]:
        _validate_entries(downloader, entries, allow_local_conflicts=True)
        root = downloader.directory.resolve()
        manifest = (
            await asyncio.to_thread(load_manifest, downloader.directory, downloader.commit)
            if self._skip_existing
            else {}
        )
        transaction = PublicationTransaction(root)
        commit_started = False
        try:
            staging = await _run_to_completion(asyncio.to_thread(transaction.prepare))
            results: list[DownloadedFile | None] = [None] * len(entries)
            records: dict[str, ManifestEntry] = {}
            requests: list[FetchRequest] = []
            slots: list[int] = []
            for index, entry in enumerate(entries):
                cached = manifest.get(entry.path)
                local = regular_file(root, entry.path)
                if (
                    self._skip_existing
                    and cached is not None
                    and local is not None
                    and await asyncio.to_thread(manifest_entry_matches, cached, local, expected_git_sha=entry.git_sha)
                ):
                    downloader.report_cache_hit(entry.path, cached['size'])
                    records[entry.path] = cached
                    results[index] = DownloadedFile(
                        path=entry.path,
                        local=relative_destination(downloader.directory, entry.path),
                        size=cached['size'],
                    )
                    continue
                requests.append(FetchRequest(entry=entry, destination=relative_destination(staging, entry.path)))
                slots.append(index)
            for index, artifact in zip(slots, await downloader.fetch(requests, serial=self._serial), strict=True):
                records[artifact.path] = artifact.record
                results[index] = DownloadedFile(
                    path=artifact.path,
                    local=relative_destination(downloader.directory, artifact.path),
                    size=artifact.size,
                )
            if len(records) != len(entries) or any(result is None for result in results):
                raise RuntimeError('下载结果与远端文件清单不一致')
            commit_started = True
            await _run_to_completion(asyncio.to_thread(transaction.commit, downloader.commit, records))
            return [result for result in results if result is not None]
        except BaseException:
            if not commit_started:
                try:
                    await _run_to_completion(asyncio.to_thread(transaction.abort))
                except Exception:
                    # 不覆盖原始传输或取消异常；孤立暂存会在下次下载前清理。
                    pass
            raise
