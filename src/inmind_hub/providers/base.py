"""RepoProvider 接口：唯一随宿主变化的部分（docs/05 可移植性设计）。

三个适配点：分支列表、单目录文件树、单文件下载 URL 组装。
其余传输层（下载、LFS、git 提交）只讲标准协议，不随宿主变化。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class BranchInfo:
    """分支名称与固定提交版本（完整 SHA），供调用方锁定目录快照。"""

    name: str
    commit: str


@dataclass(frozen=True)
class FileEntry:
    """单目录内的一项。

    SDK 不过滤扩展名（Label Studio 的 SUPPORTED_EXTENSIONS 由调用方注入过滤）。
    """

    name: str
    path: str  # 仓库相对路径
    is_directory: bool
    size: int | None = None  # 仅普通文件有值；目录为 None


@runtime_checkable
class RepoProvider(Protocol):
    """宿主适配器协议；M3 的 GitLabProvider 实现同一组方法。"""

    async def list_branches(self, repo: str) -> list[BranchInfo]:
        """读取全部分支（含分页），返回 name 与固定提交版本。"""
        ...

    async def list_files(self, repo: str, ref: str, path: str = '') -> list[FileEntry]:
        """按提交版本读取单个目录；path 为空表示根目录，结果不含后代目录中的文件。"""
        ...

    def file_download_url(self, repo: str, commit: str, path: str) -> tuple[str, dict[str, str]]:
        """组装单文件下载 URL 与请求头；调用方负责同源判定与凭证发送策略。"""
        ...
