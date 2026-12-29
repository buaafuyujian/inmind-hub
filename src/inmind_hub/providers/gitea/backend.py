"""Gitea 完整后端：组合元数据、提交核对与标准 Git/LFS 传输。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence

from ...committer.base import RemoteTreeEntry, RepoSnapshot
from ...config import HubConfig
from ...git_object_reader import DulwichRemoteGitReader
from .commit import GiteaCommitBackend
from .provider import GiteaProvider


class GiteaBackend(GiteaProvider):
    """实现上传/下载全部后端能力；协议传输仍由通用模块负责。"""

    def __init__(self, config: HubConfig):
        super().__init__(config)
        self._commits = GiteaCommitBackend(config)

    def snapshot(self, repo: str, branch: str) -> RepoSnapshot:
        return self._commits.snapshot(repo, branch)

    def remote_tree(self, repo: str, commit: str) -> tuple[RemoteTreeEntry, ...]:
        return self._commits.remote_tree(repo, commit)

    def remote_file(self, repo: str, commit: str, path: str) -> bytes | None:
        return self._commits.remote_file(repo, commit, path)

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool | None:
        return await self._commits.head_equals(repo, branch, sha)

    async def commit_parent(self, repo: str, sha: str) -> str | None:
        return await self._commits.commit_parent(repo, sha)

    async def commit_is_reachable(self, repo: str, branch: str, candidate: str) -> bool | None:
        return await asyncio.to_thread(self._commits.commit_is_reachable, repo, branch, candidate)

    async def read_commit_blobs(self, repo: str, commit: str, paths: Sequence[str]) -> Mapping[str, bytes]:
        reader = DulwichRemoteGitReader(self.git_transport)
        return await asyncio.to_thread(reader.read_commit_blobs, repo, commit, paths)

    async def verify_lfs_object(self, repo: str, oid: str, size: int) -> None:
        """按 LFS Batch 重新取回一个唯一 OID 到临时位置并做大小/SHA-256 校验。"""
        from ...uploader.verification.lfs_reader import LfsEntityChecker

        await LfsEntityChecker(self._config, self).verify_lfs_object(repo, oid, size)
