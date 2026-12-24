"""Git LFS pointer 解析与生成。

平移 Label Studio ``downloader.lfs_pointer``（下载侧，有界读取 + 严格格式 + 扩展拒绝）与
``lfs_client.pointer``（上传侧，空文件 pointer 即空文件）。
只实现普通 sha256 指针；LFS v1 扩展转换不能静默忽略。
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import TypedDict

from .errors import GiteaLfsInvalidPointer


class LfsPointer(TypedDict):
    """已完成严格格式校验的 LFS pointer。"""

    oid: str
    size: int


class LfsAction(TypedDict, total=False):
    """服务端原始 action 的键形状；字段值仍须逐项运行时校验。"""

    href: object
    header: object


LfsActionMap = dict[str, LfsAction]


POINTER_VERSION = 'version https://git-lfs.github.com/spec/v1'
_POINTER_PREFIX = POINTER_VERSION.encode('ascii')

# Git LFS v1 指针小于 1024 字节；多读 1 字节用于探测超长。
POINTER_MAX_SIZE = 1024
_READ_LIMIT = POINTER_MAX_SIZE + 1

_POINTER_RE = re.compile(
    rb'version https://git-lfs.github.com/spec/v1\r?\n'
    rb'oid sha256:([0-9a-f]{64})\r?\n'
    rb'size (0|[1-9][0-9]*)\r?\n?'
)

_OID_RE = re.compile(r'[0-9a-f]{64}')


def parse_pointer(head: bytes, *, path: str | None = None) -> LfsPointer | None:
    """解析文件头部字节。非 pointer 返回 None；损坏/超长/含扩展抛 GiteaLfsInvalidPointer。

    head 应为调用方有界读取的前 1025 字节（见 read_pointer）；传更长的字节串同样安全。
    """
    if not head.startswith(_POINTER_PREFIX):
        return None
    match = _POINTER_RE.fullmatch(head)
    if len(head) >= POINTER_MAX_SIZE or match is None:
        raise GiteaLfsInvalidPointer(path=path)
    return {'oid': match[1].decode('ascii'), 'size': int(match[2])}


async def read_pointer_document(
    file_path: str | Path, *, path: str | None = None
) -> tuple[LfsPointer | None, bytes | None]:
    """一次有界读取同时返回解析结果和已核验的 pointer 原文。"""

    def _read() -> tuple[LfsPointer | None, bytes | None]:
        with open(file_path, 'rb') as stream:
            head = stream.read(_READ_LIMIT)
        pointer = parse_pointer(head, path=path)
        return (pointer, head) if pointer is not None else (None, None)

    return await asyncio.to_thread(_read)


async def read_pointer(file_path: str | Path, *, path: str | None = None) -> LfsPointer | None:
    """有界读取本地文件头部并解析；不把大媒体文件载入内存。"""
    pointer, _ = await read_pointer_document(file_path, path=path)
    return pointer


def build_pointer(sha256: str, size: int) -> bytes:
    """生成 pointer 字节串。协议规定空文件的 pointer 就是空文件（即使命中 LFS 名单）。"""
    if not isinstance(sha256, str) or _OID_RE.fullmatch(sha256) is None:
        raise ValueError(f'sha256 必须是 64 位小写十六进制字符串，当前值: {sha256!r}')
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ValueError(f'size 必须是非负整数，当前值: {size!r}')
    if size == 0:
        return b''
    return f'{POINTER_VERSION}\noid sha256:{sha256}\nsize {size}\n'.encode('ascii')
