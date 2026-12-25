"""GitLab REST 适配器占位骨架（C17 搁置，不提供实现）。

未来对接要点（按 docs/05 映射表，参照 providers/gitea/ 子包范本）：
- API 前缀：``/api/v4/projects/{owner%2Frepo}``（项目 id 需整体 URL 编码，
  safe=""，因为 owner/repo 中的 "/" 是数据不是分隔符）；
- 分支列表：``GET /repository/branches``（keyset 分页 per_page=100，空页终止）；
- 文件树：``GET /repository/tree?ref=&path=``，注意响应**不带文件 size**；
- 单文件下载：``GET /repository/files/{path 全编码 safe=""}/raw?ref={sha}``；
- 认证头：``PRIVATE-TOKEN: <token>``（或 Bearer）。

当前类仅占位：实例化不访问网络/配置，调用任何方法直接抛 NotImplementedError。
"""

from __future__ import annotations

from typing import Any

from ..base import BranchInfo, FileEntry

_NOT_IMPLEMENTED = 'GitLabProvider 尚未实现（C17 搁置，见模块 docstring）'


class GitLabProvider:
    """GitLab 宿主适配器骨架：未实现任何下载元数据或传输能力。"""

    async def get_branch(self, repo: str, branch: str) -> BranchInfo:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    async def list_branches(self, repo: str) -> list[BranchInfo]:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    async def list_files(self, repo: str, ref: str, path: str = '') -> list[FileEntry]:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def file_download_url(self, repo: str, commit: str, path: str) -> tuple[str, dict[str, str]]:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def lfs_batch_url(self, repo: str) -> str:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def lfs_auth_headers(self) -> dict[str, str]:
        raise NotImplementedError(_NOT_IMPLEMENTED)

    def git_transport(self, repo: str) -> tuple[Any, str]:
        raise NotImplementedError(_NOT_IMPLEMENTED)
