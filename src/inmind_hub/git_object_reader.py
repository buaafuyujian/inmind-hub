"""只读的真实远端 Git 对象读取（Dulwich，不调用系统 Git）。

读取器按不可变提交浅取一棵提交树，仅返回调用方点名的常规文件 blob 原文，
用于上传后核验；不写工作区、不落盘到用户目录、不调用系统 Git。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

import urllib3.exceptions
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import MemoryRepo

from .errors import RepositoryError
from .paths import valid_commit, valid_relative_path

_REGULAR_MODES = frozenset((0o100644, 0o100755))


class DulwichRemoteGitReader:
    """通过后端提供的 Git smart HTTP transport 读取真实对象。"""

    def __init__(self, transport_factory: Callable[[str], tuple[Any, str]]):
        self._transport_factory = transport_factory

    def read_commit_blobs(self, repo: str, commit: str, paths: Sequence[str]) -> dict[str, bytes]:
        if not valid_commit(commit) or any(not valid_relative_path(path) for path in paths):
            raise ValueError('远端对象读取参数无效')
        target = MemoryRepo()
        client, remote_path = self._transport_factory(repo)
        wanted = commit.encode('ascii')

        def determine_wants(_refs: dict[bytes, bytes], depth: int | None = None) -> list[bytes]:
            del depth
            return [wanted]

        try:
            client.fetch(remote_path.encode('ascii'), target, determine_wants=determine_wants, depth=1)
            return _read_blobs(target.object_store, wanted, paths)
        except (OSError, TimeoutError, urllib3.exceptions.HTTPError, KeyError, TypeError):
            # 底层异常可能携带带认证的请求；对调用方只暴露中立、脱敏的读取失败。
            raise RepositoryError('远端 Git 对象读取失败') from None


def _read_blobs(store: Any, commit_id: bytes, paths: Sequence[str]) -> dict[str, bytes]:
    commit = store[commit_id]
    if not isinstance(commit, Commit):
        raise RepositoryError('远端 Git 提交对象无效')
    root = store[commit.tree]
    if not isinstance(root, Tree):
        raise RepositoryError('远端 Git 树对象无效')
    result: dict[str, bytes] = {}
    for path in dict.fromkeys(paths):
        node = root
        parts = path.split('/')
        for index, part in enumerate(parts):
            try:
                mode, object_id = node[part.encode('utf-8')]
            except (KeyError, TypeError):
                break
            is_last = index == len(parts) - 1
            if is_last:
                if mode not in _REGULAR_MODES:
                    break
                blob = store[object_id]
                if not isinstance(blob, Blob):
                    raise RepositoryError('远端 Git blob 对象无效')
                result[path] = blob.data
            elif mode == 0o040000:
                child = store[object_id]
                if not isinstance(child, Tree):
                    raise RepositoryError('远端 Git 子树对象无效')
                node = child
            else:
                break
    return result
