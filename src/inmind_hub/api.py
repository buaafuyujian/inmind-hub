"""同步公开门面（C16）：asyncio.run 驱动 aio.py，不复制任何上传/下载逻辑。

同步函数在已运行的事件循环中调用会抛 RuntimeError——此时应改用包级的
``upload_async`` / ``download_async``（并发模型由调用方自己驱动）。

与异步层一样支持两种等价调用形态：位置参数，或单个请求对象
（DownloadRequest / UploadRequest）；归一化只在 aio 层发生一次。

串行 / 并发的选择沿用异步层语义：``config.max_workers = 1`` 走串行路径，
大于 1 走并发路径。提交器是同步实现，编排层已用 asyncio.to_thread 包装，
事件循环不被阻塞。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from pathlib import Path

from .aio import download_async, upload_async
from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .downloader import DownloadedFile
from .progress import TransferHandle
from .providers import FileEntry, HubBackend, RepoProvider
from .requests import DownloadRequest, UploadRequest
from .uploader import UploadOutcome


def _ensure_no_running_loop() -> None:
    """同步 API 无法驱动已在运行的事件循环，提前给出可操作的错误。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError('同步 API 不能在运行中的事件循环里调用，请改用包级 upload_async/download_async 异步 API')


def download(
    config: HubConfig | DownloadRequest,
    repo: str | None = None,
    commit: str | None = None,
    directory: str | Path | None = None,
    files: Iterable[FileEntry] | None = None,
    progress: TransferHandle | None = None,
    *,
    provider: RepoProvider | None = None,
) -> list[DownloadedFile]:
    """同步下载仓库 commit 下的文件到目录，返回下载结果列表。

    首参数接受 HubConfig（位置参数形态，其余必填参数随后）或
    DownloadRequest（请求对象形态，不得再传其他参数）。

    ``files`` 为 None 时递归遍历仓库全部文件；显式传入时只下载给定清单。
    ``directory`` 不存在时自动创建（含父级，由 Downloader 统一负责）。
    ``config`` 未 resolve 时在此自动 resolve（显式参数 > 环境变量 > 默认值）。
    ``max_workers=1`` 走串行路径，大于 1 走并发路径。
    ``provider`` 为元数据适配器注入点（RepoProvider 协议），缺省为 Gitea。
    """
    _ensure_no_running_loop()
    return asyncio.run(download_async(config, repo, commit, directory, files, progress, provider=provider))


def upload(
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
    """同步上传本地文件并整体覆盖目标分支（不存在则新建），返回发布汇总。

    首参数接受 HubConfig（位置参数形态，其余必填参数随后）或
    UploadRequest（请求对象形态，不得再传其他参数）。

    ``files`` 为 {仓库相对路径: 本地路径} 映射或 (路径, 本地路径) 对清单。
    ``config`` 未 resolve 时在此自动 resolve。已存在分支保留目标父提交；
    新分支创建无父根提交。默认分支允许写入。
    """
    _ensure_no_running_loop()
    return asyncio.run(
        upload_async(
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
    )


__all__ = [
    'download',
    'upload',
]
