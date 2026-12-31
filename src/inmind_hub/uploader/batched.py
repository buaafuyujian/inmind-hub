"""HF 风格的分批检查点上传工作流（显式配置开启，仅内置提交器）。

每批扫描并上传 LFS 实体后，直接把该批作为真实提交推到目标分支；下一批续接新的
分支头。目标分支自身就是进度记录：重跑时远端内容已满足的路径不再上传、不再提交。
不产生独立任务标识或临时引用。中间提交可见、最终结果仍由同一 ``UploadOutcome`` 返回。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from .._composition import create_landing_resolver, create_remote_verifier
from ..committer import (
    CommitMode,
    CommitRequest,
    GitattributesPolicy,
    RemoteTreeEntry,
    RepoApi,
    TreeFile,
    require_remote_tree_api,
)
from ..config import DEFAULT_LFS_THRESHOLD, DEFAULT_MAX_WORKERS
from ..errors import BranchNotFound
from ..gitattributes import is_lfs_path
from ..lfs import build_pointer
from ..results import FileFailure
from .core import LfsUploader, UploadArtifact, UploadResult
from .orchestrate import (
    UploadOutcome,
    _build_tree_file,
    _commit_with_recovery,
    _verification_context,
)
from .scanning import normalize_files, scan_artifacts, scan_artifacts_tolerant, threshold_literal_patterns
from .workflows import UploadInvocation, UploadWorkflow

# 内置默认值不公开成配置项；按批控制内存中的扫描结果、LFS 申请和普通文件打包量。
_MAX_BATCH_FILES = 250
_MAX_REGULAR_BYTES = 100 * 1024 * 1024


@dataclass(frozen=True)
class _PreparedBatch:
    artifacts: tuple[UploadArtifact, ...]
    transfer: UploadResult


@dataclass(frozen=True)
class _PreparedTolerantBatch:
    artifacts: tuple[UploadArtifact, ...]
    files: tuple[TreeFile, ...]
    transfer: UploadResult


@dataclass
class _TransferTotals:
    uploaded: int = 0
    skipped: int = 0
    bytes_sent: int = 0

    def add(self, result: UploadResult) -> None:
        self.uploaded += result.uploaded
        self.skipped += result.skipped
        self.bytes_sent += result.bytes_sent


@dataclass
class _ScanInventory:
    """生产者已扫描的完整计划清单，供最终远端核验使用。"""

    items: list[UploadArtifact] = field(default_factory=list)


def _plan_batches(
    pairs: list[tuple[str, Path]],
    patterns: tuple[str, ...],
    threshold: int,
) -> list[list[tuple[str, Path]]]:
    """按文件数、普通文件字节预算分批；LFS 大文件不计入普通载荷预算。"""
    batches: list[list[tuple[str, Path]]] = []
    current: list[tuple[str, Path]] = []
    regular_bytes = 0
    for path, local in pairs:
        try:
            size = local.stat().st_size if local.is_file() else 0
        except OSError:
            size = 0
        lfs = size > 0 and (is_lfs_path(path, patterns) or size >= threshold)
        payload = 0 if lfs else size
        if current and (len(current) >= _MAX_BATCH_FILES or regular_bytes + payload > _MAX_REGULAR_BYTES):
            batches.append(current)
            current = []
            regular_bytes = 0
        current.append((path, local))
        regular_bytes += payload
    if current:
        batches.append(current)
    return batches


def _matches_remote(artifact: UploadArtifact, remote: RemoteTreeEntry) -> bool:
    """远端普通文件或 LFS pointer 的 Git blob 是否已与本地计划一致。"""
    if remote.mode != 0o100644:
        return False
    if len(remote.sha) == 40:
        algorithm = 'sha1'
    elif len(remote.sha) == 64:
        algorithm = 'sha256'
    else:
        return False
    digest = hashlib.new(algorithm)
    if artifact.lfs and artifact.size > 0:
        pointer = build_pointer(artifact.sha256, artifact.size)
        digest.update(f'blob {len(pointer)}\0'.encode('ascii'))
        digest.update(pointer)
    else:
        try:
            size = artifact.local_path.stat().st_size
            digest.update(f'blob {size}\0'.encode('ascii'))
            with artifact.local_path.open('rb') as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
        except OSError:
            return False
    return digest.hexdigest() == remote.sha.lower()


async def _produce(
    invocation: UploadInvocation,
    batches: Sequence[list[tuple[str, Path]]],
    queue: asyncio.Queue[_PreparedBatch | object],
    sentinel: object,
    errors: list[Exception],
    remote: dict[str, RemoteTreeEntry],
    *,
    filter_satisfied: bool,
    inventory: _ScanInventory,
) -> None:
    request = invocation
    patterns = request.config.effective_lfs_patterns
    threshold = request.config.lfs_threshold if request.config.lfs_threshold is not None else DEFAULT_LFS_THRESHOLD
    workers = max(1, request.config.max_workers or DEFAULT_MAX_WORKERS)
    try:
        async with LfsUploader(
            request.config, request.repo, request.branch, progress=request.progress, provider=request.backend
        ) as uploader:
            for group in batches:
                artifacts = await scan_artifacts(group, patterns, threshold, workers)
                inventory.items.extend(artifacts)
                selected = artifacts
                if filter_satisfied:
                    selected = [
                        item
                        for item in artifacts
                        if not (
                            item.path in remote and await asyncio.to_thread(_matches_remote, item, remote[item.path])
                        )
                    ]
                transfer = await uploader.upload(selected) if selected else UploadResult(0, 0, 0)
                if selected:
                    await queue.put(_PreparedBatch(tuple(selected), transfer))
    except Exception as exc:
        errors.append(exc)
        await queue.put(sentinel)
    else:
        await queue.put(sentinel)


class BatchedUpload(UploadWorkflow):
    """直接向目标分支逐批提交；失败后已成功批次自然保留，重跑按远端内容继续。"""

    async def run(self) -> UploadOutcome:
        request = self.invocation
        if request.continue_on_file_error:
            return await self._run_tolerant()
        config = request.config
        backend = request.backend
        tree_api = require_remote_tree_api(cast('RepoApi', backend))
        try:
            head = (await backend.get_branch(request.repo, request.branch)).commit
        except BranchNotFound:
            head = None
        initial_head = head
        remote = {entry.path: entry for entry in tree_api.remote_tree(request.repo, head)} if head else {}
        pairs = normalize_files(request.files)
        original_head = initial_head
        desired_paths = {path for path, _ in pairs}
        if request.policy is not GitattributesPolicy.NONE:
            desired_paths.add('.gitattributes')
        # commit 且目标有清单外旧条目：首批用 commit 清场，之后才能安全走增量 overlay。
        commit_cleanup = request.mode == 'commit' and any(path not in desired_paths for path in remote)
        filter_satisfied = not commit_cleanup

        patterns = config.effective_lfs_patterns
        threshold = config.lfs_threshold if config.lfs_threshold is not None else DEFAULT_LFS_THRESHOLD
        batches = await asyncio.to_thread(_plan_batches, pairs, patterns, threshold)
        queue: asyncio.Queue[_PreparedBatch | object] = asyncio.Queue(maxsize=1)
        sentinel = object()
        errors: list[Exception] = []
        inventory = _ScanInventory()
        producer = asyncio.create_task(
            _produce(
                request,
                batches,
                queue,
                sentinel,
                errors,
                remote,
                filter_satisfied=filter_satisfied,
                inventory=inventory,
            )
        )

        active_probe = request.probe if request.probe is not None else backend
        landing = create_landing_resolver(backend=backend, probe=request.probe)
        verifier = create_remote_verifier(config, backend=backend, probe=request.probe)
        totals = _TransferTotals()
        commit_count = 0
        branch_created = False
        final_outcome = None

        try:
            while True:
                prepared = await queue.get()
                if prepared is sentinel:
                    break
                assert isinstance(prepared, _PreparedBatch)
                artifacts = prepared.artifacts
                totals.add(prepared.transfer)
                tree_files = [_build_tree_file(item, defer_non_lfs=True) for item in artifacts]
                commit_mode: CommitMode = 'commit' if commit_cleanup and commit_count == 0 else 'overlay'
                suffix = '' if commit_count == 0 else f' (part {commit_count + 1})'
                commit_request = CommitRequest(
                    repo=request.repo,
                    branch=request.branch,
                    files=tuple(tree_files),
                    message=request.message + suffix,
                    author_name=request.author_name,
                    author_email=request.author_email,
                    policy=request.policy,
                    gitattributes_content=request.gitattributes_content,
                    extra_lfs_patterns=threshold_literal_patterns(list(artifacts), patterns),
                    mode=commit_mode,
                )
                outcome = await _commit_with_recovery(request.committer, commit_request, active_probe, landing)
                if commit_count == 0:
                    branch_created = outcome.created
                final_outcome = outcome
                commit_count += 1
            if errors:
                raise errors[0]
        finally:
            if not producer.done():
                producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)

        if final_outcome is None:
            if original_head is None:
                raise RuntimeError('上传没有产生提交')
            return UploadOutcome(
                original_head, original_head, False, totals.uploaded, totals.skipped, totals.bytes_sent
            )
        if config.verify_remote:
            await verifier.verify(_verification_context(request.repo, request.branch, final_outcome, inventory.items))
        return UploadOutcome(
            final_outcome.commit_sha,
            original_head,
            branch_created,
            totals.uploaded,
            totals.skipped,
            totals.bytes_sent,
        )

    async def _run_tolerant(self) -> UploadOutcome:
        request = self.invocation
        config = request.config
        backend = request.backend
        tree_api = require_remote_tree_api(cast('RepoApi', backend))
        try:
            head = (await backend.get_branch(request.repo, request.branch)).commit
        except BranchNotFound:
            head = None
        original_head = head
        remote = {entry.path: entry for entry in tree_api.remote_tree(request.repo, head)} if head else {}
        pairs = normalize_files(request.files)
        filter_satisfied = request.mode == 'overlay'
        patterns = config.effective_lfs_patterns
        threshold = config.lfs_threshold if config.lfs_threshold is not None else DEFAULT_LFS_THRESHOLD
        batches = await asyncio.to_thread(_plan_batches, pairs, patterns, threshold)
        queue: asyncio.Queue[_PreparedTolerantBatch | object] = asyncio.Queue(maxsize=1)
        sentinel = object()
        errors: list[Exception] = []
        failures: dict[str, FileFailure] = {}
        inventory = _ScanInventory()
        producer = asyncio.create_task(
            self._produce_tolerant(
                batches,
                queue,
                sentinel,
                errors,
                failures,
                remote,
                inventory,
                filter_satisfied=filter_satisfied,
                commit_mode=request.mode == 'commit',
            )
        )
        active_probe = request.probe if request.probe is not None else backend
        landing = create_landing_resolver(backend=backend, probe=request.probe)
        verifier = create_remote_verifier(config, backend=backend, probe=request.probe)
        totals = _TransferTotals()
        commit_count = 0
        branch_created = False
        final_outcome = None
        try:
            while True:
                prepared = await queue.get()
                if prepared is sentinel:
                    break
                assert isinstance(prepared, _PreparedTolerantBatch)
                totals.add(prepared.transfer)
                artifacts = prepared.artifacts
                commit_mode: CommitMode
                if request.mode == 'commit':
                    commit_mode = 'commit' if commit_count == 0 else 'overlay'
                else:
                    commit_mode = 'overlay'
                suffix = '' if commit_count == 0 else f' (part {commit_count + 1})'
                commit_request = CommitRequest(
                    repo=request.repo,
                    branch=request.branch,
                    files=prepared.files,
                    message=request.message + suffix,
                    author_name=request.author_name,
                    author_email=request.author_email,
                    policy=request.policy if artifacts else GitattributesPolicy.NONE,
                    gitattributes_content=request.gitattributes_content,
                    extra_lfs_patterns=threshold_literal_patterns(list(artifacts), patterns) if artifacts else (),
                    mode=commit_mode,
                )
                outcome = await _commit_with_recovery(request.committer, commit_request, active_probe, landing)
                if commit_count == 0:
                    branch_created = outcome.created
                final_outcome = outcome
                commit_count += 1
            if errors:
                raise errors[0]
        finally:
            if not producer.done():
                producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
        ordered_failures = tuple(failures[path] for path, _ in pairs if path in failures)
        if final_outcome is None:
            if original_head is None:
                raise RuntimeError('上传没有产生提交')
            return UploadOutcome(
                original_head,
                original_head,
                False,
                totals.uploaded,
                totals.skipped,
                totals.bytes_sent,
                failures=ordered_failures,
            )
        if config.verify_remote:
            await verifier.verify(_verification_context(request.repo, request.branch, final_outcome, inventory.items))
        return UploadOutcome(
            final_outcome.commit_sha,
            original_head,
            branch_created,
            totals.uploaded,
            totals.skipped,
            totals.bytes_sent,
            failures=ordered_failures,
        )

    async def _produce_tolerant(
        self,
        batches: Sequence[list[tuple[str, Path]]],
        queue: asyncio.Queue[_PreparedTolerantBatch | object],
        sentinel: object,
        errors: list[Exception],
        failures: dict[str, FileFailure],
        remote: dict[str, RemoteTreeEntry],
        inventory: _ScanInventory,
        *,
        filter_satisfied: bool,
        commit_mode: bool,
    ) -> None:
        request = self.invocation
        patterns = request.config.effective_lfs_patterns
        threshold = request.config.lfs_threshold if request.config.lfs_threshold is not None else DEFAULT_LFS_THRESHOLD
        workers = max(1, request.config.max_workers or DEFAULT_MAX_WORKERS)
        try:
            async with LfsUploader(
                request.config, request.repo, request.branch, progress=request.progress, provider=request.backend
            ) as uploader:
                for batch_index, group in enumerate(batches):
                    artifacts, scan_failures = await scan_artifacts_tolerant(group, patterns, threshold, workers)
                    for index, exc in scan_failures:
                        failures[group[index][0]] = FileFailure(path=group[index][0], error=exc)
                    batch_has_failure = bool(scan_failures)
                    selected = artifacts
                    kept_remote: list[UploadArtifact] = []
                    if filter_satisfied:
                        selected = []
                        for item in artifacts:
                            matched = item.path in remote and await asyncio.to_thread(
                                _matches_remote, item, remote[item.path]
                            )
                            if matched:
                                kept_remote.append(item)
                            else:
                                selected.append(item)
                    if selected:
                        upload_report = await uploader.upload_report(selected)
                        transfer = upload_report.result
                        upload_failures = upload_report.failures
                    else:
                        transfer = UploadResult(0, 0, 0)
                        upload_failures = ()
                    upload_errors = {failure.sha256: failure.error for failure in upload_failures}
                    upload_failed_any = False
                    for item in selected:
                        if item.lfs and item.size > 0 and item.sha256 in upload_errors:
                            failures[item.path] = FileFailure(path=item.path, error=upload_errors[item.sha256])
                            upload_failed_any = True
                    batch_has_failure = batch_has_failure or upload_failed_any
                    successful: list[UploadArtifact] = []
                    files: list[TreeFile] = []
                    for item in selected:
                        if item.path in failures:
                            continue
                        try:
                            tree_file = await asyncio.to_thread(_build_tree_file, item)
                        except (OSError, ValueError) as exc:
                            failures[item.path] = FileFailure(path=item.path, error=exc)
                            batch_has_failure = True
                            continue
                        successful.append(item)
                        files.append(tree_file)
                    inventory.items.extend(kept_remote)
                    inventory.items.extend(successful)
                    should_commit = bool(successful)
                    if batch_index == 0:
                        should_commit = should_commit or commit_mode or batch_has_failure or bool(selected)
                    if should_commit:
                        await queue.put(
                            _PreparedTolerantBatch(
                                artifacts=tuple(successful),
                                files=tuple(files),
                                transfer=transfer,
                            )
                        )
        except Exception as exc:
            errors.append(exc)
            await queue.put(sentinel)
        else:
            await queue.put(sentinel)
