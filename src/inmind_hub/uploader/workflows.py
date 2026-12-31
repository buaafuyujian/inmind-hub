"""上传工作流的策略接口与默认实现。

两种工作流共享公开入口、扫描和提交原语，但发布调度不同：

- ``SingleCommitUpload`` 保持 A 原有的一次完整提交；
- ``BatchedUpload``（见 ``batched.py``）在显式开启 HF 风格优化时逐批提交到目标分支。

选择只在 ``orchestrate.upload_files`` 边界发生一次，业务流程内部不以布尔开关分叉。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from ..committer import CommitMode, Committer, GitattributesPolicy
from ..config import HubConfig
from ..progress import TransferHandle
from ..providers import HubBackend
from .orchestrate import CommitProbe, UploadOutcome


@dataclass(frozen=True)
class UploadInvocation:
    """一次已解析、已装配后端的上传调用；只保存本次调用参数。"""

    config: HubConfig
    repo: str
    branch: str
    message: str
    author_name: str
    author_email: str
    files: Mapping[str, Path] | Iterable[tuple[str, Path]]
    policy: GitattributesPolicy
    gitattributes_content: bytes | None
    committer: Committer
    probe: CommitProbe | None
    progress: TransferHandle | None
    backend: HubBackend
    mode: CommitMode
    continue_on_file_error: bool = False


class UploadWorkflow(ABC):
    """上传策略：接收完整调用，返回包含最终提交的统一结果。"""

    def __init__(self, invocation: UploadInvocation):
        self.invocation = invocation

    @abstractmethod
    async def run(self) -> UploadOutcome:
        """执行本次上传并汇总结果。"""


class SingleCommitUpload(UploadWorkflow):
    """默认工作流：扫描全部文件、上传全部 LFS 实体后发布一次完整提交。"""

    async def run(self) -> UploadOutcome:
        from .orchestrate import _upload_files_impl

        request = self.invocation
        return await _upload_files_impl(
            request.config,
            request.repo,
            request.branch,
            request.message,
            request.author_name,
            request.author_email,
            request.files,
            policy=request.policy,
            gitattributes_content=request.gitattributes_content,
            committer=request.committer,
            probe=request.probe,
            progress=request.progress,
            backend=request.backend,
            mode=request.mode,
            continue_on_file_error=request.continue_on_file_error,
        )
