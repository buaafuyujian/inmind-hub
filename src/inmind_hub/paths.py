"""路径、分支和提交哈希校验：所有进入请求 URL 的外部参数先在此校验。

provider / downloader / uploader / committer 共用，防止外部传入的路径改变固定的 Gitea 请求地址。
平移 Label Studio gitea_client.valid_relative_path / valid_commit。
"""

from __future__ import annotations

import re

_COMMIT_RE = re.compile(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})')
_BRANCH_FORBIDDEN_CHARS = re.compile(r'[\x00-\x20\x7f~^:?*\[\\]')


def valid_relative_path(value: object) -> bool:
    """逻辑相对路径：非空、无首尾空白、无控制字符、无反斜杠、各段不为 '' / '.' / '..'。"""
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and not any(ord(char) < 32 or ord(char) == 127 or char == '\\' for char in value)
        and all(part not in ('', '.', '..') for part in value.split('/'))
    )


# git check-ref-format 的分支规则（SDK 不依赖 git 可执行文件）：
# 拒绝空/前导减号/refs/ 前缀/双点/控制字符/空白/通配符，以及以斜杠、点或 .lock 结尾；
# 路径段不能以点开头，单独的 @ 也不可作为分支名。
def valid_branch_name(branch: object) -> bool:
    """校验分支名（对齐 git check-ref-format，不依赖 git 可执行文件）。"""
    return (
        isinstance(branch, str)
        and bool(branch)
        and branch != '@'
        and not branch.startswith(('-', 'refs/'))
        and not branch.endswith(('/', '.'))
        and all(part and not part.startswith('.') and not part.endswith('.lock') for part in branch.split('/'))
        and '..' not in branch
        and '//' not in branch
        and '@{' not in branch
        and _BRANCH_FORBIDDEN_CHARS.search(branch) is None
    )


def valid_commit(value: object) -> bool:
    """完整提交哈希（SHA-1 40 位或 SHA-256 64 位）；只查格式，不验证提交是否存在。"""
    return isinstance(value, str) and _COMMIT_RE.fullmatch(value) is not None
