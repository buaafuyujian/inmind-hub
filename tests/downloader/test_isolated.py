"""单文件下载隔离模式：独享碎片、同调用续写、失败与取消清理、两种模式共用可靠替换。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx
import pytest

import inmind_hub.downloader.replacement as replacement
import inmind_hub.downloader.transfer as download_transfer
from inmind_hub.config import DEFAULT_RAW_USER_AGENT, SingleFileDownloadMode
from inmind_hub.downloader.resume import meta_path
from inmind_hub.errors import InmindHubRetryExhausted
from tests.downloader.support import TOKEN, ScriptedClient, ScriptedResponse, make_downloader

URL = 'http://objects.example/data'
PAYLOAD = b'0123456789abcdef'
CUT = 7
HEADERS = {'Authorization': f'token {TOKEN}'}


async def _stream(downloader, root: Path, **kwargs):
    return await downloader._stream(
        URL,
        root / 'weights.bin',
        'weights.bin',
        len(PAYLOAD),
        headers=dict(HEADERS),
        **kwargs,
    )


@pytest.mark.parametrize('normal_end', [False, True], ids=['transport-error', 'normal-short'])
async def test_isolated_same_call_retry_resumes_its_private_partial(httpserver, tmp_path, normal_end):
    first = ScriptedResponse(
        200,
        {'ETag': '"v1"'},
        chunks=[PAYLOAD[:CUT]],
        error=None if normal_end else httpx.RemoteProtocolError('connection lost mid-body'),
    )
    second = ScriptedResponse(
        206,
        {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}', 'ETag': '"v1"'},
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([first, second])
    async with make_downloader(
        httpserver,
        tmp_path,
        max_retries=1,
        backoff_base=0.0,
        backoff_cap=0.001,
        single_file_download_mode=SingleFileDownloadMode.ISOLATED,
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert (tmp_path / 'weights.bin').read_bytes() == PAYLOAD
    assert list(tmp_path.iterdir()) == [tmp_path / 'weights.bin']
    _, retry_headers = stub.requests[1]
    assert retry_headers['Range'] == f'bytes={CUT}-'
    assert retry_headers['If-Range'] == '"v1"'


@pytest.mark.parametrize('normal_end', [False, True], ids=['transport-error', 'normal-short'])
async def test_isolated_terminal_failure_cleans_only_own_state_and_next_call_starts_over(
    httpserver, tmp_path, normal_end
):
    failed = ScriptedResponse(
        200,
        {'ETag': '"v1"'},
        chunks=[PAYLOAD[:CUT]],
        error=None if normal_end else httpx.RemoteProtocolError('connection lost mid-body'),
    )
    stub = ScriptedClient([failed])
    async with make_downloader(
        httpserver,
        tmp_path,
        max_retries=0,
        single_file_download_mode=SingleFileDownloadMode.ISOLATED,
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted):
            await _stream(downloader, tmp_path)
        assert list(tmp_path.iterdir()) == []

        fresh = ScriptedClient([ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD])])
        downloader._client = fresh  # type: ignore[assignment]
        await _stream(downloader, tmp_path)
        assert 'Range' not in fresh.requests[0][1]

    assert (tmp_path / 'weights.bin').read_bytes() == PAYLOAD
    assert list(tmp_path.iterdir()) == [tmp_path / 'weights.bin']


async def test_isolated_does_not_read_or_delete_foreign_fixed_partial(httpserver, tmp_path):
    fixed = tmp_path / 'weights.bin.part'
    fixed.write_bytes(b'foreign in-progress download')
    foreign_meta = meta_path(fixed)
    foreign_meta.write_bytes(b'foreign sidecar')
    fresh = ScriptedClient([ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD])])
    async with make_downloader(
        httpserver,
        tmp_path,
        max_retries=0,
        single_file_download_mode=SingleFileDownloadMode.ISOLATED,
    ) as downloader:
        downloader._client = fresh  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert 'Range' not in fresh.requests[0][1]
    assert (tmp_path / 'weights.bin').read_bytes() == PAYLOAD
    assert fixed.read_bytes() == b'foreign in-progress download'
    assert foreign_meta.read_bytes() == b'foreign sidecar'


class _Cookies:
    def clear(self) -> None:
        pass


class _Gate:
    def __init__(self, required: int):
        self.required = required
        self.arrived = 0
        self.ready = asyncio.Event()
        self.release = asyncio.Event()

    def enter_stream(self) -> None:
        self.arrived += 1
        if self.arrived >= self.required:
            self.ready.set()


class _GatedResponse:
    status_code = 200
    headers = {'ETag': '"v1"'}

    def __init__(self, gate: _Gate, payload: bytes):
        self._gate = gate
        self._payload = payload

    async def __aenter__(self) -> _GatedResponse:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def aiter_bytes(self, chunk_size: int):
        yield self._payload[:8]
        self._gate.enter_stream()
        await self._gate.release.wait()
        yield self._payload[8:]


class _GatedClient:
    def __init__(self, gate: _Gate, payload: bytes):
        self._gate = gate
        self._payload = payload
        self.cookies = _Cookies()

    def stream(self, method: str, url: str, headers: dict[str, str] | None = None):
        return _GatedResponse(self._gate, self._payload)

    async def aclose(self) -> None:
        pass


async def test_isolated_concurrent_writers_use_distinct_partials_and_publish_one_complete_file(tmp_path):
    gate = _Gate(required=2)
    destination = tmp_path / 'weights.bin'
    first = b'A' * 16
    second = b'B' * 16
    tasks = [
        asyncio.create_task(
            download_transfer.stream_file_to_disk(
                _GatedClient(gate, payload),  # type: ignore[arg-type]
                URL,
                destination,
                path='weights.bin',
                size=len(payload),
                headers={},
                lfs_user_agent=DEFAULT_RAW_USER_AGENT,
                chunk_size=8,
                mode=SingleFileDownloadMode.ISOLATED,
            )
        )
        for payload in (first, second)
    ]
    await asyncio.wait_for(gate.ready.wait(), timeout=2)

    partials = sorted(tmp_path.glob('.weights.bin.*.part'))
    assert len(partials) == 2
    assert len({path.name for path in partials}) == 2
    assert len(list(tmp_path.glob('.weights.bin.*.part.meta'))) == 2
    assert not destination.exists()

    gate.release.set()
    await asyncio.gather(*tasks)
    assert destination.read_bytes() in {first, second}
    assert list(tmp_path.iterdir()) == [destination]


async def test_isolated_cancellation_removes_private_partial_and_sidecar(tmp_path):
    gate = _Gate(required=1)
    destination = tmp_path / 'weights.bin'
    task = asyncio.create_task(
        download_transfer.stream_file_to_disk(
            _GatedClient(gate, PAYLOAD),  # type: ignore[arg-type]
            URL,
            destination,
            path='weights.bin',
            size=len(PAYLOAD),
            headers={},
            lfs_user_agent=DEFAULT_RAW_USER_AGENT,
            chunk_size=8,
            mode=SingleFileDownloadMode.ISOLATED,
        )
    )
    await asyncio.wait_for(gate.ready.wait(), timeout=2)
    assert len(list(tmp_path.iterdir())) == 2

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(tmp_path.iterdir()) == []


def test_isolated_cleanup_failures_warn_without_paths(monkeypatch, caplog):
    def fail_remove(path):
        raise PermissionError(f'sensitive path {path}')

    monkeypatch.setattr(download_transfer, 'remove_local_path', fail_remove)
    monkeypatch.setattr(download_transfer, 'clear_resume_state', fail_remove)
    with caplog.at_level(logging.WARNING):
        download_transfer._discard_isolated_partial(Path('private.part'))

    assert '隔离下载碎片清理失败' in caplog.text
    assert '隔离下载续传元数据清理失败' in caplog.text
    assert 'private.part' not in caplog.text


@pytest.mark.parametrize('mode', [SingleFileDownloadMode.RESUMABLE, SingleFileDownloadMode.ISOLATED])
async def test_both_modes_finalize_through_backup_fallback(httpserver, tmp_path, monkeypatch, mode):
    destination = tmp_path / 'weights.bin'
    destination.write_bytes(b'old release')
    real_replace = replacement.os.replace

    def reject_existing_target(src, dst):
        if Path(dst) == destination:
            raise PermissionError('replace over existing target rejected')
        return real_replace(src, dst)

    monkeypatch.setattr(replacement.os, 'replace', reject_existing_target)
    stub = ScriptedClient([ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD])])
    async with make_downloader(
        httpserver,
        tmp_path,
        max_retries=0,
        single_file_download_mode=mode,
        download_replace_retry_timeout=0,
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert destination.read_bytes() == PAYLOAD
    assert list(tmp_path.iterdir()) == [destination]


async def test_downloader_enables_async_replace_retry_from_config(httpserver, tmp_path, monkeypatch):
    destination = tmp_path / 'weights.bin'
    destination.write_bytes(b'old release')
    real_replace = replacement.os.replace
    calls = 0

    def transient_failure(src, dst):
        nonlocal calls
        if Path(dst) == destination:
            calls += 1
            if calls == 1:
                raise RuntimeError('temporary replace failure')
        return real_replace(src, dst)

    monkeypatch.setattr(replacement.os, 'replace', transient_failure)
    monkeypatch.setattr(replacement, '_REPLACE_RETRY_INTERVAL', 0.001)
    stub = ScriptedClient([ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD])])
    async with make_downloader(
        httpserver,
        tmp_path,
        max_retries=0,
        download_replace_retry_timeout=0.05,
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert calls == 2
    assert destination.read_bytes() == PAYLOAD
    assert list(tmp_path.iterdir()) == [destination]
