"""强制全量的本地发布事务：只处理目录、暂存、日志与恢复，不接触网络。

不变量：
- 进入 ``commit`` 前正式目录不变；
- ``commit`` 先原子写恢复日志，再执行幂等发布：放置已校验暂存文件、清理
  非期望内容、最后写 manifest 并清除事务状态；
- 恢复总是向前完成已记录的目标状态，不猜测被破坏的暂存或日志。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

from ..paths import valid_commit
from .local_paths import plan_relative_paths, relative_destination
from .manifest import (
    ManifestEntry,
    manifest_entry_matches,
    manifest_payload,
    parse_manifest,
    write_manifest,
)

_SYNC_DIRECTORY = 'sync'
_JOURNAL_NAME = 'journal.json'
_STAGING_NAME = 'staging'
_JOURNAL_VERSION = 1
_JOURNAL_KIND = 'exact-full'


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, 'is_junction', None)
    if path.is_symlink() or (callable(is_junction) and is_junction()):
        return True
    if os.name == 'nt':
        try:
            attributes = getattr(os.lstat(path), 'st_file_attributes', 0)
        except OSError:
            return False
        return bool(attributes & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))
    return False


def _remove_entry(path: Path) -> None:
    if _is_link(path):
        try:
            path.unlink()
        except OSError:
            path.rmdir()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2), encoding='utf-8')
    temporary.replace(path)


def regular_file(root: Path, relative: str) -> Path | None:
    """返回不经过链接分量的普通文件位置；链接、目录或缺失均返回 None。"""
    current = root.resolve()
    for part in relative.split('/'):
        current = current / part
        if _is_link(current):
            return None
    return current if current.is_file() else None


def _matches(root: Path, relative: str, record: ManifestEntry) -> bool:
    path = regular_file(root, relative)
    return path is not None and manifest_entry_matches(record, path)


def _desired_directories(records: dict[str, ManifestEntry]) -> set[str]:
    directories: set[str] = set()
    for relative in records:
        parts = relative.split('/')
        directories.update('/'.join(parts[:index]) for index in range(1, len(parts)))
    return directories


class PublicationTransaction:
    """同目录互斥锁内的精确发布事务；实例只在单个调用内使用。"""

    def __init__(self, directory: str | Path):
        self.root = Path(directory).resolve()

    @property
    def _metadata(self) -> Path:
        return self.root / '.inmind_hub'

    @property
    def _sync_root(self) -> Path:
        metadata = self._metadata
        if _is_link(metadata) or (metadata.exists() and not metadata.is_dir()):
            raise ValueError('下载元数据路径不是普通目录')
        sync_root = metadata / _SYNC_DIRECTORY
        if _is_link(sync_root) or (sync_root.exists() and not sync_root.is_dir()):
            raise ValueError('下载同步状态路径不是普通目录')
        return sync_root

    @property
    def _journal_path(self) -> Path:
        return self._sync_root / _JOURNAL_NAME

    def prepare(self) -> Path:
        """创建本次调用的空暂存区；调用前已由 ``recover`` 处理旧事务。"""
        staging = self._sync_root / _STAGING_NAME
        if staging.exists() or _is_link(staging):
            _remove_entry(staging)
        staging.mkdir(parents=True, exist_ok=True)
        return staging

    def abort(self) -> None:
        """放弃尚未进入提交阶段的本次暂存；不得删除待恢复的发布日志。"""
        sync_root = self._sync_root
        journal = sync_root / _JOURNAL_NAME
        if journal.exists() or _is_link(journal):
            raise RuntimeError('发布日志已存在，不能放弃待恢复的同步事务')
        if sync_root.exists():
            shutil.rmtree(sync_root)

    def commit(self, commit: str, records: dict[str, ManifestEntry]) -> None:
        """持久化期望状态并向前完成发布；本方法同步、幂等且可重入恢复。"""
        self._validate_records(commit, records)
        _write_json(
            self._journal_path,
            {
                'version': _JOURNAL_VERSION,
                'kind': _JOURNAL_KIND,
                'manifest': manifest_payload(commit, records),
            },
        )
        self._complete(commit, records)

    @staticmethod
    def recover(directory: str | Path) -> None:
        """在任何下载改动本地状态前处理遗留事务：有日志则完成，无日志则清暂存。"""
        transaction = PublicationTransaction(directory)
        sync_root = transaction._sync_root
        if not sync_root.exists():
            return
        journal = sync_root / _JOURNAL_NAME
        if not journal.exists():
            shutil.rmtree(sync_root)
            return
        if _is_link(journal) or not journal.is_file():
            raise RuntimeError('下载同步恢复日志无效')
        commit, records = transaction._read_journal()
        transaction._complete(commit, records)

    @staticmethod
    def _validate_records(commit: str, records: dict[str, ManifestEntry]) -> None:
        if not valid_commit(commit):
            raise ValueError('commit 必须是完整提交哈希')
        plan_relative_paths(records)
        reserved = os.path.normcase('.inmind_hub')
        if any(
            os.path.normcase(path) == reserved or os.path.normcase(path).startswith(reserved + os.sep)
            for path in records
        ):
            raise ValueError('远端文件不得占用下载元数据目录')

    def _read_journal(self) -> tuple[str, dict[str, ManifestEntry]]:
        try:
            payload = json.loads(self._journal_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise RuntimeError('下载同步恢复日志无法读取') from None
        if (
            not isinstance(payload, dict)
            or payload.get('version') != _JOURNAL_VERSION
            or payload.get('kind') != _JOURNAL_KIND
        ):
            raise RuntimeError('下载同步恢复日志无效')
        document = payload.get('manifest')
        commit = document.get('commit') if isinstance(document, dict) else None
        if not isinstance(commit, str) or not valid_commit(commit):
            raise RuntimeError('下载同步恢复日志无效')
        records = parse_manifest(document, commit)
        if records is None:
            raise RuntimeError('下载同步恢复日志无效')
        try:
            self._validate_records(commit, records)
        except ValueError:
            raise RuntimeError('下载同步恢复日志无效') from None
        return commit, records

    def _complete(self, commit: str, records: dict[str, ManifestEntry]) -> None:
        staging = self._sync_root / _STAGING_NAME
        self._publish(staging, records)
        write_manifest(self.root, commit, records)
        sync_root = self._sync_root
        if sync_root.exists():
            shutil.rmtree(sync_root)

    def _publish(self, staging: Path, records: dict[str, ManifestEntry]) -> None:
        """先验证所有待发布文件，再放置它们并清理非期望内容；可重复执行。"""
        staged_files: list[tuple[Path, str]] = []
        for relative, record in records.items():
            if _matches(self.root, relative, record):
                continue
            staged = relative_destination(staging, relative)
            if not _matches(staging, relative, record):
                raise RuntimeError(f'暂存产物缺失或已损坏，无法恢复发布: {relative}')
            staged_files.append((staged, relative))
        for staged, relative in staged_files:
            final = self._ensure_parents(relative)
            if _is_link(final) or final.exists():
                _remove_entry(final)
            staged.replace(final)
        self._prune(records)

    def _ensure_parents(self, relative: str) -> Path:
        current = self.root
        for part in relative.split('/')[:-1]:
            current = current / part
            if _is_link(current) or (current.exists() and not current.is_dir()):
                _remove_entry(current)
            if not current.exists():
                current.mkdir()
        return current / relative.rsplit('/', 1)[-1]

    def _prune(self, records: dict[str, ManifestEntry]) -> None:
        desired_files = set(records)
        desired_directories = _desired_directories(records)

        def visit(directory: Path, prefix: str) -> None:
            for entry in list(directory.iterdir()):
                relative = f'{prefix}/{entry.name}' if prefix else entry.name
                if not prefix and os.path.normcase(entry.name) == os.path.normcase('.inmind_hub'):
                    continue
                if relative in desired_files:
                    if _is_link(entry) or not entry.is_file():
                        raise RuntimeError(f'期望的普通文件缺失，拒绝完成同步: {relative}')
                    continue
                if relative in desired_directories and entry.is_dir() and not _is_link(entry):
                    visit(entry, relative)
                else:
                    _remove_entry(entry)

        visit(self.root, '')
