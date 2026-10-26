"""TransferHandle 契约测试：快照/回调一致性、并发写安全、下载器集成。

对应 C08 验收标准：快照与回调计数一致、并发写安全；
另覆盖隔离语义（默认私有句柄）、pointer 进度切换、去重跳过、失败剔除。
"""

from __future__ import annotations

import hashlib
import threading

import pytest
from werkzeug import Request, Response

from inmind_hub.errors import InmindHubRetryExhausted
from inmind_hub.progress import ProgressEvent, ProgressSnapshot, TransferHandle
from tests.downloader.support import (
    BATCH_URI,
    DATA,
    RAW_RE,
    batch_dict,
    entry,
    json_response,
    make_downloader,
    pointer_bytes,
)

DATA_B = b'\xff\xd8\xff\xe0fake-jpg-content' * 3


# ---------------------------------------------------------------------------
# 基本语义：快照与回调一致
# ---------------------------------------------------------------------------


def test_snapshot_and_callback_sequence_consistent():
    handle = TransferHandle()
    events: list[ProgressEvent] = []
    handle.on_event(events.append)

    handle.file_start('o/r', 'a.txt', 100)
    handle.file_bytes('o/r', 'a.txt', 40)
    handle.file_bytes('o/r', 'a.txt', 60)
    handle.file_done('o/r', 'a.txt')

    assert [e.kind for e in events] == ['file_start', 'file_bytes', 'file_bytes', 'file_done']
    # 事件携带发出瞬间的累计副本
    assert events[1].bytes_done == 40
    assert events[2].bytes_done == 100
    assert events[-1].files_done == 1

    snap = handle.snapshot()
    assert snap.files_total == 1
    assert snap.files_done == 1
    assert snap.bytes_total == 100
    assert snap.bytes_done == 100
    assert snap.files[0].finished is True


def test_event_callback_order_and_unsubscribe():
    handle = TransferHandle()
    seen: list[str] = []
    unsubscribe = handle.on_event(lambda e: seen.append(f'first:{e.kind}'))
    handle.on_event(lambda e: seen.append(f'second:{e.kind}'))
    handle.file_start('o/r', 'a.txt', 1)
    unsubscribe()
    handle.file_done('o/r', 'a.txt')
    assert seen == ['first:file_start', 'second:file_start', 'second:file_done']


def test_callback_exception_does_not_break_transfer():
    handle = TransferHandle()

    def bad(_: ProgressEvent) -> None:
        raise RuntimeError('观测方故障')

    handle.on_event(bad)
    seen: list[str] = []
    handle.on_event(lambda e: seen.append(e.kind))
    handle.file_start('o/r', 'a.txt', 10)
    handle.file_bytes('o/r', 'a.txt', 10)
    handle.file_done('o/r', 'a.txt')  # 不抛异常即通过
    assert seen == ['file_start', 'file_bytes', 'file_done']


def test_callback_calling_snapshot_no_deadlock():
    handle = TransferHandle()
    snapshots: list[ProgressSnapshot] = []
    handle.on_event(lambda e: snapshots.append(handle.snapshot()))
    for i in range(200):
        handle.file_start('o/r', f'f{i}', 1)
        handle.file_bytes('o/r', f'f{i}', 1)
        handle.file_done('o/r', f'f{i}')
    assert len(snapshots) == 600
    assert handle.snapshot().files_done == 200


# ---------------------------------------------------------------------------
# 状态语义：失败/重试/去重/目标切换
# ---------------------------------------------------------------------------


def test_file_failed_removes_entry_and_partial_bytes():
    handle = TransferHandle()
    events: list[ProgressEvent] = []
    handle.on_event(events.append)
    handle.file_start('o/r', 'a.txt', 100)
    handle.file_bytes('o/r', 'a.txt', 30)
    handle.file_failed('o/r', 'a.txt')
    # 失败必须发出 file_failed 事件，与成功路径的 file_done 可区分（回调侧据此标红）。
    assert [e.kind for e in events] == ['file_start', 'file_bytes', 'file_failed']
    snap = handle.snapshot()
    assert snap.files_total == 0
    assert snap.bytes_total == 0
    assert snap.bytes_done == 0  # 部分流量一并回滚，保证 done <= total


