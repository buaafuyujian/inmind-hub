"""按 LFS OID 复用已验证实体的本地共享缓存。"""

from __future__ import annotations

import re
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from ..errors import DownloadHashMismatch, LfsHashMismatch
from .cleanup import remove_local_path
from .directory_lock import async_file_lock
from .hashes import file_git_blob_sha
from .manifest import file_sha256
from .replacement import replace_downloaded

_OID_RE = re.compile(r'[0-9a-f]{64}')


class LfsCache:
    """内容寻址缓存；正式对象只由完整校验后的原子替换产生。"""

    def __init__(self, root: Path, lock_timeout: float, *, replace_retry_timeout: float = 0.0) -> None:
        self.root = root.expanduser().resolve()
        self.lock_timeout = lock_timeout
        self._replace_retry_timeout = replace_retry_timeout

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
            replace_downloaded(temporary, destination, retry_timeout=self._replace_retry_timeout)
        finally:
            remove_local_path(temporary)


_GIT_BLOB_SHA_RE = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')


class RegularFileCache:
    """普通 Git blob 的逐文件共享缓存；只使用 cache_dir/regular，不接触 LFS 命名空间。"""

    def __init__(
        self,
        root: Path,
        threshold: int,
        lock_timeout: float,
        *,
        replace_retry_timeout: float = 0.0,
    ) -> None:
        self.root = root.expanduser().resolve() / 'regular'
        self.threshold = threshold
        self.lock_timeout = lock_timeout
        self._replace_retry_timeout = replace_retry_timeout

    @staticmethod
    def _algorithm(git_sha: str) -> str:
        if not _GIT_BLOB_SHA_RE.fullmatch(git_sha):
            raise ValueError('普通文件缓存身份必须是 40 位或 64 位小写十六进制 Git blob SHA')
        return 'sha1' if len(git_sha) == 40 else 'sha256'

    def cacheable(self, size: int, git_sha: str | None) -> bool:
        return isinstance(git_sha, str) and bool(_GIT_BLOB_SHA_RE.fullmatch(git_sha)) and size > self.threshold

    def object_path(self, git_sha: str) -> Path:
        algorithm = self._algorithm(git_sha)
        return self.root / 'files' / algorithm / git_sha[:2] / git_sha

    def lock_path(self, git_sha: str) -> Path:
        algorithm = self._algorithm(git_sha)
        return self.root / 'locks' / algorithm / git_sha[:2] / f'{git_sha}.lock'

    @asynccontextmanager
    async def lock(self, git_sha: str) -> AsyncIterator[None]:
        async with async_file_lock(self.lock_path(git_sha), self.lock_timeout):
            yield

    def valid_object(self, git_sha: str, size: int) -> Path | None:
        path = self.object_path(git_sha)
        if not path.is_file():
            return None
        if path.stat().st_size != size or file_git_blob_sha(path, git_sha) != git_sha:
            remove_local_path(path)
            return None
        return path

    def copy_verified(self, source: Path, destination: Path, *, size: int, git_sha: str, path: str) -> None:
        """复制到目标同目录临时文件，复核大小和真实 Git blob 身份后原子替换。"""
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f'.{destination.name}.{uuid4().hex}.tmp')
        try:
            shutil.copyfile(source, temporary)
            if temporary.stat().st_size != size or file_git_blob_sha(temporary, git_sha) != git_sha:
                raise DownloadHashMismatch(path=path)
            replace_downloaded(temporary, destination, retry_timeout=self._replace_retry_timeout)
        finally:
            remove_local_path(temporary)
