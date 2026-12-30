"""普通文件逐文件共享缓存：阈值、内容身份、隔离与失效回退。"""

from __future__ import annotations

import hashlib
import os

import pytest
from werkzeug import Response

import inmind_hub.downloader.replacement as replacement
from inmind_hub.downloader.cache import RegularFileCache
from inmind_hub.errors import DownloadHashMismatch
from tests.downloader.support import RAW_RE, entry, git_blob_sha, make_downloader, pointer_bytes


def _serve_raw(server, payload: bytes):
    calls = []

    def handler(_request):
        calls.append(1)
        return Response(payload)

    server.expect_request(RAW_RE).respond_with_handler(handler)
    return calls


async def test_large_regular_file_fills_once_and_hits_across_targets(httpserver, tmp_path):
    payload = b'regular large content ' * 8
    calls = _serve_raw(httpserver, payload)
    cache_dir = tmp_path / 'cache'
    sha = git_blob_sha(payload)
    selected = entry('data/train.jsonl', len(payload), git_sha=sha)

    first = make_downloader(httpserver, tmp_path / 'one', cache_dir=cache_dir, cache_size_threshold=32)
    async with first:
        await first.download([selected])
    cached = RegularFileCache(cache_dir, 32, 1).object_path(sha)
    assert cached == cache_dir / 'regular' / 'files' / 'sha1' / sha[:2] / sha
    assert cached.read_bytes() == payload
    assert (tmp_path / 'one' / 'data' / 'train.jsonl').read_bytes() == payload

    second = make_downloader(httpserver, tmp_path / 'two', cache_dir=cache_dir, cache_size_threshold=32)
    async with second:
        await second.download([selected])

    assert len(calls) == 1
    assert (tmp_path / 'two' / 'data' / 'train.jsonl').read_bytes() == payload
    assert not os.path.samefile(cached, tmp_path / 'two' / 'data' / 'train.jsonl')
    assert not (cache_dir / 'objects' / sha[:2] / sha).exists()


@pytest.mark.parametrize('size', [0, 32, 33])
async def test_threshold_is_strictly_greater_and_empty_not_cached(httpserver, tmp_path, size):
    payload = b'x' * size
    calls = _serve_raw(httpserver, payload)
    cache_dir = tmp_path / 'cache'
    sha = git_blob_sha(payload)
    selected = entry('file.bin', size, git_sha=sha)
    expected_cached = size > 32

    for name in ('one', 'two'):
        downloader = make_downloader(httpserver, tmp_path / name, cache_dir=cache_dir, cache_size_threshold=32)
        async with downloader:
            await downloader.download([selected])
        assert (tmp_path / name / 'file.bin').read_bytes() == payload

    assert len(calls) == (1 if expected_cached else 2)
    assert RegularFileCache(cache_dir, 32, 1).object_path(sha).exists() is expected_cached


async def test_corrupted_cache_is_removed_and_refilled_from_remote(httpserver, tmp_path):
    payload = b'correct content ' * 8
    calls = _serve_raw(httpserver, payload)
    cache_dir = tmp_path / 'cache'
    sha = git_blob_sha(payload)
    selected = entry('file.txt', len(payload), git_sha=sha)
    first = make_downloader(httpserver, tmp_path / 'one', cache_dir=cache_dir, cache_size_threshold=1)
    async with first:
        await first.download([selected])
    cached = RegularFileCache(cache_dir, 1, 1).object_path(sha)
    cached.write_bytes(b'X' * len(payload))

    second = make_downloader(httpserver, tmp_path / 'two', cache_dir=cache_dir, cache_size_threshold=1)
    async with second:
        await second.download([selected])

    assert len(calls) == 2
    assert cached.read_bytes() == payload
    assert (tmp_path / 'two' / 'file.txt').read_bytes() == payload


async def test_no_git_sha_or_zero_threshold_empty_is_not_cached(httpserver, tmp_path):
    payload = b'x' * 64
    calls = _serve_raw(httpserver, payload)
    cache_dir = tmp_path / 'cache'
    for name in ('one', 'two'):
        downloader = make_downloader(httpserver, tmp_path / name, cache_dir=cache_dir, cache_size_threshold=0)
        async with downloader:
            await downloader.download([entry('unknown.txt', len(payload), git_sha=None)])
    assert len(calls) == 2
    assert not (cache_dir / 'regular').exists()

    assert not RegularFileCache(cache_dir, 0, 1).cacheable(0, git_blob_sha(b''))


