"""GitLab REST 适配器——占位骨架，后续对接时实现（C17 搁置决策）。

搁置原因：当前无 GitLab 对接需求，仅保留扩展点。`RepoProvider` Protocol
（base.py）即唯一随宿主变化的接口，本文件展示 GitLab 侧的实现落点。

后续对接要点（按 docs/05 映射表，参照 providers/gitea/ 子包范本）：
- API 前缀：``/api/v4/projects/{owner%2Frepo}``（项目 id 需整体 URL 编码，
  safe=""，因为 owner/repo 中的 "/" 是数据不是分隔符）；
- 分支列表：``GET /repository/branches``（keyset 分页 per_page=100，空页终止）；
- 文件树：``GET /repository/tree?ref=&path=``，注意响应**不带文件 size**，
  届时需回改 downloader 容忍 ``FileEntry.size=None``（跳过大小预校验，
  落盘按实际字节校验），并在 base.py docstring 记录原因；
- 单文件下载：``GET /repository/files/{path 全编码 safe=""}/raw?ref={sha}``；
- 认证头：``PRIVATE-TOKEN: <token>``（或 Bearer）；
- 错误码沿用现有 Gitea* 体系（语义复用，类名不动，注释说明）。
"""

from __future__ import annotations

from .base import BranchInfo, FileEntry


class GitLabProvider:
    """GitLab 宿主适配器占位：方法体抛 NotImplementedError，防止误用。

    实现时与 GiteaProvider 同构：字节下载由 downloader 独立负责，
    此处只查元数据；客户端一律来自 http.py 工厂。
    """

    async def get_branch(self, repo: str, branch: str) -> BranchInfo:
        """TODO(GitLab 对接): GET /api/v4/projects/:id/repository/branches/:branch。"""
        raise NotImplementedError('GitLabProvider 尚未实现（C17 搁置，见模块 docstring）')

    async def list_branches(self, repo: str) -> list[BranchInfo]:
        """TODO(GitLab 对接): GET /api/v4/projects/:id/repository/branches。"""
        raise NotImplementedError('GitLabProvider 尚未实现（C17 搁置，见模块 docstring）')

    async def list_files(self, repo: str, ref: str, path: str = '') -> list[FileEntry]:
        """TODO(GitLab 对接): GET /api/v4/projects/:id/repository/tree?ref=&path="""
        raise NotImplementedError('GitLabProvider 尚未实现（C17 搁置，见模块 docstring）')

    def file_download_url(self, repo: str, commit: str, path: str) -> tuple[str, dict[str, str]]:
        """TODO(GitLab 对接): repository/files/:path/raw?ref= 与 PRIVATE-TOKEN 头。"""
        raise NotImplementedError('GitLabProvider 尚未实现（C17 搁置，见模块 docstring）')
