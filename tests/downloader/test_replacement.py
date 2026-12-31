"""单文件下载最终替换：正常原子路径、备份切换、恢复与失败保留。"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

import pytest

import inmind_hub.downloader.replacement as replacement
from inmind_hub.downloader.replacement import replace_downloaded, replace_downloaded_async


def _siblings(root: Path) -> list[Path]:
    return sorted(path for path in root.iterdir() if path != root / 'weights.bin')


class _Clock:
    """可推进的同步假时钟：sleep 只记录等待并推进时间。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


class _AsyncClock(_Clock):
    async def sleep(self, delay: float) -> None:
        super().sleep(delay)
        await asyncio.sleep(0)


def test_direct_replace_succeeds_without_backup(tmp_path):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')

    replace_downloaded(source, destination)

    assert destination.read_bytes() == b'new'
    assert not source.exists()
    assert _siblings(tmp_path) == []


def test_failed_direct_replace_switches_to_new_and_removes_backup(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    real_replace = replacement.os.replace

    def reject_primary(src, dst):
        if Path(src) == source and Path(dst) == destination:
            raise PermissionError('replace over existing target rejected')
        return real_replace(src, dst)

    monkeypatch.setattr(replacement.os, 'replace', reject_primary)
    replace_downloaded(source, destination)

    assert destination.read_bytes() == b'new'
    assert not source.exists()
    assert _siblings(tmp_path) == []


def test_final_move_failure_restores_old_file(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    real_replace = replacement.os.replace
    real_move = replacement._move_file

    def reject_primary(src, dst):
        if Path(src) == source and Path(dst) == destination:
            raise PermissionError('replace over existing target rejected')
        return real_replace(src, dst)

    def fail_publication(src, dst):
        if Path(dst) == destination:
            raise OSError('cannot publish staged file')
        real_move(src, dst)

    monkeypatch.setattr(replacement.os, 'replace', reject_primary)
    monkeypatch.setattr(replacement, '_move_file', fail_publication)
    with pytest.raises(OSError, match='cannot publish staged file'):
        replace_downloaded(source, destination)

    assert destination.read_bytes() == b'old'
    assert not source.exists()
    assert _siblings(tmp_path) == []


def test_restore_failure_preserves_old_backup(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    real_replace = replacement.os.replace
    real_move = replacement._move_file
    real_rename = replacement.os.rename

    def reject_primary(src, dst):
        if Path(src) == source and Path(dst) == destination:
            raise PermissionError('replace over existing target rejected')
        return real_replace(src, dst)

    def fail_publication(src, dst):
        if Path(dst) == destination:
            raise OSError('cannot publish staged file')
        real_move(src, dst)

    def fail_restore(src, dst):
        if Path(src).name.endswith('.old') and Path(dst) == destination:
            raise PermissionError('cannot restore backup')
        return real_rename(src, dst)

    monkeypatch.setattr(replacement.os, 'replace', reject_primary)
    monkeypatch.setattr(replacement, '_move_file', fail_publication)
    monkeypatch.setattr(replacement.os, 'rename', fail_restore)
    with pytest.raises(OSError, match='无法恢复原文件') as exc_info:
        replace_downloaded(source, destination)

    assert isinstance(exc_info.value.__cause__, PermissionError)
    assert not destination.exists()
    backups = list(tmp_path.glob('.weights.bin.*.old'))
    assert len(backups) == 1 and backups[0].read_bytes() == b'old'
    assert not list(tmp_path.glob('.*.new'))


def test_failed_final_move_removes_partial_new_destination_before_restore(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    real_replace = replacement.os.replace
    real_move = replacement._move_file

    def reject_primary(src, dst):
        if Path(src) == source and Path(dst) == destination:
            raise PermissionError('replace over existing target rejected')
        return real_replace(src, dst)

    def leave_partial_then_fail(src, dst):
        if Path(dst) == destination:
            Path(dst).write_bytes(b'partial new copy')
            raise OSError('copy interrupted before rename')
        real_move(src, dst)

    monkeypatch.setattr(replacement.os, 'replace', reject_primary)
    monkeypatch.setattr(replacement, '_move_file', leave_partial_then_fail)
    with pytest.raises(OSError, match='copy interrupted before rename'):
        replace_downloaded(source, destination)

    assert destination.read_bytes() == b'old'
    assert not source.exists()
    assert _siblings(tmp_path) == []


def test_directory_target_is_not_replaced_by_file(tmp_path):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.mkdir()
    marker = destination / 'keep.txt'
    marker.write_bytes(b'old directory content')

    with pytest.raises(OSError):
        replace_downloaded(source, destination)

    assert destination.is_dir()
    assert marker.read_bytes() == b'old directory content'
    assert source.read_bytes() == b'new'


def test_backup_cleanup_failure_keeps_new_file_and_warns(tmp_path, monkeypatch, caplog):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    real_replace = replacement.os.replace
    real_remove = replacement.remove_local_path

    def reject_primary(src, dst):
        if Path(src) == source and Path(dst) == destination:
            raise PermissionError('replace over existing target rejected')
        return real_replace(src, dst)

    def reject_backup_cleanup(path):
        if path.name.endswith('.old'):
            raise PermissionError('backup is busy')
        real_remove(path)

    monkeypatch.setattr(replacement.os, 'replace', reject_primary)
    monkeypatch.setattr(replacement, 'remove_local_path', reject_backup_cleanup)
    with caplog.at_level(logging.WARNING):
        replace_downloaded(source, destination)

    assert destination.read_bytes() == b'new'
    backups = list(tmp_path.glob('.weights.bin.*.old'))
    assert len(backups) == 1 and backups[0].read_bytes() == b'old'
    assert '旧文件备份清理失败' in caplog.text


def test_copy_fallback_drops_metadata_when_copy2_fails(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    destination = tmp_path / 'destination'
    source.write_bytes(b'payload')
    real_copyfile = shutil.copyfile

    def reject_copy2(src, dst, *args, **kwargs):
        raise PermissionError('metadata copy unsupported')

    def fallback_copyfile(src, dst, *args, **kwargs):
        return real_copyfile(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, 'copy2', reject_copy2)
    monkeypatch.setattr(shutil, 'copyfile', fallback_copyfile)
    assert replacement._copy_no_matter_what(str(source), str(destination)) == str(destination)
    assert destination.read_bytes() == b'payload'


def test_sync_retry_retries_general_exception_then_succeeds(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    real_replace = replacement.os.replace
    clock = _Clock()
    calls: list[tuple[Path, Path]] = []

    def flaky_replace(src, dst):
        calls.append((Path(src), Path(dst)))
        if len(calls) < 3:
            raise LookupError('temporary non-OS error')
        return real_replace(src, dst)

    monkeypatch.setattr(replacement.os, 'replace', flaky_replace)

    replace_downloaded(source, destination, retry_timeout=1.0, clock=clock.time, sleep=clock.sleep)

    assert calls == [(source, destination)] * 3
    assert clock.sleeps == [0.25, 0.25]
    assert destination.read_bytes() == b'new'
    assert not source.exists()
    assert _siblings(tmp_path) == []


def test_sync_retry_exhaustion_reraises_last_exception_without_backup(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    clock = _Clock()
    failure = RuntimeError('persistent failure')
    calls: list[tuple[Path, Path]] = []

    def always_fail(src, dst):
        calls.append((Path(src), Path(dst)))
        raise failure

    monkeypatch.setattr(replacement.os, 'replace', always_fail)

    with pytest.raises(RuntimeError) as caught:
        replace_downloaded(source, destination, retry_timeout=1.0, clock=clock.time, sleep=clock.sleep)

    assert caught.value is failure
    assert calls == [(source, destination)] * 5
    assert clock.sleeps == [0.25, 0.25, 0.25, 0.25]
    assert clock.now == 1.0
    assert destination.read_bytes() == b'old'
    assert source.read_bytes() == b'new'
    assert _siblings(tmp_path) == [source]


def test_sync_retry_zero_budget_calls_once_without_waiting(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    clock = _Clock()
    calls = 0

    def fail(src, dst):
        nonlocal calls
        calls += 1
        raise ValueError('invalid replacement call')

    monkeypatch.setattr(replacement.os, 'replace', fail)

    with pytest.raises(ValueError, match='invalid replacement call'):
        replace_downloaded(source, destination, retry_timeout=0, clock=clock.time, sleep=clock.sleep)

    assert calls == 1
    assert clock.sleeps == []
    assert destination.read_bytes() == b'old'
    assert source.read_bytes() == b'new'


def test_sync_retry_does_not_shorten_final_wait(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    clock = _Clock()
    calls = 0

    def fail(src, dst):
        nonlocal calls
        calls += 1
        raise BufferError('temporarily busy')

    monkeypatch.setattr(replacement.os, 'replace', fail)

    with pytest.raises(BufferError, match='temporarily busy'):
        replace_downloaded(source, destination, retry_timeout=0.3, clock=clock.time, sleep=clock.sleep)

    assert calls == 3
    assert clock.sleeps == pytest.approx([0.25, 0.05])
    assert clock.now == pytest.approx(0.3)


def test_sync_retry_exhaustion_then_existing_backup_fallback(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    real_replace = replacement.os.replace
    clock = _Clock()
    calls = 0

    def reject_existing_target(src, dst):
        nonlocal calls
        if Path(src) == source and Path(dst) == destination:
            calls += 1
            raise PermissionError('replace over existing target rejected')
        return real_replace(src, dst)

    monkeypatch.setattr(replacement.os, 'replace', reject_existing_target)

    replace_downloaded(source, destination, retry_timeout=1.0, clock=clock.time, sleep=clock.sleep)

    assert calls == 5
    assert clock.sleeps == [0.25, 0.25, 0.25, 0.25]
    assert destination.read_bytes() == b'new'
    assert not source.exists()
    assert _siblings(tmp_path) == []


async def test_async_retry_retries_general_exception_then_succeeds(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    real_replace = replacement.os.replace
    clock = _AsyncClock()
    calls: list[tuple[Path, Path]] = []

    def flaky_replace(src, dst):
        calls.append((Path(src), Path(dst)))
        if len(calls) < 3:
            raise LookupError('temporary non-OS error')
        return real_replace(src, dst)

    monkeypatch.setattr(replacement.os, 'replace', flaky_replace)

    await replace_downloaded_async(source, destination, retry_timeout=1.0, clock=clock.time, sleep=clock.sleep)

    assert calls == [(source, destination)] * 3
    assert clock.sleeps == [0.25, 0.25]
    assert destination.read_bytes() == b'new'
    assert not source.exists()
    assert _siblings(tmp_path) == []


async def test_async_failed_replace_without_existing_target_keeps_source(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    clock = _AsyncClock()
    failure = PermissionError('replace rejected')
    calls = 0

    def fail(src, dst):
        nonlocal calls
        calls += 1
        raise failure

    monkeypatch.setattr(replacement.os, 'replace', fail)

    with pytest.raises(PermissionError) as caught:
        await replace_downloaded_async(source, destination, retry_timeout=0, clock=clock.time, sleep=clock.sleep)

    assert caught.value is failure
    assert calls == 1
    assert clock.sleeps == []
    assert source.read_bytes() == b'new'
    assert not destination.exists()
    assert _siblings(tmp_path) == [source]


async def test_async_retry_wait_is_cancellable_without_publishing(tmp_path, monkeypatch):
    source = tmp_path / 'source.tmp'
    destination = tmp_path / 'weights.bin'
    source.write_bytes(b'new')
    destination.write_bytes(b'old')
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    def busy(src, dst):
        nonlocal calls
        calls += 1
        raise PermissionError('target temporarily busy')

    async def waiting_sleep(delay: float) -> None:
        started.set()
        await release.wait()

    monkeypatch.setattr(replacement.os, 'replace', busy)
    task = asyncio.create_task(
        replace_downloaded_async(
            source,
            destination,
            retry_timeout=1.0,
            clock=lambda: 0.0,
            sleep=waiting_sleep,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    assert calls == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls == 1
    assert destination.read_bytes() == b'old'
    assert source.read_bytes() == b'new'
    assert _siblings(tmp_path) == [source]
