"""同步门面（薄封装）：asyncio.run 驱动异步实现，不复制任何上传/下载逻辑。

C15 起覆盖上传与下载两个方向。同步函数在已运行的事件循环中调用会抛
RuntimeError——此时应改用 ``inmind_hub.downloader`` / ``inmind_hub.uploader``
里的异步 API（并发模型由调用方自己驱动）。

串行 / 并发的选择沿用异步层语义：``config.max_workers = 1`` 走串行路径，
大于 1 走并发路径。提交器是同步实现，编排层（orchestrate.upload_files）
已用 asyncio.to_thread 包装，事件循环不被阻塞。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from pathlib import Path

from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .downloader import DownloadedFile, Downloader
from .progress import TransferHandle
from .providers import FileEntry, GiteaProvider
from .uploader import UploadOutcome, upload_files


def _ensure_no_running_loop() -> None:
    """同步 API 无法驱动已在运行的事件循环，提前给出可操作的错误。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError('同步 API 不能在运行中的事件循环里调用，请改用 inmind_hub.downloader/uploader 异步 API')


async def _walk_files(provider: GiteaProvider, repo: str, commit: str, path: str = '') -> list[FileEntry]:
    """递归列出 commit 下的全部文件（目录不入结果）。

    ``list_files`` 只返回单级目录，这里逐层展开；C16 门面化时
    这个助手可能上提为公共能力。
    """
    entries = await provider.list_files(repo, commit, path)
    files: list[FileEntry] = []
    for entry in entries:
        if entry.is_directory:
            files.extend(await _walk_files(provider, repo, commit, entry.path))
        else:
            files.append(entry)
    return files


async def _download_async(
    config: HubConfig,
    repo: str,
    commit: str,
    directory: str | Path,
    files: Iterable[FileEntry] | None,
    progress: TransferHandle | None,
) -> list[DownloadedFile]:
    """异步实现本体：门面薄到只剩组装 provider/downloader 这一层。"""
    provider = GiteaProvider(config)
    if files is None:
        files = await _walk_files(provider, repo, commit)
    async with Downloader(config, provider, repo, commit, directory, progress=progress) as downloader:
        return await downloader.download(files)


def download(
    config: HubConfig,
    repo: str,
    commit: str,
    directory: str | Path,
    files: Iterable[FileEntry] | None = None,
    progress: TransferHandle | None = None,
) -> list[DownloadedFile]:
    """同步下载仓库 commit 下的文件到 ``directory``，返回下载结果列表。

    ``files`` 为 None 时递归遍历仓库全部文件；显式传入时只下载给定清单。
    ``directory`` 不存在时自动创建（含父级，由 Downloader 统一负责）。
    ``config`` 未 resolve 时在此自动 resolve（显式参数 > 环境变量 > 默认值）。
    ``max_workers=1`` 走串行路径，大于 1 走并发路径。
    """
    _ensure_no_running_loop()
    if config.connect_timeout is None:
        config = config.resolve()
    return asyncio.run(_download_async(config, repo, commit, directory, files, progress))


def upload(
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
    """同步上传本地文件并整体覆盖目标分支（不存在则新建），返回发布汇总。

    ``files`` 为 {仓库相对路径: 本地路径} 映射或 (路径, 本地路径) 对清单。
    ``config`` 未 resolve 时在此自动 resolve。目标分支为仓库默认分支时
    由提交器在推送前拒绝（客户端校验，零写入）。
    """
    _ensure_no_running_loop()
    if config.connect_timeout is None:
        config = config.resolve()
    return asyncio.run(
        upload_files(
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
    )
