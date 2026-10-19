"""路径与提交哈希校验：所有进入请求 URL 的外部参数先在此校验。

provider / downloader / committer 共用，防止外部传入的路径改变固定的 Gitea 请求地址。
平移 Label Studio gitea_client.valid_relative_path / valid_commit。
"""

from __future__ import annotations

import re

_COMMIT_RE = re.compile(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})')


def valid_relative_path(value: object) -> bool:
    """逻辑相对路径：非空、无首尾空白、无控制字符、无反斜杠、各段不为 '' / '.' / '..'。"""
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and not any(ord(char) < 32 or ord(char) == 127 or char == '\\' for char in value)
        and all(part not in ('', '.', '..') for part in value.split('/'))
    )


def valid_commit(value: object) -> bool:
    """完整提交哈希（SHA-1 40 位或 SHA-256 64 位）；只查格式，不验证提交是否存在。"""
    return isinstance(value, str) and _COMMIT_RE.fullmatch(value) is not None
