"""上传扫描并发的结果、限流、失败和取消契约。"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest

import inmind_hub.uploader.orchestrate as orchestrate


def _pairs(root: Path, count=12):
    pairs = []
    for index in range(count):
        path = root / f'{index:02d}.bin'
        path.write_bytes(bytes([index]) * (index * 1024))
        pairs.append((path.name, path))
    return pairs


async def test_parallel_scan_matches_serial_order_and_content(tmp_path):
    pairs = _pairs(tmp_path)
    expected = [await asyncio.to_thread(orchestrate._scan_one, path, local, ('*.bin',), 5) for path, local in pairs]

    actual = await orchestrate._scan_artifacts(pairs, ('*.bin',), 5, 4)

    assert actual == expected


async def test_single_worker_does_not_create_tasks(tmp_path, monkeypatch):
    pairs = _pairs(tmp_path, 2)

    def unexpected_task(coro):
        raise AssertionError('单 worker 不应创建并行任务')

    monkeypatch.setattr(orchestrate.asyncio, 'ensure_future', unexpected_task)
    artifacts = await orchestrate._scan_artifacts(pairs, ('*.bin',), 5, 1)

    assert [item.path for item in artifacts] == [path for path, _ in pairs]


async def test_parallel_scan_is_bounded(tmp_path, monkeypatch):
    pairs = _pairs(tmp_path, 20)
    lock = threading.Lock()
    active = 0
    maximum = 0

    real_scan_one = orchestrate._scan_one

    def controlled(path, local, patterns, threshold):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.01)
        with lock:
            active -= 1
        return real_scan_one(path, local, patterns, threshold)

    monkeypatch.setattr(orchestrate, '_scan_one', controlled)
    artifacts = await orchestrate._scan_artifacts(pairs, ('*.bin',), 5, 3)

    assert len(artifacts) == len(pairs)
    assert 1 < maximum <= 3


async def test_parallel_scan_raises_smallest_index_failure(tmp_path, monkeypatch):
    pairs = _pairs(tmp_path, 4)

    real_scan_one = orchestrate._scan_one

    def controlled(path, local, patterns, threshold):
        if path == '03.bin':
            raise ValueError('后序失败')
        if path == '01.bin':
            raise ValueError('最小序号失败')
        return real_scan_one(path, local, patterns, threshold)

    monkeypatch.setattr(orchestrate, '_scan_one', controlled)
    with pytest.raises(ValueError, match='最小序号失败'):
        await orchestrate._scan_artifacts(pairs, ('*.bin',), 5, 4)


async def test_parallel_scan_cancellation_finishes_workers(tmp_path, monkeypatch):
    pairs = _pairs(tmp_path, 8)
    started = threading.Event()
    release = threading.Event()
    created = []
    real_ensure_future = orchestrate.asyncio.ensure_future

    def tracked_task(coro):
        task = real_ensure_future(coro)
        created.append(task)
        return task

    real_scan_one = orchestrate._scan_one

    def controlled(path, local, patterns, threshold):
        started.set()
        release.wait(2)
        return real_scan_one(path, local, patterns, threshold)

    monkeypatch.setattr(orchestrate.asyncio, 'ensure_future', tracked_task)
    monkeypatch.setattr(orchestrate, '_scan_one', controlled)
    task = asyncio.create_task(orchestrate._scan_artifacts(pairs, ('*.bin',), 5, 2))
    await asyncio.to_thread(started.wait, 1)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert created
    assert all(item.done() for item in created)
