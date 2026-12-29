from __future__ import annotations

import hashlib

import pytest

from inmind_hub.errors import BranchChanged, PublishResultUnknown, RemoteVerificationError, RepositoryError
from inmind_hub.uploader.verification.base import ExpectedFile, VerificationContext
from inmind_hub.uploader.verification.blob_content import BlobContentVerifier
from inmind_hub.uploader.verification.landing import LandingResolver

from .support import ObjectStub, ScriptedGraph, ScriptedProbe, make_context


async def test_blob_content_reads_only_candidate_paths_and_accepts_descendant():
    content = b'actual bytes'
    context = make_context(content=content)
    objects = ObjectStub({'note.txt': content})
    verifier = BlobContentVerifier(LandingResolver(ScriptedProbe(False), ScriptedGraph(True)), objects)

    await verifier.verify(context)

    assert objects.calls == [('owner/repo', 'c' * 40, ('note.txt',))]


async def test_blob_content_verifies_sha256_object_format():
    content = b'sha256'
    sha = hashlib.sha256(f'blob {len(content)}\0'.encode() + content).hexdigest()
    expected = ExpectedFile('note.txt', sha)
    context = VerificationContext('o/r', 'main', 'c' * 40, (expected,), (expected,))
    verifier = BlobContentVerifier(LandingResolver(ScriptedProbe(True)), ObjectStub({'note.txt': content}))

    await verifier.verify(context)


@pytest.mark.parametrize(
    'blobs',
    [{}, {'note.txt': b'wrong'}, {'note.txt': 'not bytes'}, {'other': b'hello\n'}],
)
async def test_blob_missing_or_mismatched_content_fails_uniformly(blobs):
    verifier = BlobContentVerifier(LandingResolver(ScriptedProbe(True)), ObjectStub(blobs))
    with pytest.raises(RemoteVerificationError):
        await verifier.verify(make_context())


async def test_blob_read_failure_is_sanitized():
    verifier = BlobContentVerifier(
        LandingResolver(ScriptedProbe(True)), ObjectStub(error=RepositoryError('signed-url-secret'))
    )
    with pytest.raises(RemoteVerificationError) as info:
        await verifier.verify(make_context())
    assert str(info.value) == '远端提交内容核验失败'
    assert info.value.__cause__ is None


@pytest.mark.parametrize('state', ['not_landed', 'unknown'])
async def test_blob_content_checks_landing_before_reading_objects(state):
    probe = ScriptedProbe(False if state == 'not_landed' else None)
    objects = ObjectStub({'note.txt': b'hello\n'})
    verifier = BlobContentVerifier(LandingResolver(probe), objects)
    error = BranchChanged if state == 'not_landed' else PublishResultUnknown
    with pytest.raises(error):
        await verifier.verify(make_context())
    assert objects.calls == []
