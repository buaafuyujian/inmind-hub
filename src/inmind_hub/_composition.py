"""私有组合根：集中默认 Backend / Committer / RepoApi 的装配与内置实现判断。

仅供包内调用；不是公开导入路径，不保证跨版本兼容。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .config import HubConfig
from .providers.gitea import GiteaBackend, GiteaCommitBackend

if TYPE_CHECKING:
    from .committer.base import Committer, RepoApi
    from .providers.base import HubBackend


def create_backend(config: HubConfig) -> GiteaBackend:
    """创建默认完整后端；调用方负责关闭返回的实例。"""
    return GiteaBackend(config)


def create_default_repo_api(config: HubConfig) -> RepoApi:
    """为内置提交器创建默认仓库快照/提交核对 API。"""
    return GiteaCommitBackend(config)


def create_committer(config: HubConfig, *, backend: HubBackend) -> Committer:
    """创建默认内置提交器，并显式注入同一次上传使用的后端。"""
    from .committer.dulwich_git import DulwichCommitter

    return DulwichCommitter(config, api=backend, transport_factory=backend.git_transport)


def is_builtin_committer(committer: Committer) -> bool:
    """是否为内置 DulwichCommitter（保留其对 merge/verify/延迟读盘的能力边界）。"""
    from .committer.dulwich_git import DulwichCommitter

    return isinstance(committer, DulwichCommitter)
