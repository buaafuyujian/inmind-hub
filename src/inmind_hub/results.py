"""公开传输结果类型：单个文件失败的数据化记录。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FileFailure:
    """单个仓库文件的最终失败；error 为原始异常对象，保留其错误码与因果。"""

    path: str
    error: Exception
