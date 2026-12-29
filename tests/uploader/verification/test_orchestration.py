from __future__ import annotations

from pathlib import Path

import pytest

from inmind_hub._composition import create_remote_verifier
from inmind_hub.committer.base import CommitOutcome
from inmind_hub.committer.dulwich_git import DulwichCommitter
from inmind_hub.config import HubConfig, RemoteVerifyLevel
from inmind_hub.errors import PublishResultUnknown, RemoteVerificationError
from inmind_hub.uploader import upload_files
from inmind_hub.uploader.core import UploadArtifact
from inmind_hub.uploader.orchestrate import _verification_context


class GraphBackend:
    def __init__(self, reachable=True):
        self.reachable = reachable
        self.graph_calls = []
        self.parent_calls = []

    def lfs_batch_url(self, repo):
        return None

    def lfs_auth_headers(self):
        return {}

    async def head_equals(self, repo, branch, sha):
        return False

    async def commit_parent(self, repo, sha):
        self.parent_calls.append((repo, sha))
        return 'base' + '0' * 36

    async def commit_is_reachable(self, repo, branch, candidate):
        self.graph_calls.append((repo, branch, candidate))
        return self.reachable


class ScriptedCommitter:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def commit(self, request):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


CANDIDATE = 'c' * 40
EXPECTED = (('note.txt', 'a' * 40),)


async def _upload(tmp_path, backend, committer, config=None):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'note')
    return await upload_files(
        config
        or HubConfig(base_url='http://unused.invalid', token='tk', connect_timeout=1, read_timeout=1).resolve(env={}),
        'owner/repo',
        'out',
        'publish',
        'tester',
        'tester@example.invalid',
        {'note.txt': local},
        committer=committer,
        backend=backend,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ('reachable', 'calls', 'error'),
    [(True, 1, None), (False, 2, None), (None, 1, PublishResultUnknown)],
)
async def test_unknown_push_result_uses_real_graph_for_all_levels_including_off(tmp_path, reachable, calls, error):
    backend = GraphBackend(reachable)
    committer = ScriptedCommitter(
        [
            PublishResultUnknown(candidate_commit=CANDIDATE, expected_blobs=EXPECTED),
            CommitOutcome(CANDIDATE, 'base' + '0' * 36, created=False, expected_blobs=EXPECTED),
        ]
    )

    if error is None:
        outcome = await _upload(tmp_path, backend, committer)
        assert outcome.commit_sha == CANDIDATE
    else:
        with pytest.raises(error):
            await _upload(tmp_path, backend, committer)
    assert committer.calls == calls
    assert len(backend.graph_calls) == 1
    if reachable is True:
        assert backend.parent_calls == [('owner/repo', CANDIDATE)]


def _artifact(path: str, *, size: int = 10, sha: str = 'a' * 64, lfs: bool = True) -> UploadArtifact:
    return UploadArtifact(Path('unused') / path, path, size, sha, lfs)


def test_context_uses_frozen_tree_and_deduplicates_all_lfs_oids_including_zero_put():
    outcome = CommitOutcome(
        CANDIDATE,
        None,
        True,
        expected_blobs=(('.gitattributes', '0' * 40), ('a.bin', '1' * 40), ('b.bin', '2' * 40), ('c.txt', '3' * 40)),
    )
    artifacts = [
        _artifact('a.bin'),
        _artifact('b.bin'),
        _artifact('c.txt', size=3, sha='', lfs=False),
    ]
    context = _verification_context('owner/repo', 'out', outcome, artifacts)

    assert tuple(item.path for item in context.expected_tree) == ('.gitattributes', 'a.bin', 'b.bin', 'c.txt')
    assert tuple(item.path for item in context.expected_files) == ('a.bin', 'b.bin', 'c.txt')
    assert [(item.oid, item.size) for item in context.lfs_objects] == [('a' * 64, 10)]


def test_context_rejects_missing_expected_identity_or_conflicting_oid_size():
    outcome = CommitOutcome(CANDIDATE, None, True, expected_blobs=(('a.bin', '1' * 40),))
    with pytest.raises(RemoteVerificationError):
        _verification_context('o/r', 'out', outcome, [_artifact('missing.bin')])
    with pytest.raises(RemoteVerificationError):
        _verification_context(
            'o/r',
            'out',
            outcome,
            [_artifact('a.bin', size=10), _artifact('a.bin', size=11)],
        )


class CapabilityBackend(GraphBackend):
    def remote_tree(self, repo, commit):
        return ()

    async def read_commit_blobs(self, repo, commit, paths):
        return {}

    async def verify_lfs_object(self, repo, oid, size):
        return None


