"""轻量客户端外观：复用配置，也接受包含独立配置的请求对象。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from . import aio, api
from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .downloader import DownloadResult
from .progress import TransferHandle
from .providers import HubBackend, RepoBackend
from .requests import DownloadRequest, UploadMode, UploadRequest
from .uploader import UploadOutcome


class Client:
    """保存默认 HubConfig，提供普通参数和请求对象两种调用形态。"""

    def __init__(self, config: HubConfig):
        self.config = config

    def download(
        self,
        repo: str | DownloadRequest,
        branch: str | None = None,
        directory: str | Path | None = None,
        paths: Iterable[str] | None = None,
        progress: TransferHandle | None = None,
        *,
        provider: RepoBackend | None = None,
        commit: str | None = None,
        continue_on_file_error: bool = False,
    ) -> DownloadResult:
        if isinstance(repo, DownloadRequest):
            return api.download(
                repo,
                branch=branch,
                directory=directory,
                paths=paths,
                progress=progress,
                provider=provider,
                commit=commit,
                continue_on_file_error=continue_on_file_error,
            )
        return api.download(
            self.config,
            repo,
            branch,
            directory,
            paths,
            progress,
            provider=provider,
            commit=commit,
            continue_on_file_error=continue_on_file_error,
        )

    async def download_async(
        self,
        repo: str | DownloadRequest,
        branch: str | None = None,
        directory: str | Path | None = None,
        paths: Iterable[str] | None = None,
        progress: TransferHandle | None = None,
        *,
        provider: RepoBackend | None = None,
        commit: str | None = None,
        continue_on_file_error: bool = False,
    ) -> DownloadResult:
        if isinstance(repo, DownloadRequest):
            return await aio.download_async(
                repo,
                branch=branch,
                directory=directory,
                paths=paths,
                progress=progress,
                provider=provider,
                commit=commit,
                continue_on_file_error=continue_on_file_error,
            )
        return await aio.download_async(
            self.config,
            repo,
            branch,
            directory,
            paths,
            progress,
            provider=provider,
            commit=commit,
            continue_on_file_error=continue_on_file_error,
        )

    def upload(
        self,
        repo: str | UploadRequest,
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
        if isinstance(repo, UploadRequest):
            return api.upload(
                repo,
                branch=branch,
                files=files,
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
        return api.upload(
            self.config,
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

    async def upload_async(
        self,
        repo: str | UploadRequest,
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
        if isinstance(repo, UploadRequest):
            return await aio.upload_async(
                repo,
                branch=branch,
                files=files,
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
        return await aio.upload_async(
            self.config,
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

    def upload_directory(
        self,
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
        return api.upload_directory(
            self.config,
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

    async def upload_directory_async(
        self,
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
        return await aio.upload_directory_async(
            self.config,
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
