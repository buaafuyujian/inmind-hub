"""HF 风格分批上传的纯离线契约：策略选择、分批、commit/overlay 与重跑跳过。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

import pytest

import inmind_hub.uploader.batched as batched
from inmind_hub.committer import CommitOutcome, CommitRequest, DulwichCommitter, GitattributesPolicy, RemoteTreeEntry
from inmind_hub.config import HubConfig
from inmind_hub.errors import BranchNotFound
from inmind_hub.providers import BranchInfo
from inmind_hub.uploader import UploadOutcome
from inmind_hub.uploader.batched import _plan_batches
from inmind_hub.uploader.orchestrate import upload_files


@dataclass
class _RemoteState:
    head: str | None = None
    entries: dict[str, RemoteTreeEntry] = field(default_factory=dict)
    commits: list[CommitRequest] = field(default_factory=list)
    fail_once_before: int | None = None

    def apply(self, request: CommitRequest) -> CommitOutcome:
        if self.fail_once_before is not None and len(self.commits) == self.fail_once_before:
            self.fail_once_before = None
            raise RuntimeError('injected commit failure')
        previous = self.head
        if request.mode == 'commit':
            self.entries = {}
        for item in request.files:
            data = item.content if isinstance(item.content, bytes) else Path(item.content).read_bytes()
            digest = hashlib.sha1(f'blob {len(data)}\0'.encode('ascii'))
            digest.update(data)
            self.entries[item.path] = RemoteTreeEntry(item.path, item.mode, digest.hexdigest())
        self.commits.append(request)
        self.head = f'{len(self.commits):040x}'
        return CommitOutcome(
            commit_sha=self.head,
            base_commit=previous,
            created=previous is None,
            expected_blobs=tuple(sorted((name, item.sha) for name, item in self.entries.items())),
        )


class _FakeBackend:
    def __init__(self, state: _RemoteState):
        self.state = state

    async def get_branch(self, repo: str, branch: str) -> BranchInfo:
        if self.state.head is None:
            raise BranchNotFound(path=branch)
        return BranchInfo(branch, self.state.head)

    def remote_tree(self, repo: str, commit: str) -> tuple[RemoteTreeEntry, ...]:
        return tuple(self.state.entries.values())

    def lfs_batch_url(self, repo: str) -> str:
        return 'http://git.example/owner/repo.git/info/lfs/objects/batch'

    def lfs_auth_headers(self) -> dict[str, str]:
        return {}


class _BuiltinCommitter(DulwichCommitter):
    """满足内置类型判断，提交结果写入内存远端状态，不启动本机远端。"""

    def __init__(self, state: _RemoteState):
        self.state = state

    def commit(self, request: CommitRequest) -> CommitOutcome:
        return self.state.apply(request)


class _PlainCommitter:
    def __init__(self, state: _RemoteState):
        self.state = state

    def commit(self, request: CommitRequest) -> CommitOutcome:
        return self.state.apply(request)


def _config(*, optimized: bool = True) -> HubConfig:
    return HubConfig(
        base_url='http://git.example',
        token='fake-token',
        hf_checkpointed_upload_optimization=optimized,
        lfs_threshold=1024 * 1024,
        backoff_base=0.001,
        backoff_cap=0.001,
    ).resolve(env={})


def _files(tmp_path: Path, names: list[str], *, prefix: bytes = b'value-') -> dict[str, Path]:
    paths = {}
    for index, name in enumerate(names):
        path = tmp_path / name
        path.write_bytes(prefix + str(index).encode('ascii'))
        paths[name] = path
    return paths


async def _upload(config, state, files, *, mode='commit', committer=None, continue_on_file_error=False):
    backend = _FakeBackend(state)
    active = committer if committer is not None else _BuiltinCommitter(state)
    return await upload_files(
        config,
        'owner/repo',
        'main',
        'Upload folder using huggingface_hub',
        'tester',
        'tester@example.com',
        files,
        backend=backend,
        committer=active,
        mode=mode,
        continue_on_file_error=continue_on_file_error,
    ), backend


async def test_optimization_disabled_keeps_single_commit(tmp_path):
    state = _RemoteState()
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt'])
    outcome, backend = await _upload(_config(optimized=False), state, files)

    assert len(state.commits) == 1
    assert state.commits[0].mode == 'commit'
    assert {item.path for item in state.commits[0].files} == set(files)
    assert outcome.commit_sha == state.head
    assert outcome.base_commit is None and outcome.branch_created is True


async def test_enabled_commit_splits_and_reapplies_incrementally(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    state = _RemoteState()
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt', 'd.txt', 'e.txt'])
    outcome, _ = await _upload(_config(), state, files)

    assert [len(request.files) for request in state.commits] == [2, 2, 1]
    assert [request.message for request in state.commits] == [
        'Upload folder using huggingface_hub',
        'Upload folder using huggingface_hub (part 2)',
        'Upload folder using huggingface_hub (part 3)',
    ]
    # 新分支无旧条目需要清理，全部批次都可增量 overlay；最终树仍为上传清单。
    assert [request.mode for request in state.commits] == ['overlay', 'overlay', 'overlay']
    assert set(state.entries) == set(files)
    assert outcome.commit_sha == state.head
    assert outcome.base_commit is None and outcome.branch_created is True
    assert isinstance(outcome, UploadOutcome)


async def test_enabled_commit_cleans_old_files_once_then_overlays(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    old_sha = '1' * 40
    state = _RemoteState(
        head='a' * 40,
        entries={'stale.txt': RemoteTreeEntry('stale.txt', 0o100644, old_sha)},
    )
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt'])
    outcome, _ = await _upload(_config(), state, files)

    assert [request.mode for request in state.commits] == ['commit', 'overlay']
    assert 'stale.txt' not in state.entries
    assert set(state.entries) == set(files)
    assert outcome.base_commit == 'a' * 40
    assert outcome.branch_created is False


async def test_enabled_overlay_preserves_old_files_across_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    state = _RemoteState(
        head='a' * 40,
        entries={'old.txt': RemoteTreeEntry('old.txt', 0o100644, '2' * 40)},
    )
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt'])
    outcome, _ = await _upload(_config(), state, files, mode='overlay')

    assert [request.mode for request in state.commits] == ['overlay', 'overlay']
    assert set(state.entries) == {'old.txt', 'a.txt', 'b.txt', 'c.txt'}
    assert outcome.base_commit == 'a' * 40


async def test_rerun_skips_completed_content_without_task_id(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    state = _RemoteState()
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt', 'd.txt', 'e.txt'])
    first, _ = await _upload(_config(), state, files)
    assert len(state.commits) == 3

    second, _ = await _upload(_config(), state, files)
    assert len(state.commits) == 3
    assert second.commit_sha == first.commit_sha == state.head
    assert second.base_commit == state.head
    assert second.branch_created is False
    assert second.uploaded == second.skipped == second.bytes_sent == 0

    files['c.txt'].write_bytes(b'changed-content')
    third, _ = await _upload(_config(), state, files)
    assert len(state.commits) == 4
    assert [item.path for item in state.commits[-1].files] == ['c.txt']
    assert state.commits[-1].mode == 'overlay'
    assert third.base_commit == second.commit_sha
    expected = hashlib.sha1(b'blob 15\0changed-content').hexdigest()
    assert state.entries['c.txt'].sha == expected


async def test_custom_committer_falls_back_to_single_commit(tmp_path):
    state = _RemoteState()
    files = _files(tmp_path, ['a.txt', 'b.txt'])
    outcome, _ = await _upload(_config(), state, files, committer=_PlainCommitter(state))

    assert len(state.commits) == 1
    assert outcome.commit_sha == state.head


async def test_failed_later_batch_keeps_checkpoint_and_rerun_finishes_remaining(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    state = _RemoteState(fail_once_before=1)
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt', 'd.txt'])

    with pytest.raises(RuntimeError, match='injected commit failure'):
        await _upload(_config(), state, files)
    # 首批已真实提交；失败批次及后续没有伪成功，也没有额外临时状态。
    assert len(state.commits) == 1
    assert set(state.entries) == {'a.txt', 'b.txt'}
    assert state.head == f'{1:040x}'

    resumed, _ = await _upload(_config(), state, files)
    assert len(state.commits) == 2
    assert [item.path for item in state.commits[-1].files] == ['c.txt', 'd.txt']
    assert set(state.entries) == set(files)
    assert resumed.commit_sha == state.head
    assert resumed.base_commit == f'{1:040x}'
    assert resumed.branch_created is False


async def test_missing_local_file_error_from_producer_reaches_caller(tmp_path):
    state = _RemoteState()
    files = _files(tmp_path, ['exists.txt'])
    files['missing.txt'] = tmp_path / 'missing.txt'

    with pytest.raises(ValueError, match='本地文件不存在'):
        await _upload(_config(), state, files)
    assert state.commits == []
    assert state.head is None


async def test_replace_cleanup_finished_before_failure_rerun_does_not_delete_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    state = _RemoteState(
        head='a' * 40,
        entries={'stale.txt': RemoteTreeEntry('stale.txt', 0o100644, '3' * 40)},
        fail_once_before=1,
    )
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt'])

    with pytest.raises(RuntimeError, match='injected commit failure'):
        await _upload(_config(), state, files)
    assert [request.mode for request in state.commits] == ['commit']
    assert set(state.entries) == {'a.txt', 'b.txt'}

    resumed, _ = await _upload(_config(), state, files)
    assert [request.mode for request in state.commits] == ['commit', 'overlay']
    assert [item.path for item in state.commits[-1].files] == ['c.txt']
    assert set(state.entries) == set(files)
    # 重跑的基准是本次调用开始时的目标头（首个检查点），不是最初被替换的历史头。
    assert resumed.base_commit == f'{1:040x}'


def test_batch_planner_respects_regular_payload_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_REGULAR_BYTES', 8)
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt'], prefix=b'12345')
    pairs = list(files.items())
    batches = _plan_batches(pairs, _config().effective_lfs_patterns, 1024 * 1024)

    assert [[path for path, _ in batch] for batch in batches] == [['a.txt'], ['b.txt'], ['c.txt']]


def test_lfs_files_do_not_consume_regular_payload_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_REGULAR_BYTES', 1)
    files = _files(tmp_path, ['a.txt'], prefix=b'abc')
    images = _files(tmp_path, ['a.png', 'b.png'], prefix=b'large-lfs-entity-')
    pairs = [*files.items(), *images.items()]
    batches = _plan_batches(pairs, _config().effective_lfs_patterns, 1024 * 1024)

    # 普通文件单独一批；两个 LFS 路径不计入普通载荷预算。
    assert [[path for path, _ in batch] for batch in batches] == [['a.txt'], ['a.png', 'b.png']]


# ---------------------------------------------------------------------------
# continue_on_file_error 组合：分批检查点仍然提交成功子集且最终树与单提交一致
# ---------------------------------------------------------------------------


async def test_tolerant_batched_commit_failure_matches_success_subset_and_cleans_old(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    state = _RemoteState(
        head='a' * 40,
        entries={
            'stale.txt': RemoteTreeEntry('stale.txt', 0o100644, '1' * 40),
            'a.txt': RemoteTreeEntry('a.txt', 0o100644, '2' * 40),
        },
    )
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt', 'd.txt'])
    files['b.txt'] = tmp_path / 'missing-b.txt'

    outcome, _ = await _upload(_config(), state, files, continue_on_file_error=True)

    assert [f.path for f in outcome.failures] == ['b.txt']
    assert isinstance(outcome.failures[0].error, ValueError)
    assert [request.mode for request in state.commits] == ['commit', 'overlay']
    assert set(state.entries) == {'a.txt', 'c.txt', 'd.txt'}
    assert outcome.commit_sha == state.head
    assert outcome.base_commit == 'a' * 40
    assert outcome.branch_created is False


async def test_tolerant_batched_commit_all_failed_commits_empty_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    state = _RemoteState(
        head='a' * 40,
        entries={'old.txt': RemoteTreeEntry('old.txt', 0o100644, '1' * 40)},
    )
    files = {'a.txt': tmp_path / 'missing-a.txt', 'b.txt': tmp_path / 'missing-b.txt'}

    outcome, _ = await _upload(_config(), state, files, continue_on_file_error=True)

    assert [f.path for f in outcome.failures] == ['a.txt', 'b.txt']
    assert len(state.commits) == 1
    request = state.commits[0]
    assert request.mode == 'commit'
    assert request.files == ()
    assert request.policy is GitattributesPolicy.NONE
    assert state.entries == {}
    assert outcome.commit_sha == state.head != 'a' * 40
    assert outcome.base_commit == 'a' * 40


async def test_tolerant_batched_overlay_existing_all_failed_creates_unchanged_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    old_entry = RemoteTreeEntry('old.txt', 0o100644, '1' * 40)
    state = _RemoteState(head='a' * 40, entries={'old.txt': old_entry})
    files = {'missing.txt': tmp_path / 'missing.txt'}

    outcome, _ = await _upload(_config(), state, files, mode='overlay', continue_on_file_error=True)

    assert [f.path for f in outcome.failures] == ['missing.txt']
    assert len(state.commits) == 1
    assert state.commits[0].mode == 'overlay'
    assert state.commits[0].files == ()
    assert state.commits[0].policy is GitattributesPolicy.NONE
    assert state.entries == {'old.txt': old_entry}
    assert outcome.commit_sha == state.head != 'a' * 40
    assert outcome.base_commit == 'a' * 40
    assert outcome.branch_created is False


async def test_tolerant_batched_overlay_missing_branch_all_failed_creates_empty_root(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    state = _RemoteState()
    files = {'missing.txt': tmp_path / 'missing.txt'}

    outcome, _ = await _upload(_config(), state, files, mode='overlay', continue_on_file_error=True)

    assert [f.path for f in outcome.failures] == ['missing.txt']
    assert len(state.commits) == 1
    assert state.commits[0].mode == 'overlay'
    assert state.commits[0].files == ()
    assert state.entries == {}
    assert outcome.commit_sha == state.head
    assert outcome.base_commit is None
    assert outcome.branch_created is True


async def test_tolerant_batched_overlay_partial_failure_keeps_old_and_adds_successes(tmp_path, monkeypatch):
    monkeypatch.setattr(batched, '_MAX_BATCH_FILES', 2)
    old_entry = RemoteTreeEntry('old.txt', 0o100644, '1' * 40)
    state = _RemoteState(head='a' * 40, entries={'old.txt': old_entry})
    files = _files(tmp_path, ['a.txt', 'b.txt', 'c.txt'])
    files['b.txt'] = tmp_path / 'missing-b.txt'

    outcome, _ = await _upload(_config(), state, files, mode='overlay', continue_on_file_error=True)

    assert [f.path for f in outcome.failures] == ['b.txt']
    assert [request.mode for request in state.commits] == ['overlay', 'overlay']
    assert set(state.entries) == {'old.txt', 'a.txt', 'c.txt'}
    assert outcome.base_commit == 'a' * 40
    assert outcome.branch_created is False
