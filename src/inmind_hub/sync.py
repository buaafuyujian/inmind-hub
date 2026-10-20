"""同步门面（薄封装）：asyncio.run 驱动异步实现，不复制任何下载逻辑。

C16 将以此为基础扩展为完整门面（upload / 提交 / 进度订阅），当前只覆盖
下载。同步函数在已运行的事件循环中调用会抛 RuntimeError——此时应改用
``inmind_hub.downloader`` 里的异步 API（并发模型由调用方自己驱动）。

串行 / 并发的选择沿用异步层语义：``config.max_workers = 1`` 走串行路径，
大于 1 走并发路径（见 ``Downloader.download`` 的路由）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from pathlib import Path

from .config import HubConfig
from .downloader import DownloadedFile, Downloader
from .progress import TransferHandle
from .providers import FileEntry, GiteaProvider


def _ensure_no_running_loop() -> None:
    """同步 API 无法驱动已在运行的事件循环，提前给出可操作的错误。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError('同步 API 不能在运行中的事件循环里调用，请改用 inmind_hub.downloader 异步 API')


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
