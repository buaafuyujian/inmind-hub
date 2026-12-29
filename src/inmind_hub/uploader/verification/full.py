"""FULL：真实 Git 内容核验后，回读本次清单的全部唯一 LFS 实体。"""

from __future__ import annotations

from ...errors import InmindHubError
from ...providers.base import LfsObjectProvider
from .base import RemoteVerifier, VerificationContext
from .blob_content import BlobContentVerifier
from .landing import content_verification_error


class FullVerifier(RemoteVerifier):
    def __init__(self, git_content: BlobContentVerifier, lfs_objects: LfsObjectProvider):
        self._git_content = git_content
        self._lfs_objects = lfs_objects

    async def verify(self, context: VerificationContext) -> None:
        await self._git_content.verify(context)
        for item in context.lfs_objects:
            try:
                await self._lfs_objects.verify_lfs_object(context.repo, item.oid, item.size)
            except InmindHubError:
                raise content_verification_error() from None
