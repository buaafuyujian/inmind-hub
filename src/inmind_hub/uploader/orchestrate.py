"""上传全链路编排（C15）：本地文件 → LFS 实体 → git 提交。

``upload_files()`` 把三个已就位的模块串成一次完整发布：

1. 扫描：``scanning`` 把本地文件清单 → UploadArtifact（仅 LFS 实体流式算 SHA-256；
   按内置 LFS pattern 或超过 lfs_threshold 判定）；阈值兜底命中的文件
   额外生成根锚定字面模式（``scanning.threshold_literal_patterns``），随
   CommitRequest.extra_lfs_patterns 交给提交器追加进 AUTO 渲染的根
   .gitattributes；提交器随后按最终生效属性校正已有根/目录规则，保证
   "判定为 LFS"与"声明为 LFS"始终一致；
2. 实体：``core.LfsUploader.upload()`` 去重 + 并发/重试上传全部 LFS
   实体（服务端已有对象零流量跳过）；
3. 建树：LFS 实体写 pointer 文本（``lfs.build_pointer``，零字节即空
   文件），普通文件读原始字节；根 .gitattributes 按
   ``GitattributesPolicy`` 三策略处理（AUTO/CUSTOM/NONE）；
4. 提交：``committer.Committer``（默认 DulwichCommitter，同步实现，
   以 asyncio.to_thread 包装不阻塞事件循环）发布完整新树、局部叠加或无父新根。

candidate_commit 核对与整体重试（对应计划 C15）：

- ``PublishResultUnknown`` / ``PublishTimeout``（推送结果未知）：先凭
  candidate_commit 向服务端 REST 核对分支头——已落地则按服务端事实
  直接返回，**绝不重复提交**；未落地才重试，至多 2 次。重试时 LFS
  实体已全部就绪（batch 重跑全部 skip，PUT 数为 0），重复提交幂等安全；
- ``BranchChanged``（乐观锁发现快照过期）：直接上抛，避免用完整
  文件清单覆盖其他调用方刚刚提交的修改；
- 两类错误之外的异常（分支保护拒绝、凭证失效等）是确定性失败，
  原样上抛，不烧重试预算。

progress 事件语义与下载侧一致：LFS 实体走 file_start/bytes/done，
普通文件不经网络无事件。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .._composition import (
    create_backend,
    create_committer,
    create_landing_resolver,
    create_remote_verifier,
    is_builtin_committer,
)
from ..committer.base import (
    CommitMode,
    CommitOutcome,
    CommitProbe,
    CommitRequest,
    Committer,
    GitattributesPolicy,
    TreeFile,
    require_merge_api,
    require_remote_tree_api,
)
from ..config import DEFAULT_LFS_THRESHOLD, DEFAULT_MAX_WORKERS, HubConfig, RemoteVerifyLevel
from ..errors import (
    InmindHubError,
    PublishResultUnknown,
    PublishTimeout,
    RemoteVerificationError,
)
from ..lfs import build_pointer
from ..progress import TransferHandle
from ..providers.base import HubBackend
from ..results import FileFailure
from .core import LfsUploader, UploadArtifact
from .scanning import normalize_files, scan_artifacts, scan_artifacts_tolerant, threshold_literal_patterns
from .verification import (
    CandidateState,
    ExpectedFile,
    ExpectedLfsObject,
    RemoteVerifier,
    VerificationContext,
)
from .verification.landing import LandingResolver

if TYPE_CHECKING:
    from ..providers.gitea.backend import GiteaBackend


@dataclass(frozen=True)
class UploadOutcome:
    """upload_files() 汇总：提交结果 + LFS 实体传输统计。

    branch_created 经 candidate_commit 核对恢复的路径恒为 False——
    推送前分支是否存在已不可回溯；直接成功返回时该字段准确。
    开启 reuse_identical_commit 且命中时 commit_sha == base_commit（二者非空），
    表示复用了已有提交且未执行本次核验。
    """

    commit_sha: str
    base_commit: str | None
    branch_created: bool
    uploaded: int  # 实际 PUT 的 LFS 实体数
    skipped: int  # 服务端已有而零流量跳过的实体数
    bytes_sent: int  # PUT 发送字节总数
    failures: tuple[FileFailure, ...] = ()  # 文件级最终失败，按输入清单顺序


# 提交初始 1 次 + 确定未落地时重试 2 次；分支冲突不重试。
_COMMIT_ATTEMPTS = 3


def _require_committer_mode(committer: Committer, mode: CommitMode) -> None:
    """overlay、orphan 必须由提交器明确声明支持，避免旧实现静默按普通提交处理。"""
    if mode == 'commit':
        return
    supports_mode = getattr(committer, 'supports_mode', None)
    if not callable(supports_mode) or supports_mode(mode) is not True:
        raise ValueError(f'当前 Committer 未声明支持 {mode}，已停止上传')


async def _upload_files_impl(
    config: HubConfig,
    repo: str,
    branch: str,
    message: str,
    author_name: str,
    author_email: str,
    files: Mapping[str, Path] | Iterable[tuple[str, Path]],
    *,
    policy: GitattributesPolicy = GitattributesPolicy.AUTO,
    gitattributes_content: bytes | None = None,
    committer: Committer | None = None,
    probe: CommitProbe | None = None,
    progress: TransferHandle | None = None,
    backend: HubBackend,
    mode: CommitMode = 'commit',
    continue_on_file_error: bool = False,
) -> UploadOutcome:
    """上传本地文件；commit 完整新树、overlay 保留旧条目、orphan 无父新根。失败时已上传实体不回滚。

    files 为 {仓库相对路径: 本地路径} 映射或 (路径, 本地路径) 对清单。
    committer / probe 是可注入的测试缝；默认 DulwichCommitter + Gitea REST。
    """
    config = config.resolve()
    if mode not in ('commit', 'overlay', 'orphan'):
        raise ValueError(f'不支持的上传模式: {mode!r}')
    active_committer = committer if committer is not None else create_committer(config, backend=backend)
    builtin_committer = is_builtin_committer(active_committer)
    _require_committer_mode(active_committer, mode)
    if config.reuse_identical_commit:
        if not builtin_committer:
            raise ValueError('当前 Committer 不支持 reuse_identical_commit 提交复用')
        require_remote_tree_api(backend)
    active_probe = probe if probe is not None else backend
    landing = create_landing_resolver(backend=backend, probe=probe)
    verifier: RemoteVerifier = create_remote_verifier(config, backend=backend, probe=probe)
    level = config.verify_remote
    if not isinstance(level, RemoteVerifyLevel):
        raise ValueError('配置必须先 resolve 为 RemoteVerifyLevel')
    if mode == 'overlay' and builtin_committer:
        # 只有内置 overlay 需要 Gitea 风格只读接口；自定义提交器自行声明其能力。
        require_merge_api(backend)
    pairs = normalize_files(files)
    patterns = config.effective_lfs_patterns
    threshold = config.lfs_threshold if config.lfs_threshold is not None else DEFAULT_LFS_THRESHOLD
    workers = max(1, config.max_workers or DEFAULT_MAX_WORKERS)
    if continue_on_file_error:
        return await _upload_files_tolerant(
            config=config,
            repo=repo,
            branch=branch,
            message=message,
            author_name=author_name,
            author_email=author_email,
            pairs=pairs,
            patterns=patterns,
            threshold=threshold,
            workers=workers,
            policy=policy,
            gitattributes_content=gitattributes_content,
            committer=active_committer,
            active_probe=active_probe,
            landing=landing,
            verifier=verifier,
            level=level,
            progress=progress,
            backend=backend,
            mode=mode,
        )
    # 扫描在事件循环外执行（本地磁盘 IO），worker 数与传输并发共享同一上限。
    artifacts = await scan_artifacts(pairs, patterns, threshold, workers)
    # 阈值兜底：未命中任何 pattern 却因大小被判 LFS 的文件，必须有对应的
    # .gitattributes 声明行，否则 pointer 进树而声明缺失，git clone 会拉到
    # pointer 文本本身（AUTO 策略下由提交器追加渲染这些字面模式）。
    extra_patterns = threshold_literal_patterns(artifacts, patterns)

    async with LfsUploader(config, repo, branch, progress=progress, provider=backend) as uploader:
        transfer = await uploader.upload(artifacts)

    # 仅默认实现及其子类支持路径延迟读取；自定义提交器继续接收完整 bytes。
    defer_non_lfs = builtin_committer
    if defer_non_lfs:
        tree_files = [_build_tree_file(item, defer_non_lfs=True) for item in artifacts]
    else:
        tree_files = [await asyncio.to_thread(_build_tree_file, item) for item in artifacts]
    request = CommitRequest(
        repo=repo,
        branch=branch,
        files=tuple(tree_files),
        message=message,
        author_name=author_name,
        author_email=author_email,
        policy=policy,
        gitattributes_content=gitattributes_content,
        extra_lfs_patterns=extra_patterns,
        mode=mode,
    )
    outcome = await _commit_with_recovery(active_committer, request, active_probe, landing)
    reused_existing = (
        config.reuse_identical_commit is True
        and outcome.base_commit is not None
        and outcome.commit_sha == outcome.base_commit
    )
    if level is not RemoteVerifyLevel.OFF and not reused_existing:
        await verifier.verify(_verification_context(repo, branch, outcome, artifacts))
    return UploadOutcome(
        commit_sha=outcome.commit_sha,
        base_commit=outcome.base_commit,
        branch_created=outcome.created,
        uploaded=transfer.uploaded,
        skipped=transfer.skipped,
        bytes_sent=transfer.bytes_sent,
    )


async def _upload_files_tolerant(
    *,
    config: HubConfig,
    repo: str,
    branch: str,
    message: str,
    author_name: str,
    author_email: str,
    pairs: list[tuple[str, Path]],
    patterns: tuple[str, ...],
    threshold: int,
    workers: int,
    policy: GitattributesPolicy,
    gitattributes_content: bytes | None,
    committer: Committer,
    active_probe: CommitProbe,
    landing: LandingResolver,
    verifier: RemoteVerifier,
    level: RemoteVerifyLevel,
    progress: TransferHandle | None,
    backend: HubBackend,
    mode: CommitMode,
) -> UploadOutcome:
    """单提交容错：文件级最终失败跳过，成功子集按原模式正常提交。"""
    artifacts, scan_failures = await scan_artifacts_tolerant(pairs, patterns, threshold, workers)
    failures: dict[str, FileFailure] = {
        pairs[index][0]: FileFailure(path=pairs[index][0], error=exc) for index, exc in scan_failures
    }
    async with LfsUploader(config, repo, branch, progress=progress, provider=backend) as uploader:
        report = await uploader.upload_report(artifacts)
    upload_errors = {failure.sha256: failure.error for failure in report.failures}
    for item in artifacts:
        if item.lfs and item.size > 0 and item.sha256 in upload_errors:
            failures[item.path] = FileFailure(path=item.path, error=upload_errors[item.sha256])
    tree_files: list[TreeFile] = []
    successful: list[UploadArtifact] = []
    for item in artifacts:
        if item.path in failures:
            continue
        try:
            tree_file = await asyncio.to_thread(_build_tree_file, item)
        except (OSError, ValueError) as exc:
            failures[item.path] = FileFailure(path=item.path, error=exc)
            continue
        successful.append(item)
        tree_files.append(tree_file)
    if successful:
        request = CommitRequest(
            repo=repo,
            branch=branch,
            files=tuple(tree_files),
            message=message,
            author_name=author_name,
            author_email=author_email,
            policy=policy,
            gitattributes_content=gitattributes_content,
            extra_lfs_patterns=threshold_literal_patterns(successful, patterns),
            mode=mode,
        )
    else:
        request = CommitRequest(
            repo=repo,
            branch=branch,
            files=(),
            message=message,
            author_name=author_name,
            author_email=author_email,
            policy=GitattributesPolicy.NONE,
            mode=mode,
        )
    outcome = await _commit_with_recovery(committer, request, active_probe, landing)
    reused_existing = (
        config.reuse_identical_commit is True
        and outcome.base_commit is not None
        and outcome.commit_sha == outcome.base_commit
    )
    if level is not RemoteVerifyLevel.OFF and not reused_existing:
        await verifier.verify(_verification_context(repo, branch, outcome, successful))
    ordered_failures = tuple(failures[path] for path, _ in pairs if path in failures)
    return UploadOutcome(
        commit_sha=outcome.commit_sha,
        base_commit=outcome.base_commit,
        branch_created=outcome.created,
        uploaded=report.result.uploaded,
        skipped=report.result.skipped,
        bytes_sent=report.result.bytes_sent,
        failures=ordered_failures,
    )


# ---------------------------------------------------------------------------
# 构树输入（本地扫描位于 scanning.py）
# ---------------------------------------------------------------------------


def _build_tree_file(item: UploadArtifact, *, defer_non_lfs: bool = False) -> TreeFile:
    """LFS 始终写 pointer；普通文件默认预读 bytes，延迟读取时仅传本地路径。

    延迟读取仅供 DulwichCommitter 使用，由其逐 blob 读盘；自定义提交器走默认路径，
    继续在事件循环外预读，保持原有 TreeFile 输入契约。
    """
    if item.lfs and item.size > 0:
        return TreeFile(path=item.path, content=build_pointer(item.sha256, item.size))
    if defer_non_lfs:
        return TreeFile(path=item.path, content=item.local_path)
    return TreeFile(path=item.path, content=item.local_path.read_bytes())


# ---------------------------------------------------------------------------
# 提交 + candidate_commit 核对 / 整体重试
# ---------------------------------------------------------------------------


def _verification_context(
    repo: str,
    branch: str,
    outcome: CommitOutcome,
    artifacts: Iterable[UploadArtifact],
) -> VerificationContext:
    """从本次上传产物与冻结树身份构造脱敏上下文；不携带本地路径或凭证。"""
    expected_tree = tuple(ExpectedFile(path, sha) for path, sha in outcome.expected_blobs)
    by_path = {item.path: item.git_blob_sha for item in expected_tree}
    expected_files: list[ExpectedFile] = []
    lfs_objects: dict[str, int] = {}
    for artifact in artifacts:
        expected_sha = by_path.get(artifact.path)
        if expected_sha is None:
            raise RemoteVerificationError
        expected_files.append(ExpectedFile(artifact.path, expected_sha))
        if artifact.lfs and artifact.size > 0:
            previous = lfs_objects.setdefault(artifact.sha256, artifact.size)
            if previous != artifact.size:
                raise RemoteVerificationError
    return VerificationContext(
        repo=repo,
        branch=branch,
        candidate_commit=outcome.commit_sha,
        expected_tree=expected_tree,
        expected_files=tuple(expected_files),
        lfs_objects=tuple(ExpectedLfsObject(oid, size) for oid, size in lfs_objects.items()),
    )


async def _commit_with_recovery(
    committer: Committer,
    request: CommitRequest,
    probe: CommitProbe,
    landing: LandingResolver,
) -> CommitOutcome:
    """结果未知时先核对 candidate；仅确定未落地才重试（至多 _COMMIT_ATTEMPTS 次）。

    candidate 已落地 → 按服务端事实返回；有效且不同的 HEAD → 确定未落地，
    可以重试；探测失败、404 或无效响应 → 保持结果未知并立即上抛。
    分支冲突与其余异常原样上抛，绝不自动整树覆盖。
    """
    last: InmindHubError | None = None
    for _attempt in range(_COMMIT_ATTEMPTS):
        try:
            return await asyncio.to_thread(committer.commit, request)
        except (PublishResultUnknown, PublishTimeout) as exc:
            last = exc
            candidate = exc.candidate_commit
            if not candidate:
                raise
            state = await landing.resolve(request.repo, request.branch, candidate)
            if state is CandidateState.LANDED:
                # 应答丢失但提交已落地：以服务端为准直接成功。
                parent = await probe.commit_parent(request.repo, candidate)
                return CommitOutcome(
                    commit_sha=candidate,
                    base_commit=parent,
                    created=False,
                    expected_blobs=getattr(exc, 'expected_blobs', ()),
                )
            if state is CandidateState.UNKNOWN:
                raise
            # 只有完整证据确定未落地才重试；无法判断不能盲目重试。
    assert last is not None
    raise last


async def upload_files(
    config: HubConfig,
    repo: str,
    branch: str,
    message: str,
    author_name: str,
    author_email: str,
    files: Mapping[str, Path] | Iterable[tuple[str, Path]],
    *,
    policy: GitattributesPolicy = GitattributesPolicy.AUTO,
    gitattributes_content: bytes | None = None,
    committer: Committer | None = None,
    probe: CommitProbe | None = None,
    progress: TransferHandle | None = None,
    backend: HubBackend | None = None,
    mode: CommitMode = 'commit',
    continue_on_file_error: bool = False,
) -> UploadOutcome:
    """使用指定后端发布文件树；commit 完整新树、overlay 保留旧条目、orphan 丢弃旧历史。"""
    config = config.resolve()
    if type(continue_on_file_error) is not bool:
        raise TypeError('continue_on_file_error 必须是 bool')
    if mode == 'orphan' and config.hf_checkpointed_upload_optimization is True:
        raise ValueError('orphan 不支持分批检查点上传，请关闭 hf_checkpointed_upload_optimization')
    owned: GiteaBackend | None = None
    if backend is None:
        owned = create_backend(config)
        backend = owned
    try:
        # 两种工作流的选择只发生在这一个边界；下游组件不感知优化开关。
        from .workflows import SingleCommitUpload, UploadInvocation, UploadWorkflow

        active_committer = committer if committer is not None else create_committer(config, backend=backend)
        invocation = UploadInvocation(
            config=config,
            repo=repo,
            branch=branch,
            message=message,
            author_name=author_name,
            author_email=author_email,
            files=files,
            policy=policy,
            gitattributes_content=gitattributes_content,
            committer=active_committer,
            probe=probe,
            progress=progress,
            backend=backend,
            mode=mode,
            continue_on_file_error=continue_on_file_error,
        )
        workflow: UploadWorkflow
        if config.hf_checkpointed_upload_optimization is True and is_builtin_committer(active_committer):
            from .batched import BatchedUpload

            workflow = BatchedUpload(invocation)
        else:
            workflow = SingleCommitUpload(invocation)
        return await workflow.run()
    finally:
        if owned is not None:
            await owned.aclose()


__all__ = [
    'CommitProbe',
    'UploadOutcome',
    'upload_files',
]
