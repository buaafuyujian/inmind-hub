"""上传全链路编排（C15）：本地文件 → LFS 实体 → git 提交。

``upload_files()`` 把三个已就位的模块串成一次完整发布：

1. 扫描：本地文件清单 → UploadArtifact（流式算 SHA-256；按内置 LFS
   pattern 或超过 lfs_threshold 判定实体走 LFS）；阈值兜底命中的文件
   额外生成根锚定字面模式（``_threshold_literal_patterns``），随
   CommitRequest.extra_lfs_patterns 交给提交器追加进 AUTO 渲染的
   .gitattributes——保证"判定为 LFS"与"声明为 LFS"始终一致；
2. 实体：``core.LfsUploader.upload()`` 去重 + 并发/重试上传全部 LFS
   实体（服务端已有对象零流量跳过）；
3. 建树：LFS 实体写 pointer 文本（``lfs.build_pointer``，零字节即空
   文件），普通文件读原始字节；根 .gitattributes 按
   ``GitattributesPolicy`` 三策略处理（AUTO/CUSTOM/NONE）；
4. 提交：``committer.Committer``（默认 DulwichCommitter，同步实现，
   以 asyncio.to_thread 包装不阻塞事件循环）整体覆盖目标分支。

candidate_commit 核对与整体重试（对应计划 C15）：

- ``InmindExportResultUnknown``（推送应答丢失，结果未知）：先凭
  candidate_commit 向服务端 REST 核对分支头——已落地则按服务端事实
  直接返回，**绝不重复提交**；未落地才重试，至多 2 次。重试时 LFS
  实体已全部就绪（batch 重跑全部 skip，PUT 数为 0），重复提交幂等安全；
- ``GiteaBaseBranchChanged``（乐观锁发现快照过期）：提交器会重读快照
  重建提交，同一重试预算内直接重试；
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
from typing import Protocol
from urllib.parse import quote

from ..committer.base import (
    CommitOutcome,
    CommitRequest,
    Committer,
    GitattributesPolicy,
    TreeFile,
)
from ..committer.dulwich_git import DulwichCommitter
from ..config import DEFAULT_LFS_THRESHOLD, HubConfig
from ..errors import GiteaBaseBranchChanged, InmindExportResultUnknown, InmindHubError
from ..gitattributes import is_lfs_path, literal_lfs_pattern, matches_pattern
from ..http import create_async_client
from ..lfs import build_pointer
from ..paths import valid_commit, valid_relative_path
from ..progress import TransferHandle
from .core import LfsUploader, UploadArtifact


@dataclass(frozen=True)
class UploadOutcome:
    """upload_files() 汇总：提交结果 + LFS 实体传输统计。

    branch_created 经 candidate_commit 核对恢复的路径恒为 False——
    推送前分支是否存在已不可回溯；直接成功返回时该字段准确。
    """

    commit_sha: str
    base_commit: str
    branch_created: bool
    uploaded: int      # 实际 PUT 的 LFS 实体数
    skipped: int       # 服务端已有而零流量跳过的实体数
    bytes_sent: int    # PUT 发送字节总数


class CommitProbe(Protocol):
    """candidate_commit 核对的最小接口；单测注入假实现即可离线验证重试路径。"""

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool:
        """目标分支头是否等于给定 SHA（分支不存在或探测失败返回 False）。"""
        ...

    async def commit_parent(self, repo: str, sha: str) -> str:
        """读取提交的父提交 SHA（尽力而为；任何失败返回 ''）。"""
        ...


# 提交初始 1 次 + 结果未知/快照过期重试 2 次（计划 C15）。
_COMMIT_ATTEMPTS = 3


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
) -> UploadOutcome:
    """上传本地文件并整体覆盖目标分支；失败时已上传实体不回滚（幂等可重跑）。

    files 为 {仓库相对路径: 本地路径} 映射或 (路径, 本地路径) 对清单。
    committer / probe 是可注入的测试缝；默认 DulwichCommitter + Gitea REST。
    """
    config = config.resolve()
    pairs = _normalize_files(files)
    patterns = config.effective_lfs_patterns
    threshold = config.lfs_threshold if config.lfs_threshold is not None else DEFAULT_LFS_THRESHOLD
    # 扫描在事件循环外执行（本地磁盘 IO），大文件不占事件循环线程。
    artifacts = [await asyncio.to_thread(_scan_one, path, local, patterns, threshold) for path, local in pairs]
    # 阈值兜底：未命中任何 pattern 却因大小被判 LFS 的文件，必须有对应的
    # .gitattributes 声明行，否则 pointer 进树而声明缺失，git clone 会拉到
    # pointer 文本本身（AUTO 策略下由提交器追加渲染这些字面模式）。
    extra_patterns = _threshold_literal_patterns(artifacts, patterns)

    async with LfsUploader(config, repo, branch, progress=progress) as uploader:
        transfer = await uploader.upload(artifacts)

    active_committer = committer if committer is not None else DulwichCommitter(config)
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
    )
    active_probe = probe if probe is not None else _RestProbe(config)
    outcome = await _commit_with_recovery(active_committer, request, active_probe)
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
    """stat + 流式 SHA-256；LFS 判定 = 命中内置 pattern 或大小达到阈值。

    零字节文件不判 LFS（pointer 即空文件，没有实体可传）。
    """
    if not local.is_file():
        raise ValueError(f'本地文件不存在: {local}')
    digest = hashlib.sha256()
    size = 0
    with local.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
    lfs = size > 0 and (is_lfs_path(path, patterns) or size >= threshold)
    return UploadArtifact(
        local_path=local,
        path=path,
        size=size,
        sha256=digest.hexdigest(),
        lfs=lfs,
    )


def _threshold_literal_patterns(
    artifacts: list[UploadArtifact], patterns: tuple[str, ...]
) -> tuple[str, ...]:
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


async def _commit_with_recovery(
    committer: Committer,
    request: CommitRequest,
    probe: CommitProbe,
) -> CommitOutcome:
    """提交并在结果未知/快照过期时整体重试（至多 _COMMIT_ATTEMPTS 次）。

    InmindExportResultUnknown：candidate 已落地 → 按服务端事实返回（绝不
    重复提交）；未落地 → 重试。GiteaBaseBranchChanged：良性竞争，重读快照
    重建提交。其余异常确定性失败，原样上抛。
    """
    last: InmindHubError | None = None
    for _attempt in range(_COMMIT_ATTEMPTS):
        try:
            return await asyncio.to_thread(committer.commit, request)
        except InmindExportResultUnknown as exc:
            last = exc
            candidate = exc.candidate_commit
            if candidate and await probe.head_equals(request.repo, request.branch, candidate):
                # 应答丢失但提交已落地：以服务端为准直接成功。
                parent = await probe.commit_parent(request.repo, candidate)
                return CommitOutcome(commit_sha=candidate, base_commit=parent, created=False)
            # 未落地（或无法确认）：进入下一轮重试。LFS 实体已全部就绪，
            # 重跑 batch 全部 skip，重建提交幂等安全。
        except GiteaBaseBranchChanged as exc:
            # 推送窗口内目标分支被他人改动：快照过期，下一轮提交器会
            # 重读快照、以新的默认分支头为父重建提交。
            last = exc
    assert last is not None
    raise last


class _RestProbe:
    """candidate_commit 核对的默认实现：Gitea REST 读取分支头 / 提交父。

    每次探测自建短连接客户端（与提交器 _RestRepoApi 同一约定：探测是
    低频动作，无需池化）。探测失败一律按"未落地/无父"处理——安全方向
    是重试幂等的提交，而不是把可能已落地的提交再推一次。
    """

    def __init__(self, config: HubConfig) -> None:
        if not config.base_url:
            raise ValueError('config.base_url 不能为空（需先 resolve()）')
        self._config = config
        self._base = config.base_url.rstrip('/')
        self._token = config.token

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool:
        quoted = quote(repo, safe='/')
        headers = {'Authorization': f'token {self._token}'} if self._token else {}
        try:
            async with create_async_client(self._config) as client:
                response = await client.get(
                    f'{self._base}/api/v1/repos/{quoted}/branches/{quote(branch, safe="")}',
                    headers=headers,
                )
        except Exception:
            # 探测本身网络失败：无法确认落地，按未落地处理（调用方重试）。
            return False
        try:
            if response.status_code != 200:
                # 404（分支不存在）与其余状态统一为"未落地"
                return False
            data = response.json()
        except ValueError:
            return False
        finally:
            await response.aclose()
        head = data.get('commit', {}).get('id') if isinstance(data, dict) else None
        return isinstance(head, str) and head == sha

    async def commit_parent(self, repo: str, sha: str) -> str:
        quoted = quote(repo, safe='/')
        headers = {'Authorization': f'token {self._token}'} if self._token else {}
        try:
            async with create_async_client(self._config) as client:
                response = await client.get(
                    f'{self._base}/api/v1/repos/{quoted}/git/commits/{quote(sha, safe="")}',
                    headers=headers,
                )
        except Exception:
            return ''
        try:
            if response.status_code != 200:
                return ''
            data = response.json()
        except ValueError:
            return ''
        finally:
            await response.aclose()
        parents = data.get('parents') if isinstance(data, dict) else None
        if isinstance(parents, list) and parents and isinstance(parents[0], dict):
            parent = parents[0].get('sha')
            if isinstance(parent, str) and valid_commit(parent):
                return parent
        return ''


__all__ = [
    'CommitProbe',
    'UploadOutcome',
    'upload_files',
]



