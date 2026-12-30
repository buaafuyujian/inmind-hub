"""单文件下载最终替换：正常原子路径、备份切换、恢复与失败保留。"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pytest

import inmind_hub.downloader.replacement as replacement
from inmind_hub.downloader.replacement import replace_downloaded


def _siblings(root: Path) -> list[Path]:
    return sorted(path for path in root.iterdir() if path != root / 'weights.bin')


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
    real_copy2 = shutil.copy2

    def reject_copy2(src, dst, *args, **kwargs):
        raise PermissionError('metadata copy unsupported')

    def fallback_copy2(src, dst, *args, **kwargs):
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, 'copy2', reject_copy2)
    monkeypatch.setattr(shutil, 'copyfile', fallback_copy2)
    assert replacement._copy_no_matter_what(str(source), str(destination)) == str(destination)
    assert destination.read_bytes() == b'payload'
