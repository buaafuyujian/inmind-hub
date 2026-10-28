"""公开 API 的请求对象：长参数列表的演进容器（与 requests HTTP 库无关）。

upload / download 各有 10+ 个参数。位置参数列表在大项目里演进痛苦
（新增可选项即破签名）；请求对象把参数收敛为具名字段，今后新增可选
项只需加带默认值的字段，公开面保持稳定。风格与 committer/base.py 的
CommitRequest 一致。

两种调用形态等价：

    inmind_hub.download(config, "owner/repo", commit, dest)            # 位置参数（原样保留）
    inmind_hub.download(inmind_hub.DownloadRequest(config=..., ...))   # 请求对象

传请求对象时不得再传其他参数（TypeError）。coerce_* 是门面内部的归一化
入口：把两种调用形态折叠成唯一请求对象，下游实现只面对请求对象。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .progress import TransferHandle
from .providers import FileEntry, HubBackend, RepoProvider


@dataclass(frozen=True)
class DownloadRequest:
    """download / download_async 的完整参数集（字段与原位置参数一一对应）。"""

    config: HubConfig
    repo: str
    commit: str
    directory: str | Path
    files: Iterable[FileEntry] | None = None
    progress: TransferHandle | None = None
    provider: RepoProvider | None = None


@dataclass(frozen=True)
class UploadRequest:
    """upload / upload_async 的完整参数集（字段与原位置参数一一对应）。"""

    config: HubConfig
    repo: str
    branch: str
    message: str
    author_name: str
    author_email: str
    files: Mapping[str, Path] | Iterable[tuple[str, Path]]
    policy: GitattributesPolicy = GitattributesPolicy.AUTO
    gitattributes_content: bytes | None = None
    committer: Committer | None = None
    progress: TransferHandle | None = None
    backend: HubBackend | None = None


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
    commit: str | None,
    directory: str | Path | None,
    files: Iterable[FileEntry] | None,
    progress: TransferHandle | None,
    provider: RepoProvider | None,
) -> DownloadRequest:
    """把 download 的两种调用形态归一化为 DownloadRequest。"""
    if isinstance(config, DownloadRequest):
        _reject_extras(
            'DownloadRequest',
            {
                'repo': repo,
                'commit': commit,
                'directory': directory,
                'files': files,
                'progress': progress,
                'provider': provider,
            },
        )
        return config
    _require('download', {'repo': repo, 'commit': commit, 'directory': directory})
    assert repo is not None and commit is not None and directory is not None  # _require 已保证
    return DownloadRequest(
        config=config, repo=repo, commit=commit, directory=directory, files=files, progress=progress, provider=provider
    )


def coerce_upload_request(
    config: HubConfig | UploadRequest,
    repo: str | None,
    branch: str | None,
    message: str | None,
    author_name: str | None,
    author_email: str | None,
    files: Mapping[str, Path] | Iterable[tuple[str, Path]] | None,
    *,
    policy: GitattributesPolicy | None,
    gitattributes_content: bytes | None,
    committer: Committer | None,
    progress: TransferHandle | None,
    backend: HubBackend | None = None,
) -> UploadRequest:
    """把 upload 的两种调用形态归一化为 UploadRequest。

    签名中 policy 默认为 None 哨兵（"未传"），以便请求对象形态下能检出
    重复传参；位置参数形态下 None 回落 GitattributesPolicy.AUTO，行为与
    原默认值一致。
    """
    if isinstance(config, UploadRequest):
        _reject_extras(
            'UploadRequest',
            {
                'repo': repo,
                'branch': branch,
                'message': message,
                'author_name': author_name,
                'author_email': author_email,
                'files': files,
                'policy': policy,
                'gitattributes_content': gitattributes_content,
                'committer': committer,
                'progress': progress,
                'backend': backend,
            },
        )
        return config
    _require(
        'upload',
        {
            'repo': repo,
            'branch': branch,
            'message': message,
            'author_name': author_name,
            'author_email': author_email,
            'files': files,
        },
    )
    assert (
        repo is not None
        and branch is not None
        and message is not None
        and author_name is not None
        and author_email is not None
        and files is not None
    )  # _require 已保证
    return UploadRequest(
        config=config,
        repo=repo,
        branch=branch,
        message=message,
        author_name=author_name,
        author_email=author_email,
        files=files,
        policy=policy if policy is not None else GitattributesPolicy.AUTO,
        gitattributes_content=gitattributes_content,
        committer=committer,
        progress=progress,
        backend=backend,
    )