def test_restart_rolls_back_previous_attempt():
    handle = TransferHandle()
    handle.file_start('o/r', 'a.txt', 100)
    handle.file_bytes('o/r', 'a.txt', 30)
    handle.file_failed('o/r', 'a.txt')
    handle.file_start('o/r', 'a.txt', 100)
    handle.file_bytes('o/r', 'a.txt', 100)
    handle.file_done('o/r', 'a.txt')
    snap = handle.snapshot()
    assert snap.files_total == 1
    assert snap.bytes_total == 100
    assert snap.bytes_done == 100  # 只统计重试后的在途流量


def test_resize_switches_target_and_resets_progress():
    handle = TransferHandle()
    handle.file_start('o/r', 'a.jpg', 131)  # pointer 阶段
    handle.file_bytes('o/r', 'a.jpg', 131)
    handle.file_resize('o/r', 'a.jpg', 5000)  # 识别为 LFS，切换为实体大小
    handle.file_bytes('o/r', 'a.jpg', 5000)
    handle.file_done('o/r', 'a.jpg')
    snap = handle.snapshot()
    assert snap.bytes_total == 5000
    assert snap.bytes_done == 5000


def test_skip_removes_duplicate_entry():
    handle = TransferHandle()
    handle.file_start('o/r', 'a.jpg', 131)
    handle.file_bytes('o/r', 'a.jpg', 131)
    handle.file_skip('o/r', 'a.jpg')  # 同 oid 已下载，零流量
    snap = handle.snapshot()
    assert snap.files_total == 0
    assert snap.bytes_total == 0
    assert snap.bytes_done == 0


def test_bytes_after_finish_ignored():
    handle = TransferHandle()
    handle.file_start('o/r', 'a.txt', 10)
    handle.file_done('o/r', 'a.txt')
    handle.file_bytes('o/r', 'a.txt', 5)  # 迟到/越界字节不得再计数
    assert handle.snapshot().bytes_done == 10


def test_forget_resets_everything():
    handle = TransferHandle()
    handle.file_start('o/r', 'a.txt', 10)
    handle.file_done('o/r', 'a.txt')
    handle.forget()
    snap = handle.snapshot()
    assert snap.files_total == 0 and snap.files_done == 0
    assert snap.bytes_total == 0 and snap.bytes_done == 0
    assert snap.files == ()


# ---------------------------------------------------------------------------
# 并发写安全
# ---------------------------------------------------------------------------


def test_concurrent_writes_from_threads_are_exact():
    handle = TransferHandle()
    events: list[ProgressEvent] = []
    handle.on_event(events.append)
    files_per_thread = 50
    threads = []

    def worker(tid: int) -> None:
        for i in range(files_per_thread):
            path = f't{tid}/f{i}.bin'
            handle.file_start('o/r', path, 10)
            for _ in range(10):
                handle.file_bytes('o/r', path, 1)
            handle.file_done('o/r', path)

    for t in range(8):
        thread = threading.Thread(target=worker, args=(t,))
        threads.append(thread)
        thread.start()
    for thread in threads:
        thread.join()

    snap = handle.snapshot()
    assert snap.files_total == 8 * files_per_thread
    assert snap.files_done == 8 * files_per_thread
    assert snap.bytes_total == 8 * files_per_thread * 10
    assert snap.bytes_done == 8 * files_per_thread * 10
    assert len(events) == 8 * files_per_thread * 12  # start + 10*bytes + done
    # 并发快照查询与写入交错，最终一致
    assert handle.snapshot().files_done == 8 * files_per_thread


# ---------------------------------------------------------------------------
# 下载器集成：事件序列与最终快照
# ---------------------------------------------------------------------------


