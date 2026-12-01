"""download_serial 与 max_workers=1 路由的测试（C10 补：串行/并发双实现保留）。

串行版必须满足：
- 结果顺序与输入一致、内容完整（与并发版同一套 _download_one 逻辑）；
- download(max_workers=1) 自动路由到串行路径；
- 失败即抛、已下载结果不静默吞掉（与并发 fail-fast 语义一致）。
"""

from __future__ import annotations

import pytest

from inmind_hub.downloader import DownloadedFile
from inmind_hub.errors import InmindHubRetryExhausted
from tests.downloader.support import (
    PAYLOAD,
    RAW_PATH_RE,
    RAW_RE,
    ConcurrencyMeter,
    entry,
    make_concurrent_downloader,
    metered_raw_handler,
)


async def test_download_serial_order_and_content(threaded_server, tmp_path):
    meter = ConcurrencyMeter()
    threaded_server.expect_request(RAW_RE).respond_with_handler(metered_raw_handler(meter, PAYLOAD))
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(20)]

    async with make_concurrent_downloader(threaded_server, tmp_path, max_workers=4) as downloader:
        results = await downloader.download_serial(files)

    assert results == [
        DownloadedFile(path=f'dir/f{i}.json', local=tmp_path / 'dir' / f'f{i}.json', size=len(PAYLOAD))
        for i in range(20)
    ]
    for i in range(20):
        assert (tmp_path / 'dir' / f'f{i}.json').read_bytes() == PAYLOAD
    # 串行：任意时刻在飞请求不超过 1
    assert meter.max_seen == 1
    assert meter.total == 20


async def test_download_routes_to_serial_when_single_worker(threaded_server, tmp_path):
    meter = ConcurrencyMeter()
    threaded_server.expect_request(RAW_RE).respond_with_handler(metered_raw_handler(meter, PAYLOAD))
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(5)]

    async with make_concurrent_downloader(threaded_server, tmp_path, max_workers=1) as downloader:
        calls = []
        original = downloader._download_serial
        original_prepare = downloader._prepare_entries
        prepare_calls = []

        async def spy(files):
            calls.append(True)
            return await original(files)

        async def prepare_spy(files):
            prepare_calls.append(True)
            return await original_prepare(files)

        downloader._download_serial = spy
        downloader._prepare_entries = prepare_spy
        results = await downloader.download(files)

    assert calls == [True]
    assert prepare_calls == [True]
    assert len(results) == 5
    # 串行路径确实没有并发
    assert meter.max_seen == 1


async def test_download_serial_fail_fast_raises_first_failure(threaded_server, tmp_path):
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(10)]

    def handler(request):
        match = RAW_PATH_RE.match(request.path)
        if match and match.group('path') == 'dir/f3.json':
            from werkzeug import Response

            return Response(response=b'boom', status=500)
        return metered_raw_handler(ConcurrencyMeter(), PAYLOAD)(request)

    threaded_server.expect_request(RAW_RE).respond_with_handler(handler)
    # max_retries=0：失败立即耗尽（InmindHubRetryExhausted），fail-fast 语义不变
    async with make_concurrent_downloader(threaded_server, tmp_path, max_workers=4, max_retries=0) as downloader:
        with pytest.raises(InmindHubRetryExhausted) as exc_info:
            await downloader.download_serial(files)
    assert exc_info.value.path == 'dir/f3.json'


async def test_download_creates_missing_target_directory(threaded_server, tmp_path):
    meter = ConcurrencyMeter()
    threaded_server.expect_request(RAW_RE).respond_with_handler(metered_raw_handler(meter, PAYLOAD))
    nested = tmp_path / 'not' / 'exist' / 'yet'
    assert not nested.exists()

    async with make_concurrent_downloader(threaded_server, nested, max_workers=4) as downloader:
        results = await downloader.download([entry('a.json', len(PAYLOAD))])

    assert len(results) == 1
    assert (nested / 'a.json').read_bytes() == PAYLOAD
