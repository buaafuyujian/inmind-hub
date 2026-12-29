from __future__ import annotations

import pytest
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import MemoryRepo

from inmind_hub.errors import RepositoryError
from inmind_hub.git_object_reader import DulwichRemoteGitReader


def _commit_objects():
    store = MemoryRepo().object_store
    blobs = {
        'note.txt': Blob.from_string(b'root file'),
        'dir': Blob.from_string(b'data'),
        'link': Blob.from_string(b'target'),
    }
    for blob in blobs.values():
        store.add_object(blob)
    nested = Tree()
    nested.add(b'data.bin', 0o100755, blobs['dir'].id)
    store.add_object(nested)
    root = Tree()
    root.add(b'note.txt', 0o100644, blobs['note.txt'].id)
    root.add(b'dir', 0o040000, nested.id)
    root.add(b'link', 0o120000, blobs['link'].id)
    store.add_object(root)
    commit = Commit()
    commit.tree = root.id
    commit.author = commit.committer = b'Tester <t@example.invalid>'
    commit.author_time = commit.commit_time = 1
    commit.author_timezone = commit.commit_timezone = 0
    commit.message = b'test'
    store.add_object(commit)
    return commit, tuple([commit, *blobs.values(), nested, root])


class FakeFetchClient:
    def __init__(self, objects=(), error=None):
        self.objects = objects
        self.error = error
        self.calls = []

    def fetch(self, path, target, determine_wants, depth=None):
        refs = {b'refs/heads/main': self.objects[0].id} if self.objects else {}
        wants = determine_wants(refs, depth)
        self.calls.append((path, wants, depth))
        if self.error is not None:
            raise self.error
        for obj in self.objects:
            target.object_store.add_object(obj)


def _reader(client):
    calls = []

    def factory(repo):
        calls.append(repo)
        return client, '/owner/repo.git'

    return DulwichRemoteGitReader(factory), calls


def test_reads_named_regular_blobs_from_immutable_commit_only():
    commit, objects = _commit_objects()
    client = FakeFetchClient(objects)
    reader, calls = _reader(client)

    result = reader.read_commit_blobs(
        'owner/repo', commit.id.decode(), ['note.txt', 'dir/data.bin', 'missing', 'note.txt']
    )

    assert result == {'note.txt': b'root file', 'dir/data.bin': b'data'}
    assert calls == ['owner/repo']
    assert client.calls == [(b'/owner/repo.git', [commit.id], 1)]


def test_non_regular_or_path_through_blob_is_not_returned():
    commit, objects = _commit_objects()
    reader, _ = _reader(FakeFetchClient(objects))
    assert reader.read_commit_blobs('owner/repo', commit.id.decode(), ['link', 'note.txt/child']) == {}


@pytest.mark.parametrize(('commit', 'paths'), [('short', ['a']), ('a' * 40, ['../escape'])])
def test_invalid_read_arguments_are_programming_errors(commit, paths):
    reader, _ = _reader(FakeFetchClient())
    with pytest.raises(ValueError):
        reader.read_commit_blobs('owner/repo', commit, paths)


@pytest.mark.parametrize('error', [ConnectionError('secret-url-token'), OSError('secret')])
def test_transport_failure_is_sanitized(error):
    commit, objects = _commit_objects()
    reader, _ = _reader(FakeFetchClient(objects, error=error))
    with pytest.raises(RepositoryError) as info:
        reader.read_commit_blobs('owner/repo', commit.id.decode(), ['note.txt'])
    assert str(info.value) == '远端 Git 对象读取失败'
    assert 'secret' not in str(info.value)
    assert info.value.__cause__ is None


def test_missing_commit_is_reported_as_read_failure():
    _, objects = _commit_objects()
    reader, _ = _reader(FakeFetchClient(objects))
    with pytest.raises(RepositoryError, match='远端 Git 对象读取失败'):
        reader.read_commit_blobs('owner/repo', 'f' * 40, ['note.txt'])
