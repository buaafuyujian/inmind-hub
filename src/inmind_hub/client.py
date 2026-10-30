"""轻量客户端外观：复用配置，减少重复传参。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from . import aio, api
from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .downloader import DownloadedFile
from .progress import TransferHandle
from .providers import HubBackend, RepoBackend
from .requests import UploadMode
from .uploader import UploadOutcome


class Client:
    """保存 HubConfig 的同步/异步客户端；方法参数与包级函数一致。"""

    def __init__(self, config: HubConfig):
        self.config = config

    def download(
        self,
        repo: str,
        branch: str,
        directory: str | Path,
        paths: Iterable[str] | None = None,
        progress: TransferHandle | None = None,
        *,
        provider: RepoBackend | None = None,
    ) -> list[DownloadedFile]:
        return api.download(self.config, repo, branch, directory, paths, progress, provider=provider)

    async def download_async(
        self,
        repo: str,
        branch: str,
        directory: str | Path,
        paths: Iterable[str] | None = None,
        progress: TransferHandle | None = None,
        *,
        provider: RepoBackend | None = None,
    ) -> list[DownloadedFile]:
        return await aio.download_async(self.config, repo, branch, directory, paths, progress, provider=provider)

    def upload(
        self,
        repo: str,
        branch: str,
        files: Mapping[str, Path] | Iterable[tuple[str, Path]],
        *,
        message: str,
        author_name: str,
        author_email: str,
        mode: str | UploadMode = UploadMode.REPLACE,
        policy: GitattributesPolicy | None = None,
        gitattributes_content: bytes | None = None,
        committer: Committer | None = None,
        progress: TransferHandle | None = None,
        backend: HubBackend | None = None,
    ) -> UploadOutcome:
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
        )

    async def upload_async(
        self,
        repo: str,
        branch: str,
        files: Mapping[str, Path] | Iterable[tuple[str, Path]],
        *,
        message: str,
        author_name: str,
        author_email: str,
        mode: str | UploadMode = UploadMode.REPLACE,
        policy: GitattributesPolicy | None = None,
        gitattributes_content: bytes | None = None,
        committer: Committer | None = None,
        progress: TransferHandle | None = None,
        backend: HubBackend | None = None,
    ) -> UploadOutcome:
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
        mode: str | UploadMode = UploadMode.REPLACE,
        policy: GitattributesPolicy | None = None,
        gitattributes_content: bytes | None = None,
        committer: Committer | None = None,
        progress: TransferHandle | None = None,
        backend: HubBackend | None = None,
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
            committer=committer,
            progress=progress,
            backend=backend,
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
        mode: str | UploadMode = UploadMode.REPLACE,
        policy: GitattributesPolicy | None = None,
        gitattributes_content: bytes | None = None,
        committer: Committer | None = None,
        progress: TransferHandle | None = None,
        backend: HubBackend | None = None,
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
            committer=committer,
            progress=progress,
            backend=backend,
        )
