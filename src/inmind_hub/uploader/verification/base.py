"""远端核验的内部数据模型与抽象契约。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class ExpectedFile:
    """一个期望对象：仓库路径与构树时冻结的 Git blob 身份。"""

    path: str
    git_blob_sha: str


@dataclass(frozen=True)
class ExpectedLfsObject:
    """本次上传清单引用的 LFS 实体；OID 已去重，大小来自 pointer。"""

    oid: str
    size: int


@dataclass(frozen=True)
class VerificationContext:
    """一次核验的不可变上下文；不包含凭证、签名 URL 或本地路径。"""

    repo: str
    branch: str
    candidate_commit: str
    expected_tree: tuple[ExpectedFile, ...]
    expected_files: tuple[ExpectedFile, ...]
    lfs_objects: tuple[ExpectedLfsObject, ...] = ()


class RemoteVerifier(ABC):
    """核验本次候选提交的抽象策略；具体等级只决定核验深度。"""

    @abstractmethod
    async def verify(self, context: VerificationContext) -> None:
        """成功正常返回；失败抛既有领域异常，不能静默当作成功。"""
        ...
