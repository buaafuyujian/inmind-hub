"""按 LFS OID 复用已验证实体的本地共享缓存。"""

from __future__ import annotations

import re
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from ..errors import LfsHashMismatch
from .cleanup import remove_local_path
from .directory_lock import async_file_lock
from .manifest import file_sha256

_OID_RE = re.compile(r'[0-9a-f]{64}')


class LfsCache:
    """内容寻址缓存；正式对象只由完整校验后的原子替换产生。"""

    def __init__(self, root: Path, lock_timeout: float) -> None:
        self.root = root.expanduser().resolve()
        self.lock_timeout = lock_timeout

    @staticmethod
    def _validate_oid(oid: str) -> None:
        if not _OID_RE.fullmatch(oid):
            raise ValueError('LFS 缓存 OID 必须是 64 位小写十六进制')

    def object_path(self, oid: str) -> Path:
        self._validate_oid(oid)
        return self.root / 'objects' / oid[:2] / oid

    def lock_path(self, oid: str) -> Path:
        self._validate_oid(oid)
        return self.root / 'locks' / oid[:2] / f'{oid}.lock'

    @asynccontextmanager
    async def lock(self, oid: str) -> AsyncIterator[None]:
        """同一 OID 跨进程互斥；锁等待复用下载锁超时。"""
        async with async_file_lock(self.lock_path(oid), self.lock_timeout):
            yield

    def valid_object(self, oid: str, size: int) -> Path | None:
        """返回通过大小和 SHA-256 复核的对象；损坏对象删除后由调用方重下。"""
        path = self.object_path(oid)
        if not path.is_file():
            return None
        if path.stat().st_size != size or file_sha256(path) != oid:
            remove_local_path(path)
            return None
        return path

    def copy_verified(self, source: Path, destination: Path, *, size: int, oid: str, path: str) -> None:
        """复制到目标临时文件，复核后原子替换，不与缓存共享可变 inode。"""
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f'.{destination.name}.{uuid4().hex}.tmp')
        try:
            shutil.copyfile(source, temporary)
            if temporary.stat().st_size != size or file_sha256(temporary) != oid:
                raise LfsHashMismatch('缓存复制后的文件校验失败', path=path)
            temporary.replace(destination)
        finally:
            remove_local_path(temporary)
