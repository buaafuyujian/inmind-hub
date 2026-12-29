from __future__ import annotations

import pytest

from inmind_hub.errors import RemoteVerificationError, RepositoryError
from inmind_hub.uploader.verification.base import ExpectedLfsObject
from inmind_hub.uploader.verification.blob_content import BlobContentVerifier
from inmind_hub.uploader.verification.full import FullVerifier
from inmind_hub.uploader.verification.landing import LandingResolver

from .support import LfsStub, ObjectStub, ScriptedProbe, make_context


async def test_full_verifies_real_git_content_then_each_unique_lfs_object_in_context():
    context = make_context(
        content=b'pointer bytes',
        lfs=(ExpectedLfsObject('a' * 64, 10), ExpectedLfsObject('b' * 64, 20)),
    )
    objects = ObjectStub({'note.txt': b'pointer bytes'})
    lfs = LfsStub()
    verifier = FullVerifier(
        BlobContentVerifier(LandingResolver(ScriptedProbe(True)), objects),
        lfs,
    )

    await verifier.verify(context)

    assert lfs.calls == [('owner/repo', 'a' * 64, 10), ('owner/repo', 'b' * 64, 20)]


async def test_full_lfs_readback_failure_is_uniform_and_sanitized():
    context = make_context(lfs=(ExpectedLfsObject('a' * 64, 10),))
    verifier = FullVerifier(
        BlobContentVerifier(LandingResolver(ScriptedProbe(True)), ObjectStub({'note.txt': b'hello\n'})),
        LfsStub(error=RepositoryError('signed-url-secret')),
    )
    with pytest.raises(RemoteVerificationError) as info:
        await verifier.verify(context)
    assert str(info.value) == '远端提交内容核验失败'
    assert info.value.__cause__ is None


async def test_full_does_not_download_lfs_when_git_content_fails():
    context = make_context(lfs=(ExpectedLfsObject('a' * 64, 10),))
    lfs = LfsStub()
    verifier = FullVerifier(
        BlobContentVerifier(LandingResolver(ScriptedProbe(True)), ObjectStub({'note.txt': b'wrong'})),
        lfs,
    )

    with pytest.raises(RemoteVerificationError):
        await verifier.verify(context)
    assert lfs.calls == []
