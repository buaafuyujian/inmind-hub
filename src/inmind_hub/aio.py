"""异步公开 API（C16）：已有事件循环的调用方（Web 服务、notebook）直接使用。

``upload_async`` / ``download_async`` 是包级异步门面；同步门面（api.py）
以 asyncio.run 包装本模块——上传/下载的组装逻辑只有这一份，同步层薄到
只剩驱动与"运行中事件循环"守卫。

每个入口支持两种等价调用形态：位置参数（原样保留），或单个请求对象
（DownloadRequest / UploadRequest，见 requests.py）；传请求对象时不得
再传其他参数（TypeError）。coerce_* 把两种形态折叠为唯一请求对象，
门面以下只面对请求对象。

串行 / 并发的选择沿用各子包语义：``config.max_workers = 1`` 走串行路径，
大于 1 走并发路径。提交器是同步实现，编排层（uploader.upload_files）已用
asyncio.to_thread 包装，事件循环不被阻塞。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .downloader import DownloadedFile, Downloader
from .progress import TransferHandle
from .providers import FileEntry, GiteaBackend, GiteaProvider, HubBackend, RepoBackend, RepoProvider
from .requests import (
    DownloadRequest,
    UploadRequest,
    coerce_download_request,
    coerce_upload_request,
)
from .uploader import UploadOutcome, upload_files


async def _walk_files(provider: RepoProvider, repo: str, commit: str, path: str = '') -> list[FileEntry]:
    """迭代式 DFS；仅根目录遍历可使用 Provider 的递归 Tree 优化。"""
    recursive_lister = getattr(provider, 'list_files_recursive', None)
    if not path and callable(recursive_lister):
        recursive = await recursive_lister(repo, commit)
        if recursive is not None:
            return recursive
    files: list[FileEntry] = []
    pending = [path]
    while pending:
        current = pending.pop()
        entries = await provider.list_files(repo, commit, current)
        directories: list[str] = []
        for entry in entries:
            if entry.is_directory:
                directories.append(entry.path)
            else:
                files.append(entry)
        pending.extend(reversed(directories))
    return files


async def download_async(
    config: HubConfig | DownloadRequest,
    repo: str | None = None,
    commit: str | None = None,
    directory: str | Path | None = None,
    files: Iterable[FileEntry] | None = None,
    progress: TransferHandle | None = None,
    *,
    provider: RepoBackend | None = None,
) -> list[DownloadedFile]:
    """异步下载仓库 commit 下的文件到目录，返回下载结果列表。

    首参数接受 HubConfig（位置参数形态，其余必填参数随后）或
    DownloadRequest（请求对象形态，不得再传其他参数）。

    ``files`` 为 None 时递归遍历仓库全部文件；显式传入时只下载给定清单。
    ``directory`` 不存在时自动创建（含父级，由 Downloader 统一负责）。
    ``config`` 未 resolve 时在此自动 resolve（显式参数 > 环境变量 > 默认值）。

    ``provider`` 为完整下载后端注入点（RepoBackend 协议）：缺省创建
    GiteaBackend 并由本函数负责关闭；显式传入时生命周期归调用方
    （本函数不关闭），完整下载后端需同时实现 RepoProvider 与 TransportProvider。
    """
    request = coerce_download_request(config, repo, commit, directory, files, progress, provider)
    cfg = request.config.resolve()
    provider = request.provider
    owned: GiteaProvider | None = None
    if provider is None:
        owned = GiteaBackend(cfg)
        provider = owned
    try:
        entries = request.files
        if entries is None:
            entries = await _walk_files(provider, request.repo, request.commit)
        async with Downloader(
            cfg, provider, request.repo, request.commit, request.directory, progress=request.progress
        ) as downloader:
            return await downloader.download(entries)
    finally:
        if owned is not None:
            await owned.aclose()


async def upload_async(
    config: HubConfig | UploadRequest,
    repo: str | None = None,
    branch: str | None = None,
    message: str | None = None,
    author_name: str | None = None,
    author_email: str | None = None,
    files: Mapping[str, Path] | Iterable[tuple[str, Path]] | None = None,
    *,
    policy: GitattributesPolicy | None = None,
    gitattributes_content: bytes | None = None,
    committer: Committer | None = None,
    progress: TransferHandle | None = None,
    backend: HubBackend | None = None,
) -> UploadOutcome:
    """异步上传本地文件并整体覆盖目标分支（不存在则新建），返回发布汇总。

    首参数接受 HubConfig（位置参数形态，其余必填参数随后）或
    UploadRequest（请求对象形态，不得再传其他参数）。

    ``files`` 为 {仓库相对路径: 本地路径} 映射或 (路径, 本地路径) 对清单。
    已存在分支以目标 HEAD 为父提交；新分支创建无父根提交。默认分支允许写入。
    失败时已上传实体不回滚（幂等可重跑）。
    """
    request = coerce_upload_request(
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
        progress=progress,
        backend=backend,
    )
    cfg = request.config.resolve()
    return await upload_files(
        cfg,
        request.repo,
        request.branch,
        request.message,
        request.author_name,
        request.author_email,
        request.files,
        policy=request.policy,
        gitattributes_content=request.gitattributes_content,
        committer=request.committer,
        progress=request.progress,
        backend=request.backend,
    )


__all__ = [
    'download_async',
    'upload_async',
]
