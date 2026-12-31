"""公开 API 请求对象及参数归一化。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .paths import valid_commit
from .progress import TransferHandle
from .providers import HubBackend, RepoBackend


class UploadMode(str, Enum):
    """上传模式；字符串枚举同时支持与字面量比较和序列化。"""

    COMMIT = 'commit'  # 上传清单作为完整新树，保留已有版本历史
    OVERLAY = 'overlay'  # 只新增或覆盖清单中的路径，保留其他远端文件与历史
    ORPHAN = 'orphan'  # 上传清单作为完整新树和无父新根，不保留已有版本历史


def _parse_upload_mode(mode: str | UploadMode | None) -> UploadMode:
    if mode is None:
        return UploadMode.COMMIT
    try:
        return UploadMode(mode)
    except (TypeError, ValueError):
        raise ValueError(f'不支持的上传模式: {mode!r}；支持 mode="commit"、"overlay" 或 "orphan"') from None


@dataclass(frozen=True)
class DownloadRequest:
    """download / download_async 的完整参数集。"""

    config: HubConfig
    repo: str
    branch: str | None = None
    directory: str | Path | None = None
    paths: Iterable[str] | None = None
    progress: TransferHandle | None = None
    provider: RepoBackend | None = None
    commit: str | None = None
    continue_on_file_error: bool = False


@dataclass(frozen=True)
class UploadRequest:
    """upload / upload_async 的完整参数集。"""

    config: HubConfig
    repo: str
    branch: str
    files: Mapping[str, Path] | Iterable[tuple[str, Path]]
    message: str
    author_name: str
    author_email: str
    mode: str | UploadMode = UploadMode.COMMIT
    policy: GitattributesPolicy = GitattributesPolicy.AUTO
    gitattributes_content: bytes | None = None
    committer: Committer | None = None
    progress: TransferHandle | None = None
    backend: HubBackend | None = None
    continue_on_file_error: bool = False


def _require_bool_flag(value: object) -> bool:
    if type(value) is not bool:
        raise TypeError('continue_on_file_error 必须是 bool')
    return value


def _reject_extras(kind: str, extras: dict[str, object]) -> None:
    present = [name for name, value in extras.items() if value is not None]
    if present:
        raise TypeError(f'传入 {kind} 对象时不得再传其他参数: {", ".join(present)}')


def _require(kind: str, required: dict[str, object]) -> None:
    missing = [name for name, value in required.items() if value is None]
    if missing:
        raise TypeError(f'{kind} 缺少必填参数: {", ".join(missing)}')


def coerce_download_request(
    config: HubConfig | DownloadRequest,
    repo: str | None,
    branch: str | None = None,
    directory: str | Path | None = None,
    paths: Iterable[str] | None = None,
    progress: TransferHandle | None = None,
    provider: RepoBackend | None = None,
    commit: str | None = None,
    continue_on_file_error: bool = False,
) -> DownloadRequest:
    """把下载的两种调用形态归一化为请求对象。"""
    if isinstance(config, DownloadRequest):
        _reject_extras(
            'DownloadRequest',
            {
                'repo': repo,
                'branch': branch,
                'directory': directory,
                'paths': paths,
                'progress': progress,
                'provider': provider,
                'commit': commit,
                'continue_on_file_error': True if continue_on_file_error else None,
            },
        )
        _require_bool_flag(config.continue_on_file_error)
        request = config
    else:
        _require('download', {'repo': repo, 'directory': directory})
        assert repo is not None and directory is not None
        flag = _require_bool_flag(continue_on_file_error)
        request = DownloadRequest(
            config=config,
            repo=repo,
            branch=branch,
            directory=directory,
            paths=paths,
            progress=progress,
            provider=provider,
            commit=commit,
            continue_on_file_error=flag,
        )
    if request.branch is not None and request.commit is not None:
        raise ValueError('branch 与 commit 只能指定一个')
    if request.commit is not None:
        if not valid_commit(request.commit):
            raise ValueError('commit 必须是完整的 40 位或 64 位十六进制 Git 提交哈希')
        request = replace(request, commit=request.commit.lower())
    return request


def coerce_upload_request(
    config: HubConfig | UploadRequest,
    repo: str | None,
    branch: str | None,
    files: Mapping[str, Path] | Iterable[tuple[str, Path]] | None,
    message: str | None,
    author_name: str | None,
    author_email: str | None,
    mode: str | UploadMode | None,
    *,
    policy: GitattributesPolicy | None,
    gitattributes_content: bytes | None,
    committer: Committer | None,
    progress: TransferHandle | None,
    backend: HubBackend | None = None,
    continue_on_file_error: bool = False,
) -> UploadRequest:
    """把上传的两种调用形态归一化，并显式校验上传模式。"""
    if isinstance(config, UploadRequest):
        _reject_extras(
            'UploadRequest',
            {
                'repo': repo,
                'branch': branch,
                'files': files,
                'message': message,
                'author_name': author_name,
                'author_email': author_email,
                'mode': mode,
                'policy': policy,
                'gitattributes_content': gitattributes_content,
                'committer': committer,
                'progress': progress,
                'backend': backend,
                'continue_on_file_error': True if continue_on_file_error else None,
            },
        )
        _parse_upload_mode(config.mode)
        _require_bool_flag(config.continue_on_file_error)
        return config
    _require(
        'upload',
        {
            'repo': repo,
            'branch': branch,
            'files': files,
            'message': message,
            'author_name': author_name,
            'author_email': author_email,
        },
    )
    resolved_mode = _parse_upload_mode(mode)
    flag = _require_bool_flag(continue_on_file_error)
    assert (
        repo is not None
        and branch is not None
        and files is not None
        and message is not None
        and author_name is not None
        and author_email is not None
    )
    return UploadRequest(
        config=config,
        repo=repo,
        branch=branch,
        files=files,
        message=message,
        author_name=author_name,
        author_email=author_email,
        mode=resolved_mode,
        policy=policy if policy is not None else GitattributesPolicy.AUTO,
        gitattributes_content=gitattributes_content,
        committer=committer,
        progress=progress,
        backend=backend,
        continue_on_file_error=flag,
    )
