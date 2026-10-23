"""异步公开 API（C16）：已有事件循环的调用方（Web 服务、notebook）直接使用。

``upload_async`` / ``download_async`` 是包级异步门面；同步门面（api.py）
以 asyncio.run 包装本模块——上传/下载的组装逻辑只有这一份，同步层薄到
只剩驱动与"运行中事件循环"守卫。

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
from .providers import FileEntry, GiteaProvider, RepoProvider
from .uploader import UploadOutcome, upload_files


async def _walk_files(provider: RepoProvider, repo: str, commit: str, path: str = '') -> list[FileEntry]:
    """递归列出 commit 下的全部文件（目录不入结果）。

    ``list_files`` 只返回单级目录，这里逐层展开。
    """
    entries = await provider.list_files(repo, commit, path)
    files: list[FileEntry] = []
    for entry in entries:
        if entry.is_directory:
            files.extend(await _walk_files(provider, repo, commit, entry.path))
        else:
            files.append(entry)
    return files


async def download_async(
    config: HubConfig,
    repo: str,
    commit: str,
    directory: str | Path,
    files: Iterable[FileEntry] | None = None,
    progress: TransferHandle | None = None,
    *,
    provider: RepoProvider | None = None,
) -> list[DownloadedFile]:
    """异步下载仓库 commit 下的文件到 ``directory``，返回下载结果列表。

    ``files`` 为 None 时递归遍历仓库全部文件；显式传入时只下载给定清单。
    ``directory`` 不存在时自动创建（含父级，由 Downloader 统一负责）。
    ``config`` 未 resolve 时在此自动 resolve（显式参数 > 环境变量 > 默认值）。

    ``provider`` 为元数据适配器注入点（RepoProvider 协议）：缺省创建
    GiteaProvider 并由本函数负责关闭；显式传入时生命周期归调用方
    （本函数不关闭），换宿主后端只需传入对应适配器，门面零改动。
    """
    if config.connect_timeout is None:
        config = config.resolve()
    owns_provider = provider is None
    if owns_provider:
        provider = GiteaProvider(config)
    try:
        if files is None:
            files = await _walk_files(provider, repo, commit)
        async with Downloader(config, provider, repo, commit, directory, progress=progress) as downloader:
            return await downloader.download(files)
    finally:
        if owns_provider:
            await provider.aclose()


async def upload_async(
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
    progress: TransferHandle | None = None,
) -> UploadOutcome:
    """异步上传本地文件并整体覆盖目标分支（不存在则新建），返回发布汇总。

    ``files`` 为 {仓库相对路径: 本地路径} 映射或 (路径, 本地路径) 对清单。
    目标分支为仓库默认分支时由提交器在推送前拒绝（客户端校验，零写入）。
    失败时已上传实体不回滚（幂等可重跑）。
    """
    if config.connect_timeout is None:
        config = config.resolve()
    return await upload_files(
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
    )


__all__ = [
    'download_async',
    'upload_async',
]
