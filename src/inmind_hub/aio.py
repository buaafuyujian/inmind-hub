"""异步公开门面：分支下载、替换/合并上传和目录上传。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, cast

from ._composition import create_backend
from .committer import CommitMode, Committer, GitattributesPolicy
from .config import HubConfig
from .directory import collect_directory_files
from .downloader import DownloadedFile, Downloader
from .downloader.policy import ExactSyncPolicy, IncrementalSyncPolicy
from .downloader.tree_cache import read_tree_cache, tree_cache_path, write_tree_cache
from .errors import BranchNotFound, CommitNotFound, InvalidProviderResponse, RepositoryFileNotFound
from .paths import valid_commit, valid_relative_path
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


async def _resolve_default_branch(provider: RepoProvider, repo: str) -> str:
    """只调用可选默认分支能力，不从分支列表猜测。"""
    get_default = getattr(provider, 'get_default_branch', None)
    if not callable(get_default):
        raise ValueError('当前 Provider 不支持读取默认分支，请显式指定 branch 或 commit')
    info = await get_default(repo)
    if not isinstance(getattr(info, 'commit', None), str) or not valid_commit(info.commit):
        raise InvalidProviderResponse()
    return info.commit


async def _ensure_commit_available(provider: RepoProvider, repo: str, commit: str) -> None:
    """按该仓库可读的树元数据确认完整提交存在，缺失统一映射 CommitNotFound。"""
    lookup = getattr(provider, 'get_commit', None)
    if callable(lookup):
        resolved = await lookup(repo, commit)
        if not isinstance(resolved, str) or not valid_commit(resolved) or resolved.lower() != commit:
            raise InvalidProviderResponse()
        return
    # 旧自定义 Provider 无提交查询能力时，以根树读取作为兼容探测。
    recursive = getattr(provider, 'list_files_recursive', None)
    try:
        if callable(recursive):
            listed = await recursive(repo, commit)
            if listed is not None:
                return
        await provider.list_files(repo, commit, '')
    except RepositoryFileNotFound:
        raise CommitNotFound(path=commit) from None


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


def _entries_from_tree(tree: Iterable[FileEntry], paths: Iterable[str]) -> list[FileEntry]:
    """从已缓存的完整文件树按请求顺序选路径；校验口径与远端逐目录查询一致。"""
    by_path = {entry.path: entry for entry in tree}
    selected: list[FileEntry] = []
    seen: set[str] = set()
    for path in paths:
        if not isinstance(path, str) or not valid_relative_path(path):
            raise ValueError(f'无效的仓库相对路径: {path!r}')
        if path in seen:
            continue
        seen.add(path)
        entry = by_path.get(path)
        if entry is None or entry.is_directory:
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
    commit: str | None = None,
) -> list[DownloadedFile]:
    """按提交、分支或默认分支下载固定版本；paths 可只选择部分仓库相对路径。"""
    request = coerce_download_request(config, repo, branch, directory, paths, progress, provider, commit)
    assert request.directory is not None
    cfg = request.config.resolve()
    provider = request.provider
    owned: GiteaBackend | None = None
    if provider is None:
        owned = create_backend(cfg)
        provider = owned
    try:
        if request.commit is not None:
            resolved_commit = request.commit
            await _ensure_commit_available(provider, request.repo, resolved_commit)
        elif request.branch is not None:
            resolved_commit = await _resolve_branch(provider, request.repo, request.branch)
        else:
            resolved_commit = await _resolve_default_branch(provider, request.repo)
        cache_file = (
            tree_cache_path(cfg.cache_dir, base_url=cfg.base_url or '', repo=request.repo, commit=resolved_commit)
            if cfg.cache_dir is not None
            else None
        )
        cached_tree = await asyncio.to_thread(read_tree_cache, cache_file) if cache_file is not None else None
        if request.paths is None:
            if cached_tree is not None:
                entries = list(cached_tree)
            else:
                entries = await _walk_files(provider, request.repo, resolved_commit)
                if cache_file is not None:
                    await asyncio.to_thread(write_tree_cache, cache_file, tuple(entries))
        else:
            if cached_tree is not None:
                entries = _entries_from_tree(cached_tree, request.paths)
            else:
                entries = await _entries_for_paths(provider, request.repo, resolved_commit, request.paths)
        policy = ExactSyncPolicy() if request.paths is None else IncrementalSyncPolicy()
        async with Downloader(
            cfg,
            provider,
            request.repo,
            resolved_commit,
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
    """上传文件映射；commit 发布完整新版本，overlay 局部叠加，orphan 丢弃旧历史。"""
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
    mode: str | UploadMode = UploadMode.COMMIT,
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