@pytest.mark.parametrize(
    ('level', 'class_name'),
    [
        (RemoteVerifyLevel.OFF, 'OffVerifier'),
        (RemoteVerifyLevel.METADATA, 'MetadataVerifier'),
        (RemoteVerifyLevel.BLOB_CONTENT, 'BlobContentVerifier'),
        (RemoteVerifyLevel.FULL, 'FullVerifier'),
    ],
)
def test_composition_maps_four_levels_without_concrete_gitea_dependency(level, class_name):
    config = HubConfig(base_url='http://test.invalid', token='tk', verify_remote=level).resolve(env={})
    verifier = create_remote_verifier(config, backend=CapabilityBackend())  # type: ignore[arg-type]
    assert type(verifier).__name__ == class_name


class GraphOnlyBackend(GraphBackend):
    pass


def test_capabilities_rejected_before_network_for_requested_depth():
    def config(level):
        return HubConfig(base_url='http://test.invalid', token='tk', verify_remote=level).resolve(env={})

    with pytest.raises(ValueError, match='CommitGraphProvider'):
        create_remote_verifier(config(RemoteVerifyLevel.METADATA), backend=object())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='remote_tree'):
        create_remote_verifier(config(RemoteVerifyLevel.METADATA), backend=GraphOnlyBackend())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='GitObjectProvider'):
        create_remote_verifier(config(RemoteVerifyLevel.BLOB_CONTENT), backend=GraphOnlyBackend())  # type: ignore[arg-type]


def test_full_requires_lfs_capability():
    config = HubConfig(base_url='http://test.invalid', token='tk', verify_remote=RemoteVerifyLevel.FULL).resolve(env={})

    class GraphAndGit(GraphBackend):
        async def read_commit_blobs(self, repo, commit, paths):
            return {}

    with pytest.raises(ValueError, match='LfsObjectProvider'):
        create_remote_verifier(config, backend=GraphAndGit())  # type: ignore[arg-type]


class ReuseCommitter(DulwichCommitter):
    """内置类型替身：直接返回与 HEAD 相同的复用结果，不访问真实后端。"""

    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = 0

    def commit(self, request):
        self.calls += 1
        return self.outcome


class ReuseBackend(CapabilityBackend):
    def __init__(self):
        super().__init__()
        self.calls: list[str] = []

    async def commit_is_reachable(self, repo, branch, candidate):
        self.calls.append('graph')
        raise AssertionError('复用命中后不应调用提交图核验')

    async def read_commit_blobs(self, repo, commit, paths):
        self.calls.append('blobs')
        raise AssertionError('复用命中后不应读取 blob')

    async def verify_lfs_object(self, repo, oid, size):
        self.calls.append('lfs')
        raise AssertionError('复用命中后不应回读 LFS')


async def test_reused_existing_commit_skips_all_verification_even_full(tmp_path):
    config = HubConfig(
        base_url='http://unused.invalid',
        token='tk',
        connect_timeout=1,
        read_timeout=1,
        reuse_identical_commit=True,
        verify_remote=RemoteVerifyLevel.FULL,
    ).resolve(env={})
    backend = ReuseBackend()
    committer = ReuseCommitter(CommitOutcome(CANDIDATE, CANDIDATE, created=False, expected_blobs=EXPECTED))

    outcome = await _upload(tmp_path, backend, committer, config)

    assert outcome.commit_sha == outcome.base_commit == CANDIDATE
    assert outcome.branch_created is False
    assert committer.calls == 1
    assert backend.calls == []


async def test_custom_committer_rejected_before_writes_when_reuse_requested(tmp_path):
    config = HubConfig(
        base_url='http://unused.invalid',
        token='tk',
        connect_timeout=1,
        read_timeout=1,
        reuse_identical_commit=True,
    ).resolve(env={})
    committer = ScriptedCommitter([CommitOutcome(CANDIDATE, CANDIDATE, created=False, expected_blobs=EXPECTED)])
    backend = CapabilityBackend()

    with pytest.raises(ValueError, match='reuse_identical_commit'):
        await _upload(tmp_path, backend, committer, config)
    assert committer.calls == 0


async def test_builtin_reuse_requires_backend_remote_tree_before_writes(tmp_path):
    config = HubConfig(
        base_url='http://unused.invalid',
        token='tk',
        connect_timeout=1,
        read_timeout=1,
        reuse_identical_commit=True,
    ).resolve(env={})
    committer = ReuseCommitter(CommitOutcome(CANDIDATE, CANDIDATE, created=False, expected_blobs=EXPECTED))
    backend = GraphBackend()

    with pytest.raises(ValueError, match='remote_tree'):
        await _upload(tmp_path, backend, committer, config)  # type: ignore[arg-type]
    assert committer.calls == 0
