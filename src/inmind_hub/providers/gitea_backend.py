"""Gitea 完整后端：组合元数据、提交核对与标准 Git/LFS 传输。"""

from __future__ import annotations

from ..committer.base import RepoSnapshot
from ..config import HubConfig
from .gitea import GiteaProvider
from .gitea_commit import GiteaCommitBackend


class GiteaBackend(GiteaProvider):
    """实现上传/下载全部后端能力；协议传输仍由通用模块负责。"""

    def __init__(self, config: HubConfig):
        super().__init__(config)
        self._commits = GiteaCommitBackend(config)

    def snapshot(self, repo: str, branch: str) -> RepoSnapshot:
        return self._commits.snapshot(repo, branch)

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool | None:
        return await self._commits.head_equals(repo, branch, sha)

    async def commit_parent(self, repo: str, sha: str) -> str | None:
        return await self._commits.commit_parent(repo, sha)
