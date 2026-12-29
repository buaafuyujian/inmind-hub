"""强制全量目录事务的纯文件系统契约，不经过网络或下载器。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

import inmind_hub.downloader.publication as publication
from inmind_hub.downloader.manifest import ManifestEntry, load_manifest, manifest_path
from inmind_hub.downloader.publication import PublicationTransaction

COMMIT = 'c' * 40


def record(content: bytes) -> ManifestEntry:
    return {
        'size': len(content),
        'sha256': hashlib.sha256(content).hexdigest(),
        'lfs': False,
        'pointer': None,
    }


def write_staged(staging: Path, relative: str, content: bytes) -> ManifestEntry:
    target = staging.joinpath(*relative.split('/'))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return record(content)


def test_commit_reuses_valid_file_replaces_types_and_prunes_everything_else(tmp_path):
    root = tmp_path / 'target'
    root.mkdir()
    (root / '.git').mkdir()
    (root / '.git' / 'config').write_text('destructive-by-contract', encoding='utf-8')
    (root / 'empty').mkdir()
    (root / 'old').mkdir()
    (root / 'old' / 'stale.bin').write_bytes(b'old')
    (root / 'keep').mkdir()
    (root / 'keep' / 'a.txt').write_bytes(b'keep')
    (root / 'new').write_bytes(b'file-blocks-directory')
    (root / 'replace-dir').mkdir()
    (root / 'replace-dir' / 'child').write_bytes(b'old-directory')

    transaction = PublicationTransaction(root)
    staging = transaction.prepare()
    (root / '.inmind_hub' / 'custom.txt').write_text('keep metadata', encoding='utf-8')
    staged_new = write_staged(staging, 'new/b.bin', b'new file')
    staged_file = write_staged(staging, 'replace-dir', b'now a regular file')
    records = {'keep/a.txt': record(b'keep'), 'new/b.bin': staged_new, 'replace-dir': staged_file}

    transaction.commit(COMMIT, records)

    files = sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob('*')
        if path.is_file() and '.inmind_hub' not in path.parts
    )
    assert files == ['keep/a.txt', 'new/b.bin', 'replace-dir']
    assert (root / 'new' / 'b.bin').read_bytes() == b'new file'
    assert (root / 'replace-dir').read_bytes() == b'now a regular file'
    assert (root / 'keep' / 'a.txt').read_bytes() == b'keep'
    assert not (root / 'old').exists()
    assert not (root / 'empty').exists()
    assert not (root / '.git').exists()
    assert (root / '.inmind_hub' / 'custom.txt').read_text(encoding='utf-8') == 'keep metadata'
    assert not (root / '.inmind_hub' / 'sync').exists()
    assert load_manifest(root, COMMIT) == records


def test_empty_desired_tree_clears_payload_and_writes_empty_manifest(tmp_path):
    root = tmp_path / 'target'
    (root / 'nested').mkdir(parents=True)
    (root / 'nested' / 'old.txt').write_bytes(b'old')
    (root / 'untracked.txt').write_bytes(b'user')
    transaction = PublicationTransaction(root)
    transaction.prepare()

    transaction.commit(COMMIT, {})

    assert [path.name for path in root.iterdir()] == ['.inmind_hub']
    assert load_manifest(root, COMMIT) == {}
    assert not (root / '.inmind_hub' / 'sync').exists()


def test_abort_cleans_only_unpublished_staging(tmp_path):
    root = tmp_path / 'target'
    root.mkdir()
    (root / 'old.txt').write_bytes(b'old')
    transaction = PublicationTransaction(root)
    staging = transaction.prepare()
    write_staged(staging, 'new.txt', b'new')
    transaction.abort()
    assert (root / 'old.txt').read_bytes() == b'old'
    assert not (root / 'new.txt').exists()
    assert not (root / '.inmind_hub' / 'sync').exists()


def test_recover_resumes_partial_move_forward(tmp_path, monkeypatch):
    root = tmp_path / 'target'
    root.mkdir()
    (root / 'old.txt').write_bytes(b'old')
    transaction = PublicationTransaction(root)
    staging = transaction.prepare()
    first = write_staged(staging, 'new/a.bin', b'first')
    second = write_staged(staging, 'new/b.bin', b'second')
    records = {'new/a.bin': first, 'new/b.bin': second}
    real_replace = Path.replace
    staged_moves = 0

    def fail_second_staged_move(self, target):
        nonlocal staged_moves
        if staging in self.parents:
            staged_moves += 1
            if staged_moves == 2:
                raise OSError('simulated crash during publication')
        return real_replace(self, target)

    monkeypatch.setattr(Path, 'replace', fail_second_staged_move)
    with pytest.raises(OSError, match='simulated crash'):
        transaction.commit(COMMIT, records)
    monkeypatch.setattr(Path, 'replace', real_replace)

    assert (root / 'new' / 'a.bin').read_bytes() == b'first'
    assert not (root / 'new' / 'b.bin').exists()
    assert (root / 'old.txt').exists()
    assert (root / '.inmind_hub' / 'sync' / 'journal.json').is_file()

    PublicationTransaction.recover(root)

    assert (root / 'new' / 'a.bin').read_bytes() == b'first'
    assert (root / 'new' / 'b.bin').read_bytes() == b'second'
    assert not (root / 'old.txt').exists()
    assert load_manifest(root, COMMIT) == records
    assert not (root / '.inmind_hub' / 'sync').exists()


def test_recover_finishes_manifest_after_prune_completed(tmp_path, monkeypatch):
    root = tmp_path / 'target'
    root.mkdir()
    (root / 'old.txt').write_bytes(b'old')
    transaction = PublicationTransaction(root)
    staging = transaction.prepare()
    staged = write_staged(staging, 'new.bin', b'new')
    records = {'new.bin': staged}
    real_write = publication.write_manifest

    def fail_manifest(*args, **kwargs):
        raise OSError('simulated manifest failure')

    monkeypatch.setattr(publication, 'write_manifest', fail_manifest)
    with pytest.raises(OSError, match='simulated manifest failure'):
        transaction.commit(COMMIT, records)
    monkeypatch.setattr(publication, 'write_manifest', real_write)

    assert (root / 'new.bin').read_bytes() == b'new'
    assert not (root / 'old.txt').exists()
    assert not manifest_path(root).exists()
    assert (root / '.inmind_hub' / 'sync' / 'journal.json').is_file()

    PublicationTransaction.recover(root)

    assert load_manifest(root, COMMIT) == records
    assert not (root / '.inmind_hub' / 'sync').exists()


def test_recover_cleans_orphan_staging_without_journal(tmp_path):
    root = tmp_path / 'target'
    root.mkdir()
    (root / 'old.txt').write_bytes(b'old')
    transaction = PublicationTransaction(root)
    staging = transaction.prepare()
    write_staged(staging, 'unpublished.txt', b'partial')
    PublicationTransaction.recover(root)
    assert (root / 'old.txt').read_bytes() == b'old'
    assert not (root / '.inmind_hub' / 'sync').exists()


def test_invalid_journal_fails_closed_without_touching_target(tmp_path):
    root = tmp_path / 'target'
    (root / '.inmind_hub' / 'sync').mkdir(parents=True)
    (root / 'old.txt').write_bytes(b'old')
    (root / '.inmind_hub' / 'sync' / 'journal.json').write_text('{broken', encoding='utf-8')

    with pytest.raises(RuntimeError, match='恢复日志'):
        PublicationTransaction.recover(root)

    assert (root / 'old.txt').read_bytes() == b'old'


def test_missing_staged_file_fails_closed_and_keeps_journal(tmp_path):
    root = tmp_path / 'target'
    root.mkdir()
    (root / 'old.txt').write_bytes(b'old')
    transaction = PublicationTransaction(root)
    transaction.prepare()
    records = {'missing.txt': record(b'expected')}

    with pytest.raises(RuntimeError, match='暂存产物缺失'):
        transaction.commit(COMMIT, records)

    assert (root / 'old.txt').exists()
    assert (root / '.inmind_hub' / 'sync' / 'journal.json').is_file()
    with pytest.raises(RuntimeError, match='暂存产物缺失'):
        PublicationTransaction.recover(root)


def test_publication_replaces_links_without_touching_their_targets(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'victim.txt').write_bytes(b'outside')
    root = tmp_path / 'target'
    root.mkdir()
    try:
        os.symlink(outside, root / 'linked', target_is_directory=True)
        os.symlink(outside / 'victim.txt', root / 'file-link')
    except (NotImplementedError, OSError):
        pytest.skip('当前环境不允许创建符号链接')
    transaction = PublicationTransaction(root)
    staging = transaction.prepare()
    content = b'inside'
    records = {'linked/new.txt': write_staged(staging, 'linked/new.txt', content)}

    transaction.commit(COMMIT, records)

    assert not (root / 'linked').is_symlink()
    assert (root / 'linked' / 'new.txt').read_bytes() == content
    assert not (outside / 'new.txt').exists()
    assert (outside / 'victim.txt').read_bytes() == b'outside'
    assert not (root / 'file-link').exists()


def test_journal_never_contains_credentials_or_absolute_paths(tmp_path):
    root = tmp_path / 'target'
    root.mkdir()
    transaction = PublicationTransaction(root)
    staging = transaction.prepare()
    record_value = write_staged(staging, 'a.txt', b'a')
    real_complete = transaction._complete

    def capture_journal_then_stop(commit, records):
        payload = json.loads((root / '.inmind_hub' / 'sync' / 'journal.json').read_text(encoding='utf-8'))
        assert payload == {
            'version': 1,
            'kind': 'exact-full',
            'manifest': {'version': 3, 'commit': COMMIT, 'files': records},
        }
        raise RuntimeError('stop after capture')

    transaction._complete = capture_journal_then_stop  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match='stop after capture'):
        transaction.commit(COMMIT, {'a.txt': record_value})
    transaction._complete = real_complete  # type: ignore[method-assign]
    PublicationTransaction.recover(root)
    assert load_manifest(root, COMMIT) == {'a.txt': record_value}


@pytest.mark.skipif(os.name != 'nt', reason='Windows 只读属性实机测试')
def test_windows_full_publication_replaces_and_prunes_readonly_entries(tmp_path):
    root = tmp_path / 'target'
    nested = root / 'obsolete'
    nested.mkdir(parents=True)
    old_file = root / 'replace.txt'
    old_file.write_bytes(b'old')
    conflict_file = root / 'file-to-dir'
    conflict_file.write_bytes(b'old file')
    conflict_dir = root / 'dir-to-file'
    conflict_dir.mkdir()
    nested_child = conflict_dir / 'child.bin'
    nested_child.write_bytes(b'old directory')
    stale = nested / 'stale.bin'
    stale.write_bytes(b'stale')
    for path in (old_file, conflict_file, nested_child, stale):
        os.chmod(path, stat.S_IREAD)

    transaction = PublicationTransaction(root)
    staging = transaction.prepare()
    records = {
        'replace.txt': write_staged(staging, 'replace.txt', b'new'),
        'file-to-dir/new.txt': write_staged(staging, 'file-to-dir/new.txt', b'nested'),
        'dir-to-file': write_staged(staging, 'dir-to-file', b'now file'),
    }
    try:
        transaction.commit(COMMIT, records)

        assert (root / 'replace.txt').read_bytes() == b'new'
        assert (root / 'file-to-dir' / 'new.txt').read_bytes() == b'nested'
        assert (root / 'dir-to-file').read_bytes() == b'now file'
        assert not (root / 'obsolete').exists()
        assert load_manifest(root, COMMIT) == records
        assert not (root / '.inmind_hub' / 'sync').exists()
    finally:
        if os.path.lexists(root):
            for entry in [root, *root.rglob('*')]:
                os.chmod(entry, stat.S_IWRITE)
