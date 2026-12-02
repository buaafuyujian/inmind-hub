"""上传全链路编排（C15）：本地文件 → LFS 实体 → git 提交。

``upload_files()`` 把三个已就位的模块串成一次完整发布：

1. 扫描：本地文件清单 → UploadArtifact（仅 LFS 实体流式算 SHA-256；
   按内置 LFS pattern 或超过 lfs_threshold 判定）；阈值兜底命中的文件
   额外生成根锚定字面模式（``_threshold_literal_patterns``），随
   CommitRequest.extra_lfs_patterns 交给提交器追加进 AUTO 渲染的
   .gitattributes——保证"判定为 LFS"与"声明为 LFS"始终一致；
2. 实体：``core.LfsUploader.upload()`` 去重 + 并发/重试上传全部 LFS
   实体（服务端已有对象零流量跳过）；
3. 建树：LFS 实体写 pointer 文本（``lfs.build_pointer``，零字节即空
   文件），普通文件读原始字节；根 .gitattributes 按
   ``GitattributesPolicy`` 三策略处理（AUTO/CUSTOM/NONE）；
4. 提交：``committer.Committer``（默认 DulwichCommitter，同步实现，
   以 asyncio.to_thread 包装不阻塞事件循环）替换或合并目标分支文件树。

candidate_commit 核对与整体重试（对应计划 C15）：

- ``InmindExportResultUnknown`` / ``InmindExportTimeout``（推送结果未知）：先凭
  candidate_commit 向服务端 REST 核对分支头——已落地则按服务端事实
  直接返回，**绝不重复提交**；未落地才重试，至多 2 次。重试时 LFS
  实体已全部就绪（batch 重跑全部 skip，PUT 数为 0），重复提交幂等安全；
- ``GiteaBaseBranchChanged``（乐观锁发现快照过期）：直接上抛，避免用完整
  文件清单覆盖其他调用方刚刚提交的修改；
- 两类错误之外的异常（分支保护拒绝、凭证失效等）是确定性失败，
  原样上抛，不烧重试预算。

progress 事件语义与下载侧一致：LFS 实体走 file_start/bytes/done，
普通文件不经网络无事件。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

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
from ..committer.dulwich_git import DulwichCommitter
from ..config import DEFAULT_LFS_THRESHOLD, DEFAULT_MAX_WORKERS, HubConfig
from ..errors import (
    GiteaBaseBranchChanged,
    InmindExportResultUnknown,
    InmindExportTimeout,
    InmindHubError,
    RemoteVerificationError,
)
from ..gitattributes import is_lfs_path, literal_lfs_pattern, matches_pattern
from ..lfs import build_pointer
from ..paths import valid_relative_path
from ..progress import TransferHandle
from ..providers.base import HubBackend
from ..providers.gitea_backend import GiteaBackend
from .core import LfsUploader, UploadArtifact


@dataclass(frozen=True)
class UploadOutcome:
    """upload_files() 汇总：提交结果 + LFS 实体传输统计。

    branch_created 经 candidate_commit 核对恢复的路径恒为 False——
    推送前分支是否存在已不可回溯；直接成功返回时该字段准确。
    """

    commit_sha: str
    base_commit: str | None
    branch_created: bool
    uploaded: int  # 实际 PUT 的 LFS 实体数
    skipped: int  # 服务端已有而零流量跳过的实体数
    bytes_sent: int  # PUT 发送字节总数


# 提交初始 1 次 + 确定未落地时重试 2 次；分支冲突不重试。
_COMMIT_ATTEMPTS = 3


def _require_committer_mode(committer: Committer, mode: CommitMode) -> None:
    """merge 必须由提交器明确声明支持，避免旧实现静默退化成 replace。"""
    if mode == 'replace':
        return
    supports_mode = getattr(committer, 'supports_mode', None)
    if not callable(supports_mode) or supports_mode(mode) is not True:
        raise ValueError('当前 Committer 未声明支持 merge，已停止上传')


async def _scan_artifacts(
    pairs: list[tuple[str, Path]],
    patterns: tuple[str, ...],
    threshold: int,
    max_workers: int,
) -> list[UploadArtifact]:
    """按输入顺序返回扫描结果；并行 worker 失败时抛最小序号异常。"""
    if not pairs:
        return []
    if max_workers == 1 or len(pairs) == 1:
        return [await asyncio.to_thread(_scan_one, path, local, patterns, threshold) for path, local in pairs]

    results: list[UploadArtifact | None] = [None] * len(pairs)
    failures: dict[int, BaseException] = {}
    next_index = 0

    async def worker() -> None:
        nonlocal next_index
        while next_index < len(pairs):
            index = next_index
            next_index += 1
            path, local = pairs[index]
            try:
                results[index] = await asyncio.to_thread(_scan_one, path, local, patterns, threshold)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                failures[index] = exc
                raise

    tasks = [asyncio.ensure_future(worker()) for _ in range(min(max_workers, len(pairs)))]
    try:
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
        return [result for result in results if result is not None]
    finally:
        # 无论成功、失败或取消，都等待 worker 协程退出，避免泄漏在途任务。
        await asyncio.gather(*tasks, return_exceptions=True)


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
    mode: CommitMode = 'replace',
) -> UploadOutcome:
    """上传本地文件；replace 整树替换，merge 保留未冲突旧条目。失败时已上传实体不回滚。

    files 为 {仓库相对路径: 本地路径} 映射或 (路径, 本地路径) 对清单。
    committer / probe 是可注入的测试缝；默认 DulwichCommitter + Gitea REST。
    """
    config = config.resolve()
    if mode not in ('replace', 'merge'):
        raise ValueError(f'不支持的上传模式: {mode!r}')
    active_committer = (
        committer
        if committer is not None
        else DulwichCommitter(config, api=backend, transport_factory=backend.git_transport)
    )
    _require_committer_mode(active_committer, mode)
    if config.verify_remote:
        # 核验能力必须在任何 LFS 写入或 Git 推送之前确定。
        if not isinstance(active_committer, DulwichCommitter):
            raise ValueError('当前 Committer 不支持 verify_remote 远端核验')
        require_remote_tree_api(backend)
    if mode == 'merge' and isinstance(active_committer, DulwichCommitter):
        # 只有内置 merge 需要 Gitea 风格只读接口；自定义提交器自行声明其能力。
        require_merge_api(backend)
    pairs = _normalize_files(files)
    patterns = config.effective_lfs_patterns
    threshold = config.lfs_threshold if config.lfs_threshold is not None else DEFAULT_LFS_THRESHOLD
    # 扫描在事件循环外执行（本地磁盘 IO），worker 数与传输并发共享同一上限。
    artifacts = await _scan_artifacts(pairs, patterns, threshold, max(1, config.max_workers or DEFAULT_MAX_WORKERS))
    # 阈值兜底：未命中任何 pattern 却因大小被判 LFS 的文件，必须有对应的
    # .gitattributes 声明行，否则 pointer 进树而声明缺失，git clone 会拉到
    # pointer 文本本身（AUTO 策略下由提交器追加渲染这些字面模式）。
    extra_patterns = _threshold_literal_patterns(artifacts, patterns)

    async with LfsUploader(config, repo, branch, progress=progress, provider=backend) as uploader:
        transfer = await uploader.upload(artifacts)

    # 仅默认实现及其子类支持路径延迟读取；自定义提交器继续接收完整 bytes。
    defer_non_lfs = isinstance(active_committer, DulwichCommitter)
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
    active_probe = probe if probe is not None else backend
    outcome = await _commit_with_recovery(active_committer, request, active_probe)
    if config.verify_remote:
        await _verify_remote_commit(backend, active_probe, request, outcome)
    return UploadOutcome(
        commit_sha=outcome.commit_sha,
        base_commit=outcome.base_commit,
        branch_created=outcome.created,
        uploaded=transfer.uploaded,
        skipped=transfer.skipped,
        bytes_sent=transfer.bytes_sent,
    )


# ---------------------------------------------------------------------------
# 输入规整与本地扫描（纯函数 / 同步实现，经 to_thread 调用）
# ---------------------------------------------------------------------------


def _normalize_files(
    files: Mapping[str, Path] | Iterable[tuple[str, Path]],
) -> list[tuple[str, Path]]:
    """清单规整 + 编程层预校验：坏输入在任何网络动作之前失败。

    与提交器的 _validate_tree_file 同一组规则（路径合法、无 .git 段、
    无重复路径），这里提前拦截是为了"不上传半个批次"——LFS 实体上传
    发生在提交器校验之前。
    """
    pairs = list(files.items()) if isinstance(files, Mapping) else list(files)
    if not pairs:
        raise ValueError('文件清单不能为空')
    seen: set[str] = set()
    out: list[tuple[str, Path]] = []
    for path, local in pairs:
        if not valid_relative_path(path) or any(part == '.git' for part in path.split('/')):
            raise ValueError(f'仓库相对路径不合法: {path!r}')
        if path in seen:
            raise ValueError(f'文件清单存在重复路径: {path!r}')
        seen.add(path)
        out.append((path, Path(local)))
    return out


def _scan_one(path: str, local: Path, patterns: tuple[str, ...], threshold: int) -> UploadArtifact:
    """所有文件只 stat；仅需要 LFS 对象 ID 的内容流式计算 SHA-256。"""
    if not local.is_file():
        raise ValueError(f'本地文件不存在: {local}')
    size = local.stat().st_size
    lfs = size > 0 and (is_lfs_path(path, patterns) or size >= threshold)
    if not lfs:
        return UploadArtifact(local_path=local, path=path, size=size, sha256='', lfs=False)
    digest = hashlib.sha256()
    hashed_size = 0
    with local.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            hashed_size += len(chunk)
            digest.update(chunk)
    if hashed_size != size:
        raise ValueError(f'本地文件在扫描期间发生变化: {local}')
    return UploadArtifact(local_path=local, path=path, size=size, sha256=digest.hexdigest(), lfs=True)


def _threshold_literal_patterns(artifacts: list[UploadArtifact], patterns: tuple[str, ...]) -> tuple[str, ...]:
    """为"阈值命中但未命中任何 pattern"的 LFS 文件生成根锚定字面模式。

    零字节文件不判 LFS（_scan_one 已保证 lfs=True 时 size>0），这里无需再判。
    生成的字面模式逐条过自家匹配器自校验：转义/引号语义一旦与匹配器脱节，
    说明是编程错误，立刻暴露而不是把不一致的 .gitattributes 推上去。
    """
    extras: list[str] = []
    for item in artifacts:
        if item.lfs and not is_lfs_path(item.path, patterns):
            literal = literal_lfs_pattern(item.path)
            if not matches_pattern(item.path, literal):
                raise InmindHubError(f'LFS 字面模式自校验失败: {item.path!r}')
            extras.append(literal)
    return tuple(extras)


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


async def _verify_remote_commit(
    backend: HubBackend,
    probe: CommitProbe,
    request: CommitRequest,
    outcome: CommitOutcome,
) -> None:
    """核对 candidate HEAD 及构树时冻结的完整远端叶子树。"""
    landed = await probe.head_equals(request.repo, request.branch, outcome.commit_sha)
    if landed is None:
        raise InmindExportResultUnknown(
            candidate_commit=outcome.commit_sha,
            expected_blobs=outcome.expected_blobs,
        )
    if landed is False:
        raise GiteaBaseBranchChanged
    remote = require_remote_tree_api(backend)
    entries = await asyncio.to_thread(remote.remote_tree, request.repo, outcome.commit_sha)
    actual = tuple(sorted((entry.path, entry.sha) for entry in entries))
    if actual != outcome.expected_blobs:
        raise RemoteVerificationError


async def _commit_with_recovery(
    committer: Committer,
    request: CommitRequest,
    probe: CommitProbe,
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
        except (InmindExportResultUnknown, InmindExportTimeout) as exc:
            last = exc
            candidate = exc.candidate_commit
            if not candidate:
                raise
            landed = await probe.head_equals(request.repo, request.branch, candidate)
            if landed is True:
                # 应答丢失但提交已落地：以服务端为准直接成功。
                parent = await probe.commit_parent(request.repo, candidate)
                return CommitOutcome(
                    commit_sha=candidate,
                    base_commit=parent,
                    created=False,
                    expected_blobs=getattr(exc, 'expected_blobs', ()),
                )
            if landed is None:
                raise
            # 只有有效且不同的 HEAD 才能确定未落地；探测失败不能盲目重试。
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
    mode: CommitMode = 'replace',
) -> UploadOutcome:
    """使用指定后端发布文件树；replace 整树替换，merge 保留未冲突旧条目。"""
    config = config.resolve()
    owned: GiteaBackend | None = None
    if backend is None:
        owned = GiteaBackend(config)
        backend = owned
    try:
        return await _upload_files_impl(
            config,
            repo,
            branch,
            message,
            author_name,
            author_email,
            files,
            policy=policy,
            gitattributes_content=gitattributes_content,
            committer=committer,
            probe=probe,
            progress=progress,
            backend=backend,
            mode=mode,
        )
    finally:
        if owned is not None:
            await owned.aclose()


__all__ = [
    'CommitProbe',
    'UploadOutcome',
    'upload_files',
]
