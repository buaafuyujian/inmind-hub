from __future__ import annotations

import hashlib

from inmind_hub.uploader.verification.base import (
    ExpectedFile,
    ExpectedLfsObject,
    VerificationContext,
)


def git_blob_sha(content: bytes) -> str:
    return hashlib.sha1(f'blob {len(content)}\0'.encode() + content).hexdigest()


def make_context(
    *,
    content: bytes = b'hello\n',
    path: str = 'note.txt',
    lfs: tuple[ExpectedLfsObject, ...] = (),
    branch: str = 'main',
) -> VerificationContext:
    expected = ExpectedFile(path, git_blob_sha(content))
    return VerificationContext(
        repo='owner/repo',
        branch=branch,
        candidate_commit='c' * 40,
        expected_tree=(expected,),
        expected_files=(expected,),
        lfs_objects=lfs,
    )


class ScriptedProbe:
    def __init__(self, result=True, *, error: Exception | None = None):
        self.result = result
        self.error = error
        self.calls: list[tuple[str, str, str]] = []

    async def head_equals(self, repo, branch, sha):
        self.calls.append((repo, branch, sha))
        if self.error is not None:
            raise self.error
        return self.result

    async def commit_parent(self, repo, sha):
        return 'b' * 40


class ScriptedGraph:
    def __init__(self, result=True, *, error: Exception | None = None):
        self.result = result
        self.error = error
        self.calls: list[tuple[str, str, str]] = []

    async def commit_is_reachable(self, repo, branch, candidate):
        self.calls.append((repo, branch, candidate))
        if self.error is not None:
            raise self.error
        return self.result


class TreeStub:
    def __init__(self, entries=(), *, error: Exception | None = None):
        self.entries = entries
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def remote_tree(self, repo, commit):
        self.calls.append((repo, commit))
        if self.error is not None:
            raise self.error
        return self.entries


class ObjectStub:
    def __init__(self, blobs=None, *, error: Exception | None = None):
        self.blobs = blobs or {}
        self.error = error
        self.calls: list[tuple[str, str, tuple[str, ...]]] = []

    async def read_commit_blobs(self, repo, commit, paths):
        self.calls.append((repo, commit, tuple(paths)))
        if self.error is not None:
            raise self.error
        return self.blobs


class LfsStub:
    def __init__(self, *, error: Exception | None = None):
        self.error = error
        self.calls: list[tuple[str, str, int]] = []

    async def verify_lfs_object(self, repo, oid, size):
        self.calls.append((repo, oid, size))
        if self.error is not None:
            raise self.error
