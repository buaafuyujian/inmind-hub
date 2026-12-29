"""可选上传远端核验的编排、恢复和能力边界。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from inmind_hub.committer import CommitOutcome, DulwichCommitter, RemoteTreeEntry
from inmind_hub.config import HubConfig
from inmind_hub.errors import GiteaBaseBranchChanged, InmindExportResultUnknown, RemoteVerificationError
from inmind_hub.uploader.orchestrate import upload_files

REPO = 'owner/repo'
BRANCH = 'dataset/v1'
CANDIDATE = 'c' * 40
BASE = 'b' * 40
EXPECTED = (('note.txt', 'a' * 40),)


class FakeDulwichCommitter(DulwichCommitter):
    """只替代提交动作；构树类型仍走内置核验能力。"""

    def __init__(self, script, on_commit=None):
        self.script = list(script)
        self.calls = 0
        self.on_commit = on_commit

    def commit(self, request):
        self.calls += 1
        if self.on_commit is not None:
            self.on_commit()
        result = self.script.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeBackend:
    def __init__(self, entries=EXPECTED):
        self.entries = entries
        self.tree_calls = []

    def lfs_batch_url(self, repo):
        return None

    def lfs_auth_headers(self):
        return {}

    def remote_tree(self, repo, commit):
        self.tree_calls.append((repo, commit))
        return tuple(RemoteTreeEntry(path=path, mode=0o100644, sha=sha) for path, sha in self.entries)

    async def commit_is_reachable(self, repo, branch, candidate):
        return True


class FakeProbe:
    def __init__(self, landed=True):
        self.landed = landed
        self.head_calls = []

    async def head_equals(self, repo, branch, sha):
        self.head_calls.append((repo, branch, sha))
        return self.landed

    async def commit_parent(self, repo, sha):
        return BASE


def _config(server, verify=True):
    return HubConfig(base_url=server.url_for('/'), token='tk', verify_remote=verify).resolve(env={})


def _outcome(expected=EXPECTED):
    return CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True, expected_blobs=expected)


async def _upload(server, tmp_path, *, committer, backend, probe, verify=True):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    return await upload_files(
        _config(server, verify),
        REPO,
        BRANCH,
        '核验上传',
        'tester',
        'tester@example.com',
        {'note.txt': local},
        committer=committer,
        probe=probe,
        backend=backend,
    )


async def test_remote_verification_compares_candidate_tree(httpserver, tmp_path):
    backend = FakeBackend()
    probe = FakeProbe()
    outcome = await _upload(
        httpserver,
        tmp_path,
        committer=FakeDulwichCommitter([_outcome()]),
        backend=backend,
        probe=probe,
    )

    assert outcome.commit_sha == CANDIDATE
    assert probe.head_calls == [(REPO, BRANCH, CANDIDATE)]
    assert backend.tree_calls == [(REPO, CANDIDATE)]


async def test_recovered_candidate_uses_frozen_blobs_without_rereading_source(httpserver, tmp_path):
    backend = FakeBackend()
    probe = FakeProbe()
    error = InmindExportResultUnknown(candidate_commit=CANDIDATE, expected_blobs=EXPECTED)
    committer = FakeDulwichCommitter([error], on_commit=lambda: local.write_bytes(b'changed after upload\n'))
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    reads = 0
    real_read_bytes = type(local).read_bytes

    def counted_read(self):
        nonlocal reads
        reads += 1
        return real_read_bytes(self)

    with patch.object(Path, 'read_bytes', counted_read):
        outcome = await upload_files(
            _config(httpserver),
            REPO,
            BRANCH,
            '恢复核验',
            'tester',
            'tester@example.com',
            {'note.txt': local},
            committer=committer,
            probe=probe,
            backend=backend,
        )
        # 首次构树允许读源文件；candidate 恢复后的远端核验不得再次读取。
        assert reads == 0
        local.write_bytes(b'changed after upload\n')

    assert outcome.commit_sha == CANDIDATE
    assert committer.calls == 1
    assert len(probe.head_calls) == 2  # 恢复确认一次，最终核验一次。
    assert backend.tree_calls == [(REPO, CANDIDATE)]


async def test_verify_disabled_adds_no_remote_calls(httpserver, tmp_path):
    backend = FakeBackend()
    probe = FakeProbe()
    await _upload(
        httpserver,
        tmp_path,
        committer=FakeDulwichCommitter([_outcome()]),
        backend=backend,
        probe=probe,
        verify=False,
    )

    assert probe.head_calls == []
    assert backend.tree_calls == []


@pytest.mark.parametrize('landed', [False, None])
async def test_head_changed_or_unknown_never_reads_tree(httpserver, tmp_path, landed):
    backend = FakeBackend()
    expected = GiteaBaseBranchChanged if landed is False else InmindExportResultUnknown
    with pytest.raises(expected) as info:
        await _upload(
            httpserver,
            tmp_path,
            committer=FakeDulwichCommitter([_outcome()]),
            backend=backend,
            probe=FakeProbe(landed=landed),
        )

    if landed is None:
        assert info.value.candidate_commit == CANDIDATE
        assert info.value.expected_blobs == EXPECTED
    assert backend.tree_calls == []


@pytest.mark.parametrize(
    'entries',
    [
        (),
        EXPECTED + (('extra.txt', 'b' * 40),),
        (('note.txt', 'b' * 40),),
    ],
)
async def test_remote_tree_differences_are_rejected(httpserver, tmp_path, entries):
    with pytest.raises(RemoteVerificationError):
        await _upload(
            httpserver,
            tmp_path,
            committer=FakeDulwichCommitter([_outcome()]),
            backend=FakeBackend(entries),
            probe=FakeProbe(),
        )


async def test_custom_committer_with_capable_backend_is_supported(httpserver, tmp_path):
    class CustomCommitter:
        def __init__(self):
            self.calls = 0

        def supports_mode(self, mode):
            return True

        def commit(self, request):
            self.calls += 1
            return _outcome()

    committer = CustomCommitter()
    outcome = await _upload(
        httpserver,
        tmp_path,
        committer=committer,
        backend=FakeBackend(),
        probe=FakeProbe(),
    )
    assert committer.calls == 1
    assert outcome.commit_sha == CANDIDATE


async def test_backend_without_verification_capability_fails_before_commit(httpserver, tmp_path):
    committer = FakeDulwichCommitter([_outcome()])
    with pytest.raises(ValueError, match='CommitGraphProvider'):
        await _upload(httpserver, tmp_path, committer=committer, backend=object(), probe=FakeProbe())
    assert committer.calls == 0
