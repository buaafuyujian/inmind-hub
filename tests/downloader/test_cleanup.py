"""下载器统一删除入口的跨平台契约：只读恢复、短暂占用、链接与失败语义。"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

import pytest

import inmind_hub.downloader.cleanup as cleanup
from inmind_hub.downloader.cleanup import remove_local_path


class _SimulatedWindowsError(PermissionError):
    def __init__(self, winerror: int) -> None:
        super().__init__(errno.EACCES, 'simulated deletion failure')
        self.winerror = winerror


def test_remove_local_path_removes_files_directories_and_is_idempotent(tmp_path):
    missing = tmp_path / 'missing'
    remove_local_path(missing)

    single = tmp_path / 'single.bin'
    single.write_bytes(b'single')
    remove_local_path(single)
    assert not os.path.lexists(single)
    remove_local_path(single)

    directory = tmp_path / 'tree'
    (directory / 'nested').mkdir(parents=True)
    (directory / 'nested' / 'payload.bin').write_bytes(b'payload')
    remove_local_path(directory, recursive=True)
    assert not os.path.lexists(directory)
    remove_local_path(directory, recursive=True)


def test_directory_removal_requires_explicit_opt_in(tmp_path):
    directory = tmp_path / 'not-owned'
    directory.mkdir()
    nested = directory / 'user.txt'
    nested.write_bytes(b'keep')

    with pytest.raises(IsADirectoryError):
        remove_local_path(directory)
    assert nested.read_bytes() == b'keep'

    remove_local_path(directory, recursive=True)
    assert not os.path.lexists(directory)


def test_remove_local_path_unlinks_links_without_touching_targets(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    victim = outside / 'victim.txt'
    victim.write_bytes(b'outside')
    os.chmod(victim, stat.S_IREAD)
    directory_link = tmp_path / 'directory-link'
    file_link = tmp_path / 'file-link'
    try:
        os.symlink(outside, directory_link, target_is_directory=True)
        os.symlink(victim, file_link)
    except (NotImplementedError, OSError):
        os.chmod(victim, stat.S_IWRITE)
        pytest.skip('当前环境不允许创建符号链接')

    try:
        remove_local_path(directory_link)
        remove_local_path(file_link)
        assert not os.path.lexists(directory_link)
        assert not os.path.lexists(file_link)
        assert victim.read_bytes() == b'outside'
        assert not os.stat(victim).st_mode & stat.S_IWRITE
    finally:
        if os.path.lexists(victim):
            os.chmod(victim, stat.S_IWRITE)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 只读权限位不阻止删除')
def test_posix_readonly_file_is_unlinked_without_chmod(tmp_path, monkeypatch):
    path = tmp_path / 'readonly.txt'
    path.write_bytes(b'payload')
    os.chmod(path, stat.S_IREAD)

    def forbidden(*args, **kwargs):
        raise AssertionError('POSIX 删除不得清权限位或重试')

    monkeypatch.setattr(cleanup.os, 'chmod', forbidden)
    monkeypatch.setattr(cleanup.time, 'sleep', forbidden)
    remove_local_path(path)
    assert not os.path.lexists(path)


@pytest.mark.parametrize('kind', ['file', 'directory'])
def test_non_windows_permission_failure_is_not_retried_or_chmodded(tmp_path, monkeypatch, kind):
    target = tmp_path / ('blocked' if kind == 'file' else 'blocked-dir')
    if kind == 'file':
        target.write_bytes(b'payload')
    else:
        target.mkdir()
    denial = PermissionError(errno.EACCES, 'simulated denied')
    sleeps: list[float] = []

    def forbid_chmod(*args, **kwargs):
        raise AssertionError('非 Windows 删除不得修改权限')

    def deny_unlink(path):
        raise denial

    def deny_rmtree(path):
        raise denial

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', False)
    monkeypatch.setattr(cleanup.os, 'chmod', forbid_chmod)
    monkeypatch.setattr(cleanup.time, 'sleep', sleeps.append)
    if kind == 'file':
        monkeypatch.setattr(cleanup.os, 'unlink', deny_unlink)
    else:
        monkeypatch.setattr(cleanup.shutil, 'rmtree', deny_rmtree)

    with pytest.raises(PermissionError, match='simulated denied') as raised:
        remove_local_path(target, recursive=True)

    assert raised.value is denial
    assert sleeps == []
    assert target.exists()


def test_non_windows_normal_delete_does_not_use_windows_recovery(tmp_path, monkeypatch):
    path = tmp_path / 'payload.bin'
    nested = tmp_path / 'nested'
    nested.mkdir()
    (nested / 'child.bin').write_bytes(b'payload')

    def forbidden(*args, **kwargs):
        raise AssertionError('非 Windows 删除不得进入 Windows 恢复分支')

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', False)
    monkeypatch.setattr(cleanup.os, 'chmod', forbidden)
    monkeypatch.setattr(cleanup.time, 'sleep', forbidden)
    path.write_bytes(b'payload')
    remove_local_path(path)
    remove_local_path(nested, recursive=True)
    assert not path.exists()
    assert not nested.exists()


@pytest.mark.parametrize('winerror', [32, 33])
def test_windows_sharing_violation_is_retried_then_succeeds(tmp_path, monkeypatch, winerror):
    path = tmp_path / 'locked.bin'
    path.write_bytes(b'payload')
    real_unlink = cleanup.os.unlink
    calls = 0
    sleeps: list[float] = []
    chmod_calls: list[tuple[object, int]] = []

    def flaky_unlink(target):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _SimulatedWindowsError(winerror)
        return real_unlink(target)

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', True)
    monkeypatch.setattr(cleanup.time, 'sleep', sleeps.append)
    monkeypatch.setattr(cleanup.os, 'chmod', lambda path, mode: chmod_calls.append((path, mode)))
    monkeypatch.setattr(cleanup.os, 'unlink', flaky_unlink)
    remove_local_path(path)

    assert not os.path.lexists(path)
    assert calls == 2
    assert sleeps == [cleanup._WINDOWS_FIRST_DELAY]
    assert chmod_calls == []


@pytest.mark.parametrize('winerror', [32, 33])
def test_windows_sharing_violation_exhaustion_raises_original_error(tmp_path, monkeypatch, winerror):
    path = tmp_path / 'locked.bin'
    path.write_bytes(b'payload')
    real_unlink = cleanup.os.unlink
    calls = 0
    sleeps: list[float] = []

    def always_locked(target):
        nonlocal calls
        calls += 1
        raise _SimulatedWindowsError(winerror)

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', True)
    monkeypatch.setattr(cleanup.time, 'sleep', sleeps.append)
    monkeypatch.setattr(cleanup.os, 'unlink', always_locked)
    try:
        with pytest.raises(_SimulatedWindowsError) as raised:
            remove_local_path(path)
    finally:
        monkeypatch.setattr(cleanup.os, 'unlink', real_unlink)

    assert raised.value.winerror == winerror
    assert calls == cleanup._WINDOWS_ATTEMPTS
    assert sleeps == [0.1, 0.2, 0.4, 0.8]
    assert path.exists()


def test_windows_access_denied_clears_readonly_once_then_surfaces_persistent_error(tmp_path, monkeypatch):
    path = tmp_path / 'blocked.bin'
    path.write_bytes(b'payload')
    calls = 0
    chmod_calls: list[tuple[object, int]] = []
    sleeps: list[float] = []

    def always_denied(target):
        nonlocal calls
        calls += 1
        raise _SimulatedWindowsError(5)

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', True)
    monkeypatch.setattr(cleanup.time, 'sleep', sleeps.append)
    monkeypatch.setattr(cleanup.os, 'chmod', lambda path, mode: chmod_calls.append((path, mode)))
    monkeypatch.setattr(cleanup.os, 'unlink', always_denied)
    with pytest.raises(_SimulatedWindowsError) as raised:
        remove_local_path(path)

    assert raised.value.winerror == 5
    assert calls == 2
    assert chmod_calls == [(path, stat.S_IWRITE)]
    assert sleeps == []
    assert path.exists()


@pytest.mark.skipif(os.name != 'nt', reason='Windows 只读属性实机测试')
def test_windows_readonly_file_is_removed(tmp_path):
    path = tmp_path / 'readonly.bin'
    path.write_bytes(b'payload')
    os.chmod(path, stat.S_IREAD)
    try:
        remove_local_path(path)
        assert not os.path.lexists(path)
    finally:
        if os.path.lexists(path):
            os.chmod(path, stat.S_IWRITE)


@pytest.mark.skipif(os.name != 'nt', reason='Windows 只读属性实机测试')
def test_windows_readonly_nested_tree_is_removed(tmp_path):
    root = tmp_path / 'readonly-tree'
    nested = root / 'nested'
    nested.mkdir(parents=True)
    child = nested / 'child.bin'
    child.write_bytes(b'payload')
    os.chmod(child, stat.S_IREAD)
    os.chmod(nested, stat.S_IREAD)
    try:
        remove_local_path(root, recursive=True)
        assert not os.path.lexists(root)
    finally:
        if os.path.lexists(root):
            os.chmod(root, stat.S_IWRITE)
            for entry in sorted(root.rglob('*'), reverse=True):
                os.chmod(entry, stat.S_IWRITE)


@pytest.mark.parametrize('uses_onexc', [True, False])
def test_rmtree_adapter_handles_readonly_failure_on_both_python_interfaces(tmp_path, monkeypatch, uses_onexc):
    candidate = tmp_path / 'child.bin'
    chmod_calls: list[tuple[object, int]] = []
    delete_calls: list[str] = []
    error = _SimulatedWindowsError(5)

    def fake_chmod(path, mode):
        chmod_calls.append((path, mode))

    def fake_delete(failed_path):
        delete_calls.append(failed_path)

    def fake_rmtree(path, **kwargs):
        if uses_onexc:
            assert set(kwargs) == {'onexc'}
            kwargs['onexc'](fake_delete, str(candidate), error)
        else:
            assert set(kwargs) == {'onerror'}
            kwargs['onerror'](fake_delete, str(candidate), (type(error), error, None))

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', True)
    monkeypatch.setattr(cleanup, '_RMTREE_USES_ONEXC', uses_onexc)
    monkeypatch.setattr(cleanup.os, 'chmod', fake_chmod)
    monkeypatch.setattr(cleanup.shutil, 'rmtree', fake_rmtree)
    cleanup._rmtree(tmp_path, cleanup._retry_windows_entry)

    assert chmod_calls == [(candidate, stat.S_IWRITE)]
    assert delete_calls == [str(candidate)]


@pytest.mark.parametrize('error', [ValueError('not io'), _SimulatedWindowsError(32)])
def test_windows_rmtree_callback_never_masks_unrelated_failures(monkeypatch, error):
    chmod_calls: list[object] = []

    def forbidden(*args, **kwargs):
        raise AssertionError('非只读失败不得改写属性或重试删除')

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', True)
    monkeypatch.setattr(cleanup.os, 'chmod', lambda *args: chmod_calls.append(args))
    with pytest.raises(type(error)) as raised:
        cleanup._retry_windows_entry(forbidden, 'unused', error)
    assert raised.value is error
    assert chmod_calls == []


def test_windows_rmtree_callback_never_chmods_link_entry(monkeypatch):
    calls: list[object] = []

    def forbidden(*args, **kwargs):
        calls.append(args)
        raise AssertionError('链接不得改写属性或再次删除')

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', True)
    monkeypatch.setattr(cleanup, 'is_link_entry', lambda path: True)
    monkeypatch.setattr(cleanup.os, 'chmod', forbidden)
    error = _SimulatedWindowsError(5)
    with pytest.raises(_SimulatedWindowsError) as raised:
        cleanup._retry_windows_entry(forbidden, 'linked-entry', error)
    assert raised.value is error
    assert calls == []


def test_link_fallback_failure_preserves_original_error(monkeypatch):
    original = _SimulatedWindowsError(5)

    def fail_unlink(path):
        raise original

    def fail_rmdir(path):
        raise OSError(errno.ENOTEMPTY, 'simulated fallback failure')

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', False)
    monkeypatch.setattr(cleanup.os, 'unlink', fail_unlink)
    monkeypatch.setattr(cleanup.os, 'rmdir', fail_rmdir)
    with pytest.raises(_SimulatedWindowsError) as raised:
        cleanup._remove_link(Path('simulated-link'))
    assert raised.value is original


@pytest.mark.parametrize('fail_rmdir', [False, True])
def test_link_disappearing_during_fallback_is_treated_as_success(monkeypatch, fail_rmdir):
    if fail_rmdir:

        def lose_unlink(path):
            raise _SimulatedWindowsError(5)
    else:

        def lose_unlink(path):
            raise FileNotFoundError(errno.ENOENT, 'simulated concurrent removal')

    def lose_rmdir(path):
        raise FileNotFoundError(errno.ENOENT, 'simulated concurrent removal')

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', False)
    monkeypatch.setattr(cleanup.os, 'unlink', lose_unlink)
    monkeypatch.setattr(cleanup.os, 'rmdir', lose_rmdir)
    cleanup._remove_link(Path('simulated-link'))


@pytest.mark.parametrize('windows', [False, True])
def test_disappearing_target_during_delete_is_treated_as_success(tmp_path, monkeypatch, windows):
    path = tmp_path / 'vanished.bin'
    path.write_bytes(b'payload')

    def vanished(target):
        raise FileNotFoundError(errno.ENOENT, 'simulated concurrent removal')

    monkeypatch.setattr(cleanup, '_IS_WINDOWS', windows)
    monkeypatch.setattr(cleanup.time, 'sleep', lambda delay: pytest.fail('并发消失不应重试'))
    monkeypatch.setattr(cleanup.os, 'unlink', vanished)
    remove_local_path(path)
    assert path.exists()
