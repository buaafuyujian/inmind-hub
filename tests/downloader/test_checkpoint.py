"""续传检查点的崩溃恢复、一次读盘与同步频率测试。"""

from __future__ import annotations

import asyncio
import hashlib
import multiprocessing
import os
from pathlib import Path

import pytest

import inmind_hub.downloader.transfer as download_transfer
from inmind_hub.downloader.resume import (
    EMPTY_PREFIX_SHA256,
    ResumeState,
    meta_path,
    read_resume_state,
    resume_key_for_url,
    write_resume_state,
)
from tests.downloader.support import ScriptedClient, ScriptedResponse, git_blob_sha, make_downloader

URL = 'http://objects.example/data'
PAYLOAD = b'0123456789abcdef'
CUT = 7


def _checkpoint_state(content=PAYLOAD, cut=CUT, *, lfs=False, oid=None) -> ResumeState:
    return ResumeState(
        key=resume_key_for_url(URL),
        size=len(content),
        etag='"v1"',
        lfs=lfs,
        oid=oid,
        downloaded_bytes=cut,
        prefix_sha256=hashlib.sha256(content[:cut]).hexdigest(),
    )


def _stage(root: Path, content=PAYLOAD, cut=CUT, *, lfs=False, oid=None) -> Path:
    partial = root / '0.part'
    partial.write_bytes(content[:cut])
    write_resume_state(partial, _checkpoint_state(content, cut, lfs=lfs, oid=oid))
    return partial


async def _stream(downloader, root: Path, **kwargs):
    return await downloader._stream(
        URL,
        root / '0',
        'a.json',
        len(PAYLOAD),
        headers={},
        **kwargs,
    )


def _remaining_response(content=PAYLOAD, cut=CUT) -> ScriptedResponse:
    return ScriptedResponse(
        206,
        {
            'Content-Range': f'bytes {cut}-{len(content) - 1}/{len(content)}',
            'ETag': '"v1"',
        },
        chunks=[content[cut:]],
    )


def _exit_after_checkpoint(root: str) -> None:
    """真实进程在检查点已同步、文件仍打开时直接退出。"""
    partial = Path(root) / '0.part'
    prefix = hashlib.sha256(PAYLOAD[:CUT])
    with partial.open('wb') as output:
        output.write(PAYLOAD[:CUT])
        state = ResumeState(
            key=resume_key_for_url(URL),
            size=len(PAYLOAD),
            etag='"v1"',
            lfs=False,
            downloaded_bytes=0,
            prefix_sha256=EMPTY_PREFIX_SHA256,
        )
        download_transfer._save_checkpoint(partial, output, state, CUT, prefix)
        os._exit(0)


async def test_restore_truncates_unconfirmed_tail_before_range(httpserver, tmp_path):
    partial = _stage(tmp_path)
    with partial.open('ab') as output:
        output.write(b'XYZ')
    seen: list[int] = []
    stub = ScriptedClient([_remaining_response()])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, on_bytes=seen.append)

    assert stub.requests[0][1]['Range'] == f'bytes={CUT}-'
    assert seen == [len(PAYLOAD) - CUT]
    assert (tmp_path / '0').read_bytes() == PAYLOAD


