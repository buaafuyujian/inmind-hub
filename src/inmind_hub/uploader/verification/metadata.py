"""METADATA：确认候选提交已落地，再核对它的远端树元数据。"""

from __future__ import annotations

import asyncio

from ...committer.base import RemoteTreeRepoApi
from ...errors import InmindHubError
from .base import RemoteVerifier, VerificationContext
from .landing import LandingResolver, content_verification_error, require_landed


class MetadataVerifier(RemoteVerifier):
    def __init__(self, landing: LandingResolver, tree_reader: RemoteTreeRepoApi):
        self._landing = landing
        self._tree_reader = tree_reader

    async def verify(self, context: VerificationContext) -> None:
        state = await self._landing.resolve(context.repo, context.branch, context.candidate_commit)
        expected_blobs = tuple((entry.path, entry.git_blob_sha) for entry in context.expected_tree)
        require_landed(state, context.candidate_commit, expected_blobs=expected_blobs)
        try:
            entries = await asyncio.to_thread(self._tree_reader.remote_tree, context.repo, context.candidate_commit)
        except InmindHubError:
            raise content_verification_error() from None
        actual = tuple(sorted((entry.path, entry.sha) for entry in entries))
        expected = tuple(sorted((entry.path, entry.git_blob_sha) for entry in context.expected_tree))
        if actual != expected:
            raise content_verification_error()
