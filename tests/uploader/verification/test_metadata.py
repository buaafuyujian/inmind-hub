from __future__ import annotations

import pytest

from inmind_hub.committer.base import RemoteTreeEntry
from inmind_hub.errors import BranchChanged, PublishResultUnknown, RemoteVerificationError, RepositoryError
from inmind_hub.uploader.verification.landing import LandingResolver
from inmind_hub.uploader.verification.metadata import MetadataVerifier

from .support import ScriptedGraph, ScriptedProbe, TreeStub, git_blob_sha, make_context


async def test_metadata_accepts_descendant_and_compares_tree_of_candidate():
    context = make_context(content=b'data')
    probe = ScriptedProbe(False)
    graph = ScriptedGraph(True)
    tree = TreeStub((RemoteTreeEntry('note.txt', 0o100644, git_blob_sha(b'data')),))
    verifier = MetadataVerifier(LandingResolver(probe, graph), tree)

    await verifier.verify(context)

    assert graph.calls == [('owner/repo', 'main', 'c' * 40)]
    assert tree.calls == [('owner/repo', 'c' * 40)]


@pytest.mark.parametrize('state', ['not_landed', 'unknown'])
async def test_metadata_does_not_read_tree_without_landing_proof(state):
    probe = ScriptedProbe(False if state == 'not_landed' else None)
    tree = TreeStub()
    verifier = MetadataVerifier(LandingResolver(probe), tree)
    error = BranchChanged if state == 'not_landed' else PublishResultUnknown

    with pytest.raises(error):
        await verifier.verify(make_context())
    assert tree.calls == []


@pytest.mark.parametrize(
    'entries',
    [(), (RemoteTreeEntry('note.txt', 0o100644, 'f' * 40),), (RemoteTreeEntry('extra', 0o100644, 'f' * 40),)],
)
async def test_metadata_mismatch_is_uniform_verification_error(entries):
    verifier = MetadataVerifier(LandingResolver(ScriptedProbe(True)), TreeStub(entries))
    with pytest.raises(RemoteVerificationError) as info:
        await verifier.verify(make_context())
    assert info.value.retryable is False


async def test_metadata_read_failure_is_sanitized():
    verifier = MetadataVerifier(LandingResolver(ScriptedProbe(True)), TreeStub(error=RepositoryError('token secret')))
    with pytest.raises(RemoteVerificationError) as info:
        await verifier.verify(make_context())
    assert str(info.value) == '远端提交内容核验失败'
    assert info.value.__cause__ is None
