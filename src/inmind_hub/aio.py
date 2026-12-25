"""异步公开门面：分支下载、替换/合并上传和目录上传。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, cast

from ._composition import create_backend
from .committer import CommitMode, Committer, GitattributesPolicy
from .config import HubConfig
from .directory import collect_directory_files
from .downloader import DownloadedFile, Downloader
from .downloader.policy import ExactSyncPolicy, IncrementalSyncPolicy
from .errors import BranchNotFound, RepositoryFileNotFound
from .paths import valid_relative_path
from .progress import TransferHandle
from .providers import FileEntry, HubBackend, RepoBackend, RepoProvider
from .requests import (
    DownloadRequest,
    UploadMode,
    UploadRequest,
    coerce_download_request,
    coerce_upload_request,
)
from .uploader import UploadOutcome, upload_files

if TYPE_CHECKING:
    from .providers.gitea.backend import GiteaBackend


async def _resolve_branch(provider: RepoProvider, repo: str, branch: str) -> str:
    """把分支固定为当前 HEAD，保证一次下载使用同一个仓库快照。"""
    get_branch = getattr(provider, 'get_branch', None)
    if callable(get_branch):
        return (await get_branch(repo, branch)).commit
    # 兼容尚未实现单分支查询的旧自定义 Provider。
    branches = await provider.list_branches(repo)
    for candidate in branches:
        if candidate.name == branch:
            return candidate.commit
    raise BranchNotFound(path=branch)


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


async def _entries_for_paths(provider: RepoProvider, repo: str, commit: str, paths: Iterable[str]) -> list[FileEntry]:
    """按父目录缓存元数据查询，把用户路径转换为下载器条目。"""
    selected: list[FileEntry] = []
    cache: dict[str, list[FileEntry]] = {}
    seen: set[str] = set()
    for path in paths:
        if not isinstance(path, str) or not valid_relative_path(path):
            raise ValueError(f'无效的仓库相对路径: {path!r}')
        if path in seen:
            continue
        seen.add(path)
        parent = path.rpartition('/')[0]
        if parent not in cache:
            cache[parent] = await provider.list_files(repo, commit, parent)
        entry = next((item for item in cache[parent] if item.path == path and not item.is_directory), None)
        if entry is None:
            raise RepositoryFileNotFound(path=path)
        selected.append(entry)
    return selected


async def download_async(
    config: HubConfig | DownloadRequest,
    repo: str | None = None,
    branch: str | None = None,
    directory: str | Path | None = None,
    paths: Iterable[str] | None = None,
    progress: TransferHandle | None = None,
    *,
    provider: RepoBackend | None = None,
) -> list[DownloadedFile]:
    """下载分支当前文件树；paths 可只选择部分仓库相对路径。"""
    request = coerce_download_request(config, repo, branch, directory, paths, progress, provider)
    cfg = request.config.resolve()
    provider = request.provider
    owned: GiteaBackend | None = None
    if provider is None:
        owned = create_backend(cfg)
        provider = owned
    try:
        commit = await _resolve_branch(provider, request.repo, request.branch)
        if request.paths is None:
            entries = await _walk_files(provider, request.repo, commit)
        else:
            entries = await _entries_for_paths(provider, request.repo, commit, request.paths)
        policy = ExactSyncPolicy() if request.paths is None else IncrementalSyncPolicy()
        async with Downloader(
            cfg,
            provider,
            request.repo,
            commit,
            request.directory,
            progress=request.progress,
        ) as downloader:
            return await policy.run(downloader, entries)
    finally:
        if owned is not None:
            await owned.aclose()


async def upload_async(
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
) -> UploadOutcome:
    """上传文件映射；replace 整树替换，merge 保留未冲突旧文件。"""
    request = coerce_upload_request(
        config,
        repo,
        branch,
        files,
        message,
        author_name,
        author_email,
        mode,
        policy=policy,
        gitattributes_content=gitattributes_content,
        committer=committer,
        progress=progress,
        backend=backend,
    )
    return await upload_files(
        request.config,
        request.repo,
        request.branch,
        request.message,
        request.author_name,
        request.author_email,
        request.files,
        policy=request.policy,
        gitattributes_content=request.gitattributes_content,
        committer=request.committer,
        mode=cast(CommitMode, request.mode),
        progress=request.progress,
        backend=request.backend,
    )


async def upload_directory_async(
    config: HubConfig,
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
    gitignore_content: str | bytes | None = None,
    committer: Committer | None = None,
    progress: TransferHandle | None = None,
    backend: HubBackend | None = None,
) -> UploadOutcome:
    """递归上传目录，文件名按相对 directory 的 POSIX 路径写入仓库。"""
    return await upload_async(
        config,
        repo,
        branch,
        collect_directory_files(directory, gitignore_content=gitignore_content),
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