async def test_lfs_pointer_and_entity_never_enter_regular_cache_and_lfs_dir_is_independent(httpserver, tmp_path):
    payload = b'lfs entity payload'
    pointer = pointer_bytes(payload)
    oid = hashlib.sha256(payload).hexdigest()
    httpserver.expect_request(RAW_RE).respond_with_data(pointer)
    httpserver.expect_request('/owner/repo.git/info/lfs/objects/batch').respond_with_json(
        {
            'objects': [
                {
                    'oid': oid,
                    'size': len(payload),
                    'authenticated': True,
                    'actions': {'download': {'href': httpserver.url_for('/objects/entity')}},
                }
            ]
        }
    )
    httpserver.expect_request('/objects/entity').respond_with_data(payload)
    regular_root = tmp_path / 'regular-root'
    lfs_root = tmp_path / 'lfs-root'
    downloader = make_downloader(
        httpserver,
        tmp_path / 'target',
        cache_dir=regular_root,
        cache_lfs_dir=lfs_root,
        cache_size_threshold=0,
    )
    async with downloader:
        await downloader.download([entry('data/file.png', len(pointer), git_sha=git_blob_sha(pointer))])

    assert (tmp_path / 'target' / 'data' / 'file.png').read_bytes() == payload
    assert (lfs_root / 'objects' / oid[:2] / oid).read_bytes() == payload
    assert not (regular_root / 'objects' / oid[:2] / oid).exists()
    assert not (lfs_root / 'regular').exists()
    regular = RegularFileCache(regular_root, 0, 1)
    assert not regular.object_path(git_blob_sha(pointer)).exists()
    assert not regular.object_path(oid).exists()


async def test_only_cache_lfs_dir_does_not_enable_regular_cache(httpserver, tmp_path):
    payload = b'ordinary without regular dir'
    calls = _serve_raw(httpserver, payload)
    lfs_root = tmp_path / 'lfs-only'
    for name in ('one', 'two'):
        downloader = make_downloader(httpserver, tmp_path / name, cache_lfs_dir=lfs_root)
        async with downloader:
            await downloader.download([entry('a.txt', len(payload), git_sha=git_blob_sha(payload))])
        assert (tmp_path / name / 'a.txt').read_bytes() == payload
    assert len(calls) == 2
    assert not lfs_root.exists()


def test_cache_copy_verification_and_sha256_path(tmp_path):
    payload = b'algo256 payload'
    sha = hashlib.sha256(f'blob {len(payload)}\0'.encode() + payload).hexdigest()
    cache = RegularFileCache(tmp_path / 'cache', 0, 1)
    source = tmp_path / 'source'
    source.write_bytes(payload)
    target = cache.object_path(sha)
    assert target.parent.parent.name == 'sha256'
    cache.copy_verified(source, target, size=len(payload), git_sha=sha, path='a.bin')
    assert cache.valid_object(sha, len(payload)) == target
    assert cache.valid_object(sha, len(payload) + 1) is None
    assert not target.exists()  # 大小不符的损坏项被删除

    bad_source = tmp_path / 'bad'
    bad_source.write_bytes(b'Z' * len(payload))
    destination = tmp_path / 'dest' / 'out.bin'
    with pytest.raises(DownloadHashMismatch):
        cache.copy_verified(bad_source, destination, size=len(payload), git_sha=sha, path='a.bin')
    assert not destination.exists()
    assert not list(destination.parent.glob('.*.tmp'))
    with pytest.raises(ValueError):
        cache.object_path('../bad')


def test_regular_cache_copy_forwards_replace_retry_budget(tmp_path, monkeypatch):
    payload = b'regular cache retry budget'
    sha = hashlib.sha1(f'blob {len(payload)}\0'.encode() + payload).hexdigest()
    cache = RegularFileCache(tmp_path / 'cache', 0, 1, replace_retry_timeout=0.625)
    source = tmp_path / 'source'
    source.write_bytes(payload)
    destination = tmp_path / 'dest' / 'out.bin'
    real_replace = replacement.os.replace
    budgets: list[float] = []

    def record_budget(src, dst, *, retry_timeout):
        budgets.append(retry_timeout)
        real_replace(src, dst)

    monkeypatch.setattr('inmind_hub.downloader.cache.replace_downloaded', record_budget)
    cache.copy_verified(source, destination, size=len(payload), git_sha=sha, path='a.bin')

    assert budgets == [0.625]
    assert destination.read_bytes() == payload
    assert not list(destination.parent.glob('.*.tmp'))
