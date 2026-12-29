"""下载器本地路径的单一删除入口。

文件、目录、链接、暂存内容与续传残留都经 ``remove_local_path`` 删除。Windows 的只读属性或短暂
共享占用可能阻止删除：仅对非链接条目清除只读位后重试原操作，并以有界退避重试已知共享/锁冲突。
POSIX 的只读权限位不阻止目录项删除，因此不修改权限、不掩盖权限错误。链接只移除入口，不跟随目标；
缺失路径视为已删除，最终失败原样上抛，禁止把未删净当成成功。
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

_IS_WINDOWS = os.name == 'nt'
_RMTREE_USES_ONEXC = sys.version_info >= (3, 12)
_WINDOWS_ATTEMPTS = 5
_WINDOWS_FIRST_DELAY = 0.1
_WINDOWS_MAX_DELAY = 0.8
_WINDOWS_ACCESS_DENIED = 5
_WINDOWS_RETRYABLE_ERRORS = frozenset({32, 33})  # ERROR_SHARING_VIOLATION / ERROR_LOCK_VIOLATION

_DeleteOperation = Callable[[], None]
_DeleteFunction = Callable[[str], object]
_DeleteFailureHandler = Callable[[_DeleteFunction, str, BaseException], None]


def is_link_entry(path: Path) -> bool:
    """判断路径本身是否为符号链接、目录联接或 Windows 重解析点，不跟随目标。"""
    is_junction = getattr(path, 'is_junction', None)
    if path.is_symlink() or (callable(is_junction) and is_junction()):
        return True
    if _IS_WINDOWS:
        try:
            attributes = getattr(os.lstat(path), 'st_file_attributes', 0)
        except OSError:
            return False
        return bool(attributes & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))
    return False


def remove_local_path(path: Path, *, recursive: bool = False) -> None:
    """幂等删除下载器拥有的本地路径；最终删除失败仍抛出原始 OSError。

    默认只处理文件与链接；调用方必须显式传入 ``recursive=True`` 才能递归删除目录，避免仅期望
    清掉文件或元数据的调用误删同名目录树。
    """
    if not os.path.lexists(path):
        return
    if is_link_entry(path):
        _remove_link(path)
    elif path.is_dir():
        if not recursive:
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
        _remove_directory(path)
    else:
        _remove_regular_file(path)


def _remove_regular_file(path: Path) -> None:
    def remove_once() -> None:
        try:
            os.unlink(path)
        except OSError as exc:
            if not _is_windows_readonly_failure(exc):
                raise
            os.chmod(path, stat.S_IWRITE)
            os.unlink(path)

    _run_platform_delete(remove_once)


def _remove_directory(path: Path) -> None:
    def remove_once() -> None:
        if _IS_WINDOWS:
            _rmtree(path, _retry_windows_entry)
        else:
            shutil.rmtree(path)

    _run_platform_delete(remove_once)


def _remove_link(path: Path) -> None:
    def remove_once() -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        except OSError as unlink_error:
            try:
                os.rmdir(path)
            except FileNotFoundError:
                return
            except OSError:
                raise unlink_error from None

    _run_platform_delete(remove_once)


def _run_platform_delete(operation: _DeleteOperation) -> None:
    if not _IS_WINDOWS:
        try:
            operation()
        except FileNotFoundError:
            return
        return

    delay = _WINDOWS_FIRST_DELAY
    remaining = _WINDOWS_ATTEMPTS
    while True:
        try:
            operation()
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            remaining -= 1
            retryable = getattr(exc, 'winerror', None) in _WINDOWS_RETRYABLE_ERRORS
            if not retryable or remaining <= 0:
                raise
            time.sleep(delay)
            delay = min(delay * 2, _WINDOWS_MAX_DELAY)


def _is_windows_readonly_failure(exc: OSError) -> bool:
    return _IS_WINDOWS and getattr(exc, 'winerror', None) == _WINDOWS_ACCESS_DENIED


def _retry_windows_entry(function: _DeleteFunction, failed_path: str, error: BaseException) -> None:
    """``rmtree`` 回调：仅对 Windows 只读失败清位后重试该删除操作，其余错误原样抛出。"""
    if not isinstance(error, OSError) or not _is_windows_readonly_failure(error):
        raise error
    candidate = Path(failed_path)
    if is_link_entry(candidate):
        raise error
    os.chmod(candidate, stat.S_IWRITE)
    function(failed_path)


def _rmtree(path: Path, on_failure: _DeleteFailureHandler) -> None:
    """适配 Python 3.10/3.11 的 ``onerror`` 与 3.12+ 的 ``onexc``。"""
    if _RMTREE_USES_ONEXC:
        shutil.rmtree(path, onexc=on_failure)
        return

    def on_error(
        function: _DeleteFunction,
        failed_path: str,
        exc_info: tuple[type[BaseException], BaseException, TracebackType | None],
    ) -> None:
        on_failure(function, failed_path, exc_info[1])

    shutil.rmtree(path, onerror=on_error)
