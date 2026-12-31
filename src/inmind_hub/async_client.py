"""带 Backend 生命周期的异步客户端，跨操作复用连接池。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from . import aio
from ._composition import create_backend
from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .downloader import DownloadResult
from .progress import TransferHandle
from .providers import HubBackend, RepoBackend
from .requests import DownloadRequest, UploadMode, UploadRequest
from .uploader import UploadOutcome


class AsyncClient:
    """复用一个异步 Backend；推荐通过 ``async with`` 管理生命周期。

    注入的 Backend 由调用方负责关闭；未注入时首次操作懒创建 GiteaBackend，
    并由本客户端关闭。包含独立配置的请求对象仍按原语义使用自己的 Backend。
    """

    def __init__(self, config: HubConfig, *, backend: HubBackend | None = None):
        self.config = config.resolve()
        self._backend = backend
        self._owns_backend = backend is None
        self._closed = False

    async def __aenter__(self) -> AsyncClient:
        self._ensure_open()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """关闭自有 Backend；重复调用安全，不关闭调用方注入的 Backend。"""
        if self._closed:
            return
        self._closed = True
        if self._owns_backend and self._backend is not None:
            close = getattr(self._backend, 'aclose', None)
            if callable(close):
                await close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError('AsyncClient 已关闭')

    def _get_backend(self) -> HubBackend:
        self._ensure_open()
        if self._backend is None:
            self._backend = create_backend(self.config)
        return self._backend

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
        self._ensure_open()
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
            provider=provider if provider is not None else self._get_backend(),
            commit=commit,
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
        self._ensure_open()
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
            backend=backend if backend is not None else self._get_backend(),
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
        self._ensure_open()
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
            backend=backend if backend is not None else self._get_backend(),
            continue_on_file_error=continue_on_file_error,
        )
