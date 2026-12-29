"""BLOB_CONTENT：读取候选提交的真实 Git blob 并核对内容身份。"""

from __future__ import annotations

import hashlib

from ...errors import InmindHubError
from ...providers.base import GitObjectProvider
from .base import RemoteVerifier, VerificationContext
from .landing import LandingResolver, content_verification_error, require_landed


def _git_blob_id(content: bytes, expected_sha: str) -> str:
    digest = hashlib.sha256() if len(expected_sha) == 64 else hashlib.sha1()
    digest.update(f'blob {len(content)}\0'.encode())
    digest.update(content)
    return digest.hexdigest()


class BlobContentVerifier(RemoteVerifier):
    def __init__(self, landing: LandingResolver, objects: GitObjectProvider):
        self._landing = landing
        self._objects = objects

    async def verify(self, context: VerificationContext) -> None:
        state = await self._landing.resolve(context.repo, context.branch, context.candidate_commit)
        expected_blobs = tuple((entry.path, entry.git_blob_sha) for entry in context.expected_tree)
        require_landed(state, context.candidate_commit, expected_blobs=expected_blobs)
        paths = tuple(item.path for item in context.expected_files)
        try:
            blobs = await self._objects.read_commit_blobs(context.repo, context.candidate_commit, paths)
        except InmindHubError:
            raise content_verification_error() from None
        for expected in context.expected_files:
            content = blobs.get(expected.path)
            if not isinstance(content, bytes) or _git_blob_id(content, expected.git_blob_sha) != expected.git_blob_sha:
                raise content_verification_error()
