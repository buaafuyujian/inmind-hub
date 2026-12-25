"""GitLab 完整后端骨架：组合未实现的 Provider 与提交核对占位。"""

from __future__ import annotations

from ...committer.base import RemoteTreeEntry, RepoSnapshot
from .commit import GitLabCommitBackend
from .provider import GitLabProvider


class GitLabBackend(GitLabProvider):
    """GitLab 后端骨架；只转发到占位对象，所有调用最终抛 NotImplementedError。"""

    def __init__(self) -> None:
        self._commits = GitLabCommitBackend()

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
