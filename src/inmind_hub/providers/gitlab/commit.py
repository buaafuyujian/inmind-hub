"""GitLab 仓库快照与提交结果核对后端骨架（C17 搁置）。"""

from __future__ import annotations

from ...committer.base import RemoteTreeEntry, RepoSnapshot

_NOT_IMPLEMENTED = 'GitLabCommitBackend 尚未实现（C17 搁置，见模块 docstring）'


class GitLabCommitBackend:
    """GitLab 提交后端占位：不访问网络/文件，所有协议方法直接拒绝。"""

    def snapshot(self, repo: str, branch: str) -> RepoSnapshot:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def remote_tree(self, repo: str, commit: str) -> tuple[RemoteTreeEntry, ...]:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def remote_file(self, repo: str, commit: str, path: str) -> bytes | None:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool | None:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    async def commit_parent(self, repo: str, sha: str) -> str | None:
        raise NotImplementedError(_NOT_IMPLEMENTED)
