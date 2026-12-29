"""OFF：不做额外远端核验。"""

from __future__ import annotations

from .base import RemoteVerifier, VerificationContext


class OffVerifier(RemoteVerifier):
    async def verify(self, context: VerificationContext) -> None:
        return None
