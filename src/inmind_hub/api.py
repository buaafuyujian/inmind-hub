"""同步公开门面：仅负责驱动异步实现，不复制传输逻辑。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from pathlib import Path

from .aio import download_async, upload_async, upload_directory_async
from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .downloader import DownloadResult
from .progress import TransferHandle
from .providers import HubBackend, RepoBackend
from .requests import DownloadRequest, UploadMode, UploadRequest
from .uploader import UploadOutcome


def _ensure_no_running_loop() -> None:
    """同步 API 无法驱动已在运行的事件循环，提前给出可操作的错误。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError('同步 API 不能在运行中的事件循环里调用，请改用包级异步 API')


def download(
    config: HubConfig | DownloadRequest,
    repo: str | None = None,
    branch: str | None = None,
    directory: str | Path | None = None,
    paths: Iterable[str] | None = None,
    progress: TransferHandle | None = None,
    *,
    provider: RepoBackend | None = None,
    commit: str | None = None,
    continue_on_file_error: bool = False,
) -> DownloadResult:
    """同步下载分支/提交/默认分支；paths 为 None 时下载完整文件树。"""
    _ensure_no_running_loop()
    return asyncio.run(
        download_async(
            config,
            repo,
            branch,
            directory,
            paths,
            progress,
            provider=provider,
            commit=commit,
            continue_on_file_error=continue_on_file_error,
        )
    )


def upload(
    config: HubConfig | UploadRequest,
    repo: str | None = None,
    branch: str | None = None,
    files: Mapping[str, Path] | Iterable[tuple[str, Path]] | None = None,
    *,
    message: str | None = None,
    author_name: str | None = None,
    author_email: str | None = None,
    mode: str | UploadMode | None = None,
    policy: GitattributesPolicy | None = None,
    gitattributes_content: bytes | None = None,
    committer: Committer | None = None,
    progress: TransferHandle | None = None,
    backend: HubBackend | None = None,
    continue_on_file_error: bool = False,
) -> UploadOutcome:
    """同步上传文件映射；mode 默认为 'commit'。"""
    _ensure_no_running_loop()
    return asyncio.run(
        upload_async(
            config,
            repo,
            branch,
            files,
            message=message,
            author_name=author_name,
            author_email=author_email,
            mode=mode,
            policy=policy,
            gitattributes_content=gitattributes_content,
            committer=committer,
            progress=progress,
            backend=backend,
            continue_on_file_error=continue_on_file_error,
        )
    )


def upload_directory(
    config: HubConfig,
    repo: str,
    branch: str,
    directory: str | Path,
    *,
    message: str,
    author_name: str,
    author_email: str,
    mode: str | UploadMode = UploadMode.COMMIT,
    policy: GitattributesPolicy | None = None,
    gitattributes_content: bytes | None = None,
    gitignore_content: str | bytes | None = None,
    committer: Committer | None = None,
    progress: TransferHandle | None = None,
    backend: HubBackend | None = None,
    continue_on_file_error: bool = False,
) -> UploadOutcome:
    """同步递归上传目录；mode 默认为 'commit'。"""
    _ensure_no_running_loop()
    return asyncio.run(
        upload_directory_async(
            config,
            repo,
            branch,
            directory,
            message=message,
            author_name=author_name,
            author_email=author_email,
            mode=mode,
            policy=policy,
            gitattributes_content=gitattributes_content,
            gitignore_content=gitignore_content,
            committer=committer,
            progress=progress,
            backend=backend,
            continue_on_file_error=continue_on_file_error,
        )
    )


__all__ = ['download', 'upload', 'upload_directory']
