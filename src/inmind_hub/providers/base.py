"""RepoProvider 接口：唯一随宿主变化的部分（docs/05 可移植性设计）。

元数据、LFS 端点与 Git 传输地址均由后端提供；上传快照协议在 committer.base 中定义。
其余传输层（下载、LFS、git 提交）只讲标准协议，不随宿主变化。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from ..committer.base import RepoSnapshot


@dataclass(frozen=True)
class BranchInfo:
    """分支名称与固定提交版本（完整 SHA），供调用方锁定目录快照。"""

    name: str
    commit: str


@dataclass(frozen=True)
class FileEntry:
    """单目录内的一项。

    SDK 不过滤扩展名（Label Studio 的 SUPPORTED_EXTENSIONS 由调用方注入过滤）。
    git_sha 为完整 Git blob 哈希；Provider 能提供时，下载器在落盘前校验内容。
    """

    name: str
    path: str  # 仓库相对路径
    is_directory: bool
    size: int | None = None  # 仅普通文件有值；目录为 None
    git_sha: str | None = None  # 兼容无法提供 Git blob 哈希的自定义 Provider


@runtime_checkable
class RepoProvider(Protocol):
    """宿主适配器协议；M3 的 GitLabProvider 实现同一组方法。"""

    async def get_branch(self, repo: str, branch: str) -> BranchInfo:
        """读取单个分支并固定提交版本，避免下载时枚举全部分支。"""
        ...

    async def list_branches(self, repo: str) -> list[BranchInfo]:
        """读取全部分支（含分页），返回 name 与固定提交版本。"""
        ...

    async def list_files(self, repo: str, ref: str, path: str = '') -> list[FileEntry]:
        """按提交版本读取单个目录；path 为空表示根目录，结果不含后代目录中的文件。"""
        ...

    def file_download_url(self, repo: str, commit: str, path: str) -> tuple[str, dict[str, str]]:
        """组装单文件下载 URL 与请求头；调用方负责同源判定与凭证发送策略。"""
        ...


@runtime_checkable
class TransportProvider(Protocol):
    """标准 Git/LFS 传输所需的后端端点与凭证工厂。"""

    def lfs_batch_url(self, repo: str) -> str:
        """返回指定仓库的 Git LFS Batch 端点。"""
        ...

    def lfs_auth_headers(self) -> dict[str, str]:
        """返回 LFS Batch 请求头；不得用于跨源对象传输。"""
        ...

    def git_transport(self, repo: str) -> tuple[Any, str]:
        """创建指定仓库的 Git smart HTTP 传输及仓库路径。"""
        ...


@runtime_checkable
class DefaultBranchProvider(Protocol):
    """可选：解析仓库默认分支并固定到其当前完整提交。"""

    async def get_default_branch(self, repo: str) -> BranchInfo:
        """返回默认分支名与固定提交；空仓库或无法确定时抛领域错误。"""
        ...


@runtime_checkable
class CommitLookupProvider(Protocol):
    """可选：校验完整提交并在不存在时抛 CommitNotFound。"""

    async def get_commit(self, repo: str, commit: str) -> str:
        """返回规范化完整提交 SHA；网络/权限等无法确认的错误不得伪装为不存在。"""
        ...


@runtime_checkable
class RepoBackend(RepoProvider, TransportProvider, Protocol):
    """下载方向完整后端；上传方向还需实现 RepoApi 与 CommitProbe。"""


@runtime_checkable
class HubBackend(RepoBackend, Protocol):
    """上传/下载完整后端组合，避免把各能力塞入单个巨型方法集。"""

    def snapshot(self, repo: str, branch: str) -> RepoSnapshot: ...

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool | None: ...

    async def commit_parent(self, repo: str, sha: str) -> str | None: ...


@runtime_checkable
class CommitGraphProvider(Protocol):
    """可选：从真实远端提交图判断候选是否已进入目标分支历史。"""

    async def commit_is_reachable(self, repo: str, branch: str, candidate: str) -> bool | None:
        """True=等于 HEAD 或其后代；False=完整图证明不可达；None=暂时无法判断。"""
        ...


@runtime_checkable
class GitObjectProvider(Protocol):
    """可选：按不可变提交读取远端真实 Git blob 字节。"""

    async def read_commit_blobs(self, repo: str, commit: str, paths: Sequence[str]) -> Mapping[str, bytes]:
        """返回存在的路径原文；缺失路径不放入映射，读取故障抛领域错误。"""
        ...


@runtime_checkable
class LfsObjectProvider(Protocol):
    """可选：重新从远端取回并校验一个 LFS 实体，不复用本地共享缓存。"""

    async def verify_lfs_object(self, repo: str, oid: str, size: int) -> None:
        """实体不存在、大小或 SHA-256 不符、网络失败时必须抛领域错误。"""
        ...
