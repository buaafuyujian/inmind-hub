"""下载落地策略：决定本地复用、目录更新和 manifest 提交，不实现网络细节。

公共入口按调用形态选择实现，目前不增加公开模式参数：
- 显式 ``paths``：增量保留策略，只写选中路径并累积清单；
- ``paths=None``：强制全量策略，经暂存、校验和可恢复事务实现精确镜像。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from ..results import FileFailure
from .artifacts import DownloadedFile, DownloadResult, FetchRequest
from .cleanup import remove_local_path
from .directory_lock import directory_lock
from .local_paths import destination_for, plan_destinations, plan_relative_paths, relative_destination
from .manifest import (
    METADATA_DIRECTORY,
    ManifestEntry,
    is_reserved_path,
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
    reserved = os.path.normcase(METADATA_DIRECTORY)
    if any(is_reserved_path(entry.path) for entry in entries):
        raise ValueError(f'仓库路径使用了下载元数据保留目录: {reserved}/')
    if allow_local_conflicts:
        plan_relative_paths(entry.path for entry in entries)
    else:
        plan_destinations(downloader.directory, (entry.path for entry in entries))


class DownloadSyncPolicy(ABC):
    """内部下载同步策略接口；扩展模式复用统一加锁和事务恢复生命周期。"""

    def __init__(self, *, skip_existing: bool = True, serial: bool = False, continue_on_file_error: bool = False):
        self._skip_existing = skip_existing
        self._serial = serial
        self._continue_on_file_error = continue_on_file_error

    async def run(
        self,
        downloader: Downloader,
        files: Iterable[FileEntry],
        *,
        file_order: Sequence[int] | None = None,
        initial_failures: Sequence[tuple[int, FileFailure]] = (),
    ) -> DownloadResult:
        entries = list(files)
        orders = list(range(len(entries))) if file_order is None else list(file_order)
        if len(orders) != len(entries):
            raise ValueError('file_order 必须与文件数量一致')
        async with directory_lock(downloader.directory, downloader.lock_timeout):
            await _run_to_completion(asyncio.to_thread(PublicationTransaction.recover, downloader.directory))
            return await self._run_locked(downloader, entries, orders, initial_failures)

    @staticmethod
    def _result(
        results: Sequence[DownloadedFile | None],
        failures: Sequence[tuple[int, FileFailure]],
    ) -> DownloadResult:
        ordered = [failure for _, failure in sorted(failures, key=lambda item: item[0])]
        return DownloadResult(
            [result for result in results if result is not None],
            failures=ordered,
        )

    async def _fetch_missing(
        self,
        downloader: Downloader,
        entries: list[FileEntry],
        orders: Sequence[int],
        manifest: dict[str, ManifestEntry],
        *,
        resolve_targets: Callable[[FileEntry], tuple[Path | None, Path]],
        initial_failures: Sequence[tuple[int, FileFailure]] = (),
        backup_existing: bool = False,
    ) -> tuple[list[DownloadedFile | None], dict[str, ManifestEntry], list[tuple[int, FileFailure]]]:
        """核验可复用文件并只下载缺失项；``resolve_targets`` 返回(可复用候选, 下载目标)。"""
        results: list[DownloadedFile | None] = [None] * len(entries)
        records: dict[str, ManifestEntry] = {}
        failures: list[tuple[int, FileFailure]] = list(initial_failures)
        requests: list[FetchRequest] = []
        slots: list[int] = []
        for index, entry in enumerate(entries):
            cached = manifest.get(entry.path)
            local, destination = resolve_targets(entry)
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
            requests.append(FetchRequest(entry=entry, destination=destination))
            slots.append(index)
        if requests and self._continue_on_file_error:
            backup_dir: Path | None = None
            backups: dict[int, Path] = {}
            if backup_existing:
                metadata = downloader.directory / METADATA_DIRECTORY
                metadata.mkdir(parents=True, exist_ok=True)
                backup_dir = Path(tempfile.mkdtemp(prefix='incoming-', dir=metadata))
            try:
                for request_index, request in enumerate(requests):
                    if backup_dir is not None and os.path.lexists(request.destination):
                        backup_path = backup_dir / f'{request_index}.bak'
                        os.replace(request.destination, backup_path)
                        backups[request_index] = backup_path
                report = await downloader.fetch_report(requests, serial=self._serial)
            except BaseException:
                if backup_existing:
                    for request_index, request in enumerate(requests):
                        if os.path.lexists(request.destination):
                            remove_local_path(request.destination)
                        saved = backups.get(request_index)
                        if saved is not None:
                            os.replace(saved, request.destination)
                    if backup_dir is not None and backup_dir.exists():
                        for leftover in backup_dir.iterdir():
                            remove_local_path(leftover)
                        backup_dir.rmdir()
                raise
            if backup_existing:
                succeeded = {request_index for request_index, _ in report.artifacts}
                for request_index, request in enumerate(requests):
                    if request_index in succeeded:
                        continue
                    if os.path.lexists(request.destination):
                        remove_local_path(request.destination)
                    saved = backups.get(request_index)
                    if saved is not None:
                        os.replace(saved, request.destination)
                if backup_dir is not None and backup_dir.exists():
                    for leftover in backup_dir.iterdir():
                        remove_local_path(leftover)
                    backup_dir.rmdir()
            for request_index, artifact in report.artifacts:
                index = slots[request_index]
                records[artifact.path] = artifact.record
                results[index] = DownloadedFile(
                    path=artifact.path,
                    local=relative_destination(downloader.directory, artifact.path),
                    size=artifact.size,
                )
            for request_index, error in report.failures:
                index = slots[request_index]
                failures.append((orders[index], FileFailure(path=entries[index].path, error=error)))
        elif requests:
            for index, artifact in zip(slots, await downloader.fetch(requests, serial=self._serial), strict=True):
                records[artifact.path] = artifact.record
                results[index] = DownloadedFile(
                    path=artifact.path,
                    local=relative_destination(downloader.directory, artifact.path),
                    size=artifact.size,
                )
        return results, records, failures

    @abstractmethod
    async def _run_locked(
        self,
        downloader: Downloader,
        entries: list[FileEntry],
        orders: Sequence[int],
        initial_failures: Sequence[tuple[int, FileFailure]],
    ) -> DownloadResult:
        """在目录锁内执行策略；任何遗留发布事务已恢复或清理。"""


class IncrementalSyncPolicy(DownloadSyncPolicy):
    """直接更新选中路径，保留其他本地内容并累积当前 commit 的清单。"""

    async def _run_locked(
        self,
        downloader: Downloader,
        entries: list[FileEntry],
        orders: Sequence[int],
        initial_failures: Sequence[tuple[int, FileFailure]],
    ) -> DownloadResult:
        _validate_entries(downloader, entries, allow_local_conflicts=False)
        if not entries:
            return self._result([], initial_failures)
        manifest = (
            await asyncio.to_thread(load_manifest, downloader.directory, downloader.commit)
            if self._skip_existing
            else {}
        )

        def resolve_targets(entry: FileEntry) -> tuple[Path | None, Path]:
            destination = destination_for(downloader.directory, entry.path)
            return destination, destination

        results, records, failures = await self._fetch_missing(
            downloader,
            entries,
            orders,
            manifest,
            resolve_targets=resolve_targets,
            initial_failures=initial_failures,
            backup_existing=True,
        )
        if self._skip_existing:
            merged = dict(manifest)
            merged.update(records)
            await _run_to_completion(asyncio.to_thread(write_manifest, downloader.directory, downloader.commit, merged))
        return self._result(results, failures)


class ExactSyncPolicy(DownloadSyncPolicy):
    """强制全量：除 ``.inmind_hub`` 外，正式目录与当前远端普通文件树一致。"""

    async def _run_locked(
        self,
        downloader: Downloader,
        entries: list[FileEntry],
        orders: Sequence[int],
        initial_failures: Sequence[tuple[int, FileFailure]],
    ) -> DownloadResult:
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

            def resolve_targets(entry: FileEntry) -> tuple[Path | None, Path]:
                return regular_file(root, entry.path), relative_destination(staging, entry.path)

            results, records, failures = await self._fetch_missing(
                downloader,
                entries,
                orders,
                manifest,
                resolve_targets=resolve_targets,
                initial_failures=initial_failures,
            )
            if not self._continue_on_file_error and (
                len(records) != len(entries) or any(result is None for result in results)
            ):
                raise RuntimeError('下载结果与远端文件清单不一致')
            commit_started = True
            await _run_to_completion(asyncio.to_thread(transaction.commit, downloader.commit, records))
            return self._result(results, failures)
        except BaseException:
            if not commit_started:
                try:
                    await _run_to_completion(asyncio.to_thread(transaction.abort))
                except Exception:
                    # 不覆盖原始传输或取消异常；孤立暂存会在下次下载前清理。
                    pass
            raise