async def test_downloader_emits_progress_events(httpserver, tmp_path):
    def raw_handler(request: Request) -> Response:
        # a.txt 是普通文件；b.jpg 的 raw 内容是 pointer
        if request.path.endswith('/b.jpg'):
            return Response(response=pointer_bytes(DATA_B), status=200)
        return Response(response=DATA, status=200)

    def batch_handler(request: Request) -> Response:
        oid = request.json['objects'][0]['oid']
        content = DATA if oid == hashlib.sha256(DATA).hexdigest() else DATA_B
        href = httpserver.url_for('/objects/a' if content is DATA else '/objects/b')
        return json_response(batch_dict(content, href=href, authenticated=True))

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    httpserver.expect_request(BATCH_URI).respond_with_handler(batch_handler)
    httpserver.expect_request('/objects/a').respond_with_handler(
        lambda request: Response(response=DATA, status=200)
    )
    httpserver.expect_request('/objects/b').respond_with_handler(
        lambda request: Response(response=DATA_B, status=200)
    )

    async with make_downloader(httpserver, tmp_path) as downloader:
        events: list[ProgressEvent] = []
        downloader.progress.on_event(events.append)
        results = await downloader.download(
            [entry('a.txt', len(DATA)), entry('b.jpg', len(pointer_bytes(DATA_B)))]
        )

        snap = downloader.progress.snapshot()
        assert snap.files_total == 2
        assert snap.files_done == 2
        # b.jpg 识别为 LFS 后目标切换为实体大小
        assert snap.bytes_total == len(DATA) + len(DATA_B)
        assert snap.bytes_done == len(DATA) + len(DATA_B)
        per_file = {f.path: f for f in snap.files}
        assert per_file['a.txt'].finished and per_file['b.jpg'].finished
        assert results[0].local.read_bytes() == DATA
        assert results[1].local.read_bytes() == DATA_B

    kinds_by_path: dict[str, list[str]] = {}
    for event in events:
        kinds_by_path.setdefault(event.path, []).append(event.kind)
    for path in ('a.txt', 'b.jpg'):
        assert kinds_by_path[path][0] == 'file_start'
        assert kinds_by_path[path][-1] == 'file_done'
        assert 'file_bytes' in kinds_by_path[path]


async def test_downloader_duplicate_oid_skips_second_file(httpserver, tmp_path):
    """两个路径指向同一 LFS 对象：实体只下载一次，第二个文件零流量完成。"""

    def raw_handler(request: Request) -> Response:
        return Response(response=pointer_bytes(DATA), status=200)

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    httpserver.expect_oneshot_request(BATCH_URI).respond_with_response(
        json_response(batch_dict(DATA, href=httpserver.url_for('/objects/a'), authenticated=True))
    )
    httpserver.expect_request('/objects/a').respond_with_handler(
        lambda request: Response(response=DATA, status=200)
    )

    ptr_len = len(pointer_bytes(DATA))
    async with make_downloader(httpserver, tmp_path) as downloader:
        events: list[ProgressEvent] = []
        downloader.progress.on_event(events.append)
        await downloader.download([entry('x.bin', ptr_len), entry('y.bin', ptr_len)])

        snap = downloader.progress.snapshot()
        # 第二个文件被 skip：files_total 回 1，实体字节只统计一次
        assert snap.files_total == 1
        assert snap.files_done == 1
        assert snap.bytes_total == len(DATA)
        assert snap.bytes_done == len(DATA)
        # y.bin 只经历了 pointer 探路（有 file_bytes），skip 后条目注销
        assert 'y.bin' not in {f.path for f in snap.files}
        assert all(
            not (e.path == 'y.bin' and e.kind == 'file_bytes' and e.bytes_done > ptr_len)
            for e in events
        )


async def test_downloader_failure_marks_file_failed(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_response(
        json_response({'message': 'boom'}, status=500)
    )
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        with pytest.raises(InmindHubRetryExhausted):
            await downloader.download([entry('a.txt', len(DATA))])
        snap = downloader.progress.snapshot()
        assert snap.files_total == 0  # 失败文件从分母剔除
        assert snap.files_done == 0


async def test_downloader_default_handle_is_private(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_handler(
        lambda request: Response(response=DATA, status=200)
    )
    async with make_downloader(httpserver, tmp_path) as first:
        async with make_downloader(httpserver, tmp_path) as second:
            assert first.progress is not second.progress
            await first.download([entry('a.txt', len(DATA))])
            # 第二个下载器未下载任何文件，其私有句柄保持空白
            assert second.progress.snapshot().files_total == 0


async def test_downloader_shared_handle_aggregates(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_handler(
        lambda request: Response(response=DATA, status=200)
    )
    shared = TransferHandle()
    async with make_downloader(httpserver, tmp_path, progress=shared) as first:
        async with make_downloader(httpserver, tmp_path, progress=shared) as second:
            await first.download([entry('a.txt', len(DATA))])
            await second.download([entry('b.txt', len(DATA))])
            snap = shared.snapshot()
            assert snap.files_total == 2
            assert snap.files_done == 2
            assert {f.path for f in snap.files} == {'a.txt', 'b.txt'}