async def test_changed_checkpoint_prefix_falls_back_to_full_download(httpserver, tmp_path):
    partial = _stage(tmp_path)
    partial.write_bytes(b'X' * CUT)
    stub = ScriptedClient([ScriptedResponse(200, chunks=[PAYLOAD])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert 'Range' not in stub.requests[0][1]
    assert (tmp_path / '0').read_bytes() == PAYLOAD


async def test_legacy_sidecar_is_not_used_as_checkpoint(httpserver, tmp_path):
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    write_resume_state(
        partial,
        ResumeState(key=resume_key_for_url(URL), size=len(PAYLOAD), etag='"v1"', lfs=False),
    )
    stub = ScriptedClient([ScriptedResponse(200, chunks=[PAYLOAD])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert 'Range' not in stub.requests[0][1]
    assert (tmp_path / '0').read_bytes() == PAYLOAD


async def test_file_shorter_than_checkpoint_falls_back(httpserver, tmp_path):
    partial = _stage(tmp_path)
    partial.write_bytes(PAYLOAD[:3])
    stub = ScriptedClient([ScriptedResponse(200, chunks=[PAYLOAD])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert 'Range' not in stub.requests[0][1]


@pytest.mark.parametrize('downloaded', [-1, len(PAYLOAD) + 1])
def test_checkpoint_outside_file_size_is_discarded(tmp_path, downloaded):
    partial = _stage(tmp_path)
    state = _checkpoint_state()
    write_resume_state(partial, ResumeState(**{**state.__dict__, 'downloaded_bytes': downloaded}))

    state, offset = download_transfer._prepare_resume(partial, resume_key_for_url(URL), len(PAYLOAD), False, None)

    assert state is None and offset == 0
    assert not partial.exists()
    assert not meta_path(partial).exists()


@pytest.mark.parametrize('mode', ['raw', 'lfs', 'without_digest'])
async def test_prefix_validation_and_content_digest_share_one_read(httpserver, tmp_path, monkeypatch, mode):
    expected_git_sha = git_blob_sha(PAYLOAD) if mode == 'raw' else None
    oid = hashlib.sha256(PAYLOAD).hexdigest() if mode == 'lfs' else None
    partial = _stage(tmp_path, lfs=mode == 'lfs', oid=oid)
    reads = 0
    real_open = open

    def counted_open(self, *args, **kwargs):
        nonlocal reads
        if self == partial and args and args[0] == 'rb':
            reads += 1
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr('builtins.open', counted_open)
    stub = ScriptedClient([_remaining_response()])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, git_sha=expected_git_sha, oid=oid, lfs=mode == 'lfs')

    assert reads == 1
    assert (tmp_path / '0').read_bytes() == PAYLOAD


async def test_checkpoint_sync_is_interval_based_not_per_chunk(httpserver, tmp_path, monkeypatch):
    monkeypatch.setattr(download_transfer, '_CHECKPOINT_BYTES', 5)
    checkpoints = 0
    syncs = 0
    real_checkpoint = download_transfer._save_checkpoint
    real_fsync = download_transfer.os.fsync

    def counted_checkpoint(*args):
        nonlocal checkpoints
        checkpoints += 1
        return real_checkpoint(*args)

    def counted_fsync(fd):
        nonlocal syncs
        syncs += 1
        return real_fsync(fd)

    monkeypatch.setattr(download_transfer, '_save_checkpoint', counted_checkpoint)
    monkeypatch.setattr(download_transfer.os, 'fsync', counted_fsync)
    # 阈值 5：5 个正文 chunk 只在累计 6、12 字节时同步，末尾 4 字节不再额外同步。
    chunks = [PAYLOAD[:3], PAYLOAD[3:6], PAYLOAD[6:9], PAYLOAD[9:12], PAYLOAD[12:]]
    stub = ScriptedClient([ScriptedResponse(200, chunks=chunks)])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert checkpoints == 2
    assert syncs == 2
    assert (tmp_path / '0').read_bytes() == PAYLOAD


def test_checkpoint_write_failure_preserves_previous_state(tmp_path, monkeypatch):
    partial = _stage(tmp_path)
    previous = meta_path(partial).read_bytes()
    real_write_text = Path.write_text

    def fail_temporary_write(self, *args, **kwargs):
        if self.name == '0.part.meta.tmp':
            raise OSError('模拟检查点写入失败')
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'write_text', fail_temporary_write)
    prefix = hashlib.sha256(PAYLOAD[:CUT])
    with partial.open('r+b') as output:
        with pytest.raises(OSError, match='模拟检查点写入失败'):
            download_transfer._save_checkpoint(partial, output, _checkpoint_state(), CUT, prefix)

    assert meta_path(partial).read_bytes() == previous
    assert read_resume_state(partial) == _checkpoint_state()


def test_process_exit_persists_checkpoint(httpserver, tmp_path):
    context = multiprocessing.get_context('spawn')
    process = context.Process(target=_exit_after_checkpoint, args=(str(tmp_path),))
    process.start()
    process.join(timeout=15)
    assert process.exitcode == 0
    assert read_resume_state(tmp_path / '0.part').downloaded_bytes == CUT


async def test_process_exit_recovery_completes_download(httpserver, tmp_path):
    # 在异步测试中同步 spawn，避免依赖 pytest-asyncio 的 runner 生命周期。
    process = multiprocessing.get_context('spawn').Process(target=_exit_after_checkpoint, args=(str(tmp_path),))
    process.start()
    while process.is_alive():
        await asyncio.sleep(0.01)
    process.join(timeout=5)
    assert process.exitcode == 0

    stub = ScriptedClient([_remaining_response()])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert stub.requests[0][1]['Range'] == f'bytes={CUT}-'
    assert (tmp_path / '0').read_bytes() == PAYLOAD
