from __future__ import annotations

from inmind_hub.uploader.verification.off import OffVerifier

from .support import make_context


async def test_off_does_nothing():
    assert await OffVerifier().verify(make_context()) is None
