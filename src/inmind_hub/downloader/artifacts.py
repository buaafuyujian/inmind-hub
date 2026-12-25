"""下载产物与传输请求：连接传输层和落地策略的不可变数据对象。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..providers.base import FileEntry
from .manifest import ManifestEntry


@dataclass(frozen=True)
class DownloadedFile:
    """单个下载产物；local 为目录树中的本地路径，path 为仓库相对路径。"""

    path: str
    local: Path
    size: int


@dataclass(frozen=True)
class FetchRequest:
    """把一个远端条目下载到明确指定的本地写入位置。"""

    entry: FileEntry
    destination: Path


@dataclass(frozen=True)
class VerifiedArtifact:
    """已下载并通过内容校验的产物，尚未由策略决定是否发布。"""

    path: str
    destination: Path
    size: int
    record: ManifestEntry
