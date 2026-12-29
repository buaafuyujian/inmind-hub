"""下载侧共享的内容哈希构造，避免传输与缓存各自实现 Git blob 规则。"""

from __future__ import annotations

import hashlib
from pathlib import Path


def new_git_blob_digest(size: int, git_sha: str) -> hashlib._Hash:
    """按预期 SHA 长度创建已写入 ``blob {size}\0`` 头部的哈希器。"""
    digest = hashlib.sha1() if len(git_sha) == 40 else hashlib.sha256()
    digest.update(f'blob {size}\0'.encode('ascii'))
    return digest


def file_git_blob_sha(path: Path, expected_sha: str) -> str:
    """流式计算文件真实字节的 Git blob 身份，用于共享普通文件缓存复核。"""
    digest = new_git_blob_digest(path.stat().st_size, expected_sha)
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()
