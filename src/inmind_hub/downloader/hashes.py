"""下载侧共享的内容哈希构造，避免传输与缓存各自实现 Git blob 规则。"""

from __future__ import annotations

import hashlib


def new_git_blob_digest(size: int, git_sha: str) -> hashlib._Hash:
    """按预期 SHA 长度创建已写入 ``blob {size}\0`` 头部的哈希器。"""
    digest = hashlib.sha1() if len(git_sha) == 40 else hashlib.sha256()
    digest.update(f'blob {size}\0'.encode('ascii'))
    return digest
