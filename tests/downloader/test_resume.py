"""断点续传（C11）契约测试：sidecar 元数据、Range/If-Range、416 收尾、残留清理。

全部用脚本化 stub 客户端精确控制响应序列（206/416/中途断连），
并记录每次请求的 url 与 headers 供断言；不走 pytest-httpserver，
因为需要伪造非常规响应与可控的中断点。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx
import pytest

import inmind_hub.downloader.transfer as download_transfer
from inmind_hub.downloader.resume import (
    ResumeState,
    clear_resume_state,
    meta_path,
    read_resume_state,
    resume_key_for_url,
    write_resume_state,
)
from inmind_hub.errors import GiteaDownloadHashMismatch, GiteaDownloadSizeMismatch, InmindHubRetryExhausted
from tests.downloader.support import TOKEN, ScriptedClient, ScriptedResponse, git_blob_sha, make_downloader

URL = 'http://objects.example/data'
# 16 字节，cut=7 与 make_downloader 的 chunk_size=7 对齐，便于构造首段
PAYLOAD = b'0123456789abcdef'
CUT = 7
HEADERS = {'Authorization': f'token {TOKEN}'}


def _checkpoint_state(*, key, size, etag, lfs, oid=None, last_modified=None, cut=CUT, content=PAYLOAD):
    return ResumeState(
        key=key,
        size=size,
        etag=etag,
        last_modified=last_modified,
        lfs=lfs,
        oid=oid,
        downloaded_bytes=cut,
        prefix_sha256=hashlib.sha256(content[:cut]).hexdigest(),
    )


def _stage_partial(
    tmp_path,
    cut: int = CUT,
    *,
    etag='"v1"',
    last_modified=None,
    lfs=False,
    oid=None,
) -> None:
    """预置一份"上次下到一半"的现场：.part 已有 cut 字节 + 合法 sidecar。"""
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:cut])
    write_resume_state(
        partial,
        _checkpoint_state(
            key=resume_key_for_url(URL),
            size=len(PAYLOAD),
            etag=etag,
            last_modified=last_modified,
            lfs=lfs,
            oid=oid,
            cut=cut,
        ),
    )


async def _stream(downloader, tmp_path, **kwargs):
    return await downloader._stream(
        URL,
        tmp_path / '0',
        'a.json',
        len(PAYLOAD),
        headers=dict(HEADERS),
        **kwargs,
    )


async def test_resume_after_interruption(httpserver, tmp_path):
    """中断保留 .part + sidecar；续传只请求剩余字节，一次成功收尾。"""
    first = ScriptedResponse(
        200,
        {'ETag': '"v1"'},
        chunks=[PAYLOAD[:CUT]],
        error=httpx.RemoteProtocolError('connection lost mid-body'),
    )
    second = ScriptedResponse(
        206,
        {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}', 'ETag': '"v1"'},
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([first, second])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted):
            await _stream(downloader, tmp_path)
        # 中断现场：碎片与 sidecar 都保留，正式文件未产生
        assert (tmp_path / '0.part').read_bytes() == PAYLOAD[:CUT]
        assert meta_path(tmp_path / '0.part').exists()
        assert not (tmp_path / '0').exists()
        # 二次下载：断点续传直接成功
        await _stream(downloader, tmp_path)
        assert (tmp_path / '0').read_bytes() == PAYLOAD
        assert not (tmp_path / '0.part').exists()
        assert not meta_path(tmp_path / '0.part').exists()
    # 第二次请求带 Range/If-Range，且服务端只回剩余部分
    _, headers2 = stub.requests[1]
    assert headers2['Range'] == f'bytes={CUT}-'
    assert headers2['If-Range'] == '"v1"'


async def test_resume_reports_only_new_bytes(httpserver, tmp_path):
    """进度回调只统计续传新增字节，不重报已有部分。"""
    seen: list[int] = []
    first = ScriptedResponse(
        200,
        {'ETag': '"v1"'},
        chunks=[PAYLOAD[:CUT]],
        error=httpx.RemoteProtocolError('lost'),
    )
    second = ScriptedResponse(
        206,
        {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}', 'ETag': '"v1"'},
        chunks=[PAYLOAD[CUT:12], PAYLOAD[12:]],
    )
    stub = ScriptedClient([first, second])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted):
            await _stream(downloader, tmp_path, on_bytes=seen.append)
        # 首段 7 字节属于首次尝试的真实下载，计入进度；随后清空，单独观察续传
        assert seen == [7]
        seen.clear()
        await _stream(downloader, tmp_path, on_bytes=seen.append)
        # 续传只上报新增 9 字节（5 + 4），已有部分不重报
        assert seen == [5, 4]


async def test_etag_change_restarts_full_download(httpserver, tmp_path):
    """If-Range 失效（服务端回 200 + 新 ETag）：截断全量重写。"""
    new_payload = b'X' * len(PAYLOAD)
    first = ScriptedResponse(
        200,
        {'ETag': '"old"'},
        chunks=[PAYLOAD[:CUT]],
        error=httpx.RemoteProtocolError('lost'),
    )
    second = ScriptedResponse(200, {'ETag': '"new"'}, chunks=[new_payload])
    stub = ScriptedClient([first, second])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted):
            await _stream(downloader, tmp_path)
        await _stream(downloader, tmp_path)
        assert (tmp_path / '0').read_bytes() == new_payload
    # 第二次请求确实带了旧 etag（If-Range），服务端据此决定回 200
    _, headers2 = stub.requests[1]
    assert headers2['If-Range'] == '"old"'


async def test_lfs_resume_verifies_oid(httpserver, tmp_path):
    """LFS 实体续传：已有字节补喂 SHA-256，收尾整体比对 oid 通过。"""
    oid = hashlib.sha256(PAYLOAD).hexdigest()
    first = ScriptedResponse(
        200,
        {'ETag': '"v1"'},
        chunks=[PAYLOAD[:CUT]],
        error=httpx.RemoteProtocolError('lost'),
    )
    second = ScriptedResponse(
        206,
        {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}', 'ETag': '"v1"'},
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([first, second])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted):
            await _stream(downloader, tmp_path, oid=oid)
        await _stream(downloader, tmp_path, oid=oid)
        assert (tmp_path / '0').read_bytes() == PAYLOAD


async def test_lfs_resume_resets_digest_when_range_is_ignored(httpserver, tmp_path):
    """LFS 续传收到 200 全量响应时，旧碎片不得混入本次 SHA-256。"""
    oid = hashlib.sha256(PAYLOAD).hexdigest()
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    write_resume_state(
        partial,
        _checkpoint_state(key=resume_key_for_url(URL), size=len(PAYLOAD), etag='"old"', lfs=True, oid=oid),
    )
    stub = ScriptedClient([ScriptedResponse(200, {'ETag': '"new"'}, chunks=[PAYLOAD])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, oid=oid, lfs=True)

    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert stub.requests[0][1]['Range'] == f'bytes={CUT}-'
    assert stub.requests[0][1]['If-Range'] == '"old"'
    assert not partial.exists()
    assert not meta_path(partial).exists()


async def test_raw_resume_resets_git_blob_digest_when_range_is_ignored(httpserver, tmp_path):
    """raw 收到 200 全量响应时，也要丢弃旧碎片的 Git blob 哈希状态。"""
    expected = git_blob_sha(PAYLOAD)
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    write_resume_state(
        partial,
        _checkpoint_state(key=resume_key_for_url(URL), size=len(PAYLOAD), etag='"old"', lfs=False),
    )
    stub = ScriptedClient([ScriptedResponse(200, {'ETag': '"new"'}, chunks=[PAYLOAD])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, git_sha=expected)

    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert not partial.exists()
    assert not meta_path(partial).exists()


async def test_lfs_resume_seeds_digest_in_worker(httpserver, tmp_path, monkeypatch):
    """续传哈希预填整体经工作线程执行，Range 请求和回调结果保持不变。"""
    oid = hashlib.sha256(PAYLOAD).hexdigest()
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    write_resume_state(
        partial,
        _checkpoint_state(key=resume_key_for_url(URL), size=len(PAYLOAD), etag='"v1"', lfs=True, oid=oid),
    )
    response = ScriptedResponse(
        206,
        {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}', 'ETag': '"v1"'},
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([response])
    seed_calls = []
    real_to_thread = download_transfer.asyncio.to_thread

    async def recorded_to_thread(func, /, *args, **kwargs):
        if func is download_transfer._seed_digest:
            seed_calls.append((args, kwargs))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(download_transfer.asyncio, 'to_thread', recorded_to_thread)
    seen = []
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, oid=oid, lfs=True, on_bytes=seen.append)

    assert len(seed_calls) == 1
    assert seed_calls[0][0][0] == partial
    assert seed_calls[0][0][2] == 7
    assert seed_calls[0][1]['downloaded'] == CUT
    assert seed_calls[0][1]['expected_prefix'] == hashlib.sha256(PAYLOAD[:CUT]).hexdigest()
    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert seen == [len(PAYLOAD) - CUT]
    assert stub.requests[0][1]['Range'] == f'bytes={CUT}-'


async def test_range_not_satisfiable_finalizes(httpserver, tmp_path):
    """本地碎片已完整时服务端回 416：零字节下载，校验收尾 + 原子替换。"""
    _stage_partial(tmp_path, cut=len(PAYLOAD))
    stub = ScriptedClient([ScriptedResponse(416)])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)
        assert (tmp_path / '0').read_bytes() == PAYLOAD
        assert not (tmp_path / '0.part').exists()
        assert not meta_path(tmp_path / '0.part').exists()


async def test_raw_resume_rejects_changed_prefix(httpserver, tmp_path):
    """前缀与检查点不符时不发 Range，安全回退到全量下载。"""
    _stage_partial(tmp_path)
    partial = tmp_path / '0.part'
    partial.write_bytes(b'X' * CUT)
    stub = ScriptedClient([ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, git_sha=git_blob_sha(PAYLOAD))

    assert 'Range' not in stub.requests[0][1]
    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert not partial.exists()
    assert not meta_path(partial).exists()


async def test_raw_completed_partial_hash_checked_before_416_promotion(httpserver, tmp_path):
    _stage_partial(tmp_path, cut=len(PAYLOAD))
    partial = tmp_path / '0.part'
    changed = b'X' * len(PAYLOAD)
    partial.write_bytes(changed)
    state = read_resume_state(partial)
    assert state is not None
    # 前缀检查点本身有效，最终仍必须服从 Provider 给出的 Git 内容身份。
    write_resume_state(
        partial,
        _checkpoint_state(
            key=state.key,
            size=state.size,
            etag=state.etag,
            lfs=state.lfs,
            cut=len(PAYLOAD),
            content=changed,
        ),
    )
    stub = ScriptedClient([ScriptedResponse(416)])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadHashMismatch):
            await _stream(downloader, tmp_path, git_sha=git_blob_sha(PAYLOAD))
    assert not partial.exists()
    assert not meta_path(partial).exists()
    assert not (tmp_path / '0').exists()


async def test_range_not_satisfiable_incomplete_partial_is_corrupt(httpserver, tmp_path):
    """416 但碎片不完整：视为损坏，删除碎片并抛 size mismatch。"""
    _stage_partial(tmp_path, cut=CUT)
    stub = ScriptedClient([ScriptedResponse(416)])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path)
        # 损坏清理：碎片与 sidecar 一起删除
        assert not (tmp_path / '0.part').exists()
        assert not meta_path(tmp_path / '0.part').exists()


@pytest.mark.parametrize(
    'content_range',
    [
        f'bytes 3-{len(PAYLOAD) - 1}/{len(PAYLOAD)}',  # 起点不是本地碎片大小
        f'bytes {CUT}-{len(PAYLOAD)}/{len(PAYLOAD)}',  # 结束位置越过文件末尾
        f'bytes {len(PAYLOAD)}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}',  # start > end
        f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD) - 1}',  # 声明总大小错误
        f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)} trailing',  # 尾随垃圾文本
        f'bytes {CUT}-{len(PAYLOAD) - 1}/*',  # 总大小未知
        None,  # 缺少 Content-Range
    ],
)
async def test_resume_invalid_content_range_treated_as_corrupt(httpserver, tmp_path, content_range):
    """任何范围字段不匹配都拒绝写盘；下次调用能从零安全重下。"""
    _stage_partial(tmp_path, cut=CUT)
    headers = {} if content_range is None else {'Content-Range': content_range}
    # 即使响应体恰好是剩余内容，也不能用它弥补不可信的响应元数据。
    wrong = ScriptedResponse(206, headers, chunks=[PAYLOAD[CUT:]])
    fresh = ScriptedResponse(200, {'ETag': '"v2"'}, chunks=[PAYLOAD])
    stub = ScriptedClient([wrong, fresh])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path)
        assert not (tmp_path / '0.part').exists()
        assert not meta_path(tmp_path / '0.part').exists()
        # 损坏碎片和 sidecar 已清理，第二次调用应从头下载并成功。
        await _stream(downloader, tmp_path)
        assert (tmp_path / '0').read_bytes() == PAYLOAD


@pytest.mark.parametrize('response_etag', ['"v2"', None])
async def test_resume_rejects_changed_or_missing_etag(httpserver, tmp_path, response_etag):
    """保存了强 ETag 时，206 改变或省略它都不能继续拼接。"""
    _stage_partial(tmp_path, cut=CUT)
    headers = {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}'}
    if response_etag is not None:
        headers['ETag'] = response_etag
    stub = ScriptedClient([ScriptedResponse(206, headers, chunks=[PAYLOAD[CUT:]])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path)
    assert not (tmp_path / '0.part').exists()
    assert not meta_path(tmp_path / '0.part').exists()


async def test_weak_etag_is_not_used_for_if_range(httpserver, tmp_path):
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    write_resume_state(
        partial,
        _checkpoint_state(key=resume_key_for_url(URL), size=len(PAYLOAD), etag='W/"v1"', lfs=False),
    )
    response = ScriptedResponse(
        206,
        {
            'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}',
            'ETag': 'W/"v1"',
        },
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([response])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert 'If-Range' not in stub.requests[0][1]
    assert (tmp_path / '0').read_bytes() == PAYLOAD


@pytest.mark.parametrize(
    'headers',
    [
        {'Content-Length': 'not-a-number'},
        {'Content-Length': '-1'},
        {'Content-Length': str(len(PAYLOAD) - 1)},
        {'Content-Encoding': 'gzip'},
    ],
)
async def test_full_response_rejects_invalid_entity_headers(httpserver, tmp_path, headers):
    """全量响应在写盘前拒绝非法长度、错误总长度和压缩编码。"""
    stub = ScriptedClient([ScriptedResponse(200, headers, chunks=[PAYLOAD])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path)
    assert not (tmp_path / '0.part').exists()
    assert not meta_path(tmp_path / '0.part').exists()
    assert not (tmp_path / '0').exists()


async def test_resume_rejects_content_length_other_than_remaining_bytes(httpserver, tmp_path):
    """206 的 Content-Length 必须是剩余字节数，而不是整个文件大小。"""
    _stage_partial(tmp_path, cut=CUT)
    response = ScriptedResponse(
        206,
        {
            'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}',
            'Content-Length': str(len(PAYLOAD)),
            'ETag': '"v1"',
        },
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([response])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path)
    assert not (tmp_path / '0.part').exists()
    assert not meta_path(tmp_path / '0.part').exists()
    assert not (tmp_path / '0').exists()


async def test_pointer_redownload_keeps_lfs_fragment(httpserver, tmp_path):
    """pointer 碎片（.part）与实体碎片（.lfs.part）分后缀：重下 pointer 不清实体碎片。

    回归测试：真实仓库 e2e 发现，断点续传重下 pointer 时，raw 阶段会把
    已保留的实体碎片当作"残留垃圾"删除，导致实体续传永远失效。
    """
    # 预置"上次实体下到一半"的现场
    entity_partial = tmp_path / '0.lfs.part'
    entity_partial.write_bytes(PAYLOAD[:CUT])
    oid = hashlib.sha256(PAYLOAD).hexdigest()
    write_resume_state(
        entity_partial,
        _checkpoint_state(key=resume_key_for_url(URL), size=len(PAYLOAD), etag='"v1"', lfs=True, oid=oid),
    )
    # 同时残留一份无 sidecar 的 pointer 垃圾碎片
    (tmp_path / '0.part').write_bytes(b'x' * 50)
    pointer = ScriptedResponse(200, chunks=[b'version https://git-lfs.github.com/spec/v1\n'])
    rest = ScriptedResponse(
        206,
        {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}', 'ETag': '"v1"'},
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([pointer, rest])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        # raw/pointer 阶段：清掉垃圾 pointer 碎片，但实体碎片必须原样保留
        await downloader._stream(URL, tmp_path / '0', 'a.json', 43, headers=dict(HEADERS))
        assert entity_partial.read_bytes() == PAYLOAD[:CUT]
        assert not (tmp_path / '0.part').exists()  # pointer 垃圾已清并转正
        # 实体阶段（.lfs.part 后缀）：从断点续传，一次成功
        await downloader._stream(
            URL,
            tmp_path / '0',
            'a.json',
            len(PAYLOAD),
            headers=dict(HEADERS),
            oid=hashlib.sha256(PAYLOAD).hexdigest(),
            lfs=True,
            part_suffix='.lfs.part',
        )
        assert (tmp_path / '0').read_bytes() == PAYLOAD
        assert not entity_partial.exists()
        assert not meta_path(entity_partial).exists()


async def test_lfs_entity_uses_separate_partial_suffix(httpserver, tmp_path):
    """接线测试：raw/pointer 碎片用 .part，LFS 实体碎片用 .lfs.part（C11 隔离）。

    回归测试：补丁曾把 ``.lfs.part`` 错加到 raw 调用上、实体调用漏加，
    单文件字节级测试仍"碰巧通过"，靠真实 e2e 轮询才暴露——此测试锁死接线。
    """
    from tests.downloader.support import (
        BATCH_URI,
        batch_dict,
        entry,
        json_response,
        pointer_bytes,
        register_pointer_then_object,
    )

    ptr = pointer_bytes(DATA_ := b'[{"lfs":true}]' * 3)
    register_pointer_then_object(httpserver, ptr, DATA_)
    httpserver.expect_request(BATCH_URI).respond_with_response(
        json_response(batch_dict(DATA_, href=httpserver.url_for('/lfs-object')))
    )
    seen: list[tuple[int, str]] = []
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        orig = downloader._stream

        async def spy(url, destination, path, size, **kwargs):
            seen.append((size, kwargs.get('part_suffix', '.part')))
            return await orig(url, destination, path, size, **kwargs)

        downloader._stream = spy  # type: ignore[assignment]
        await downloader.download([entry('a.json', len(ptr))])
    # raw/pointer 阶段默认 .part；实体阶段必须 .lfs.part
    assert sorted(seen) == [(len(DATA_), '.lfs.part'), (len(ptr), '.part')]


@pytest.mark.parametrize(
    'staged',
    ['orphan_part', 'url_mismatch', 'size_mismatch', 'corrupt_meta'],
)
async def test_stale_fragment_restarts_full_download(httpserver, tmp_path, staged):
    """sidecar 缺失 / URL 或大小不匹配 / 内容损坏：一律视为残留垃圾全量重下。"""
    partial = tmp_path / '0.part'
    if staged == 'orphan_part':
        partial.write_bytes(b'junk-bytes')
    elif staged == 'url_mismatch':
        partial.write_bytes(PAYLOAD[:CUT])
        write_resume_state(
            partial,
            ResumeState(key=resume_key_for_url('http://other.example/x'), size=len(PAYLOAD), etag=None, lfs=False),
        )
    elif staged == 'size_mismatch':
        partial.write_bytes(PAYLOAD[:CUT])
        write_resume_state(
            partial,
            ResumeState(key=resume_key_for_url(URL), size=len(PAYLOAD) + 1, etag=None, lfs=False),
        )
    else:  # corrupt_meta
        partial.write_bytes(PAYLOAD[:CUT])
        meta_path(partial).write_text('{corrupt', encoding='utf-8')
    stub = ScriptedClient([ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)
        assert (tmp_path / '0').read_bytes() == PAYLOAD
    # 全量重下：请求不带 Range 头
    _, sent = stub.requests[0]
    assert 'Range' not in sent


async def test_lfs_resume_across_presigned_url_rotation(httpserver, tmp_path):
    """预签名 URL 存储续传：URL 变了但 (oid, size) 一致，仍从断点续传。

    回归场景：Gitea LFS 存储为 MinIO/S3 直链时，每次 Batch 返回的签名
    URL 都不同（签名/过期时间变化）；旧 sidecar 按 URL 匹配会把碎片当
    垃圾清掉，进程重启/重跑后续传永久退化为全量重下。
    """
    old_url = 'http://minio.example/signed?expiry=1'
    new_url = 'http://minio.example/signed?expiry=2'
    oid = hashlib.sha256(PAYLOAD).hexdigest()
    entity_partial = tmp_path / '0.lfs.part'
    entity_partial.write_bytes(PAYLOAD[:CUT])
    write_resume_state(
        entity_partial,
        _checkpoint_state(key=resume_key_for_url(old_url), size=len(PAYLOAD), etag='"v1"', lfs=True, oid=oid),
    )
    rest = ScriptedResponse(
        206,
        {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}', 'ETag': '"v1"'},
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([rest])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await downloader._stream(
            new_url,
            tmp_path / '0',
            'a.json',
            len(PAYLOAD),
            headers=dict(HEADERS),
            oid=oid,
            lfs=True,
            part_suffix='.lfs.part',
        )
        assert (tmp_path / '0').read_bytes() == PAYLOAD
    # 续传请求发向新 URL，带 Range/If-Range 且只收剩余字节
    url1, headers1 = stub.requests[0]
    assert url1 == new_url
    assert headers1['Range'] == f'bytes={CUT}-'
    assert headers1['If-Range'] == '"v1"'


async def test_lfs_oid_mismatch_restarts_full(httpserver, tmp_path):
    """sidecar 的 oid 与当前任务不同：内容寻址下必然是两个对象，视为垃圾全量重下。"""
    other_oid = hashlib.sha256(b'other-content').hexdigest()
    partial = tmp_path / '0.lfs.part'
    partial.write_bytes(PAYLOAD[:CUT])
    write_resume_state(
        partial,
        _checkpoint_state(key=resume_key_for_url(URL), size=len(PAYLOAD), etag=None, lfs=True, oid=other_oid),
    )
    stub = ScriptedClient([ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await downloader._stream(
            URL,
            tmp_path / '0',
            'a.json',
            len(PAYLOAD),
            headers=dict(HEADERS),
            oid=hashlib.sha256(PAYLOAD).hexdigest(),
            lfs=True,
            part_suffix='.lfs.part',
        )
        assert (tmp_path / '0').read_bytes() == PAYLOAD
    # 全量重下：请求不带 Range 头
    _, sent = stub.requests[0]
    assert 'Range' not in sent


async def test_sidecar_never_persists_signed_url(httpserver, tmp_path):
    signed_url = 'http://objects.example/data?X-Amz-Signature=secret-signature&token=secret-token'
    first = ScriptedResponse(
        200,
        {'ETag': '"v1"'},
        chunks=[PAYLOAD[:CUT]],
        error=httpx.RemoteProtocolError('connection lost'),
    )
    stub = ScriptedClient([first])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted):
            await downloader._stream(
                signed_url,
                tmp_path / '0',
                'a.json',
                len(PAYLOAD),
                headers=dict(HEADERS),
                lfs=True,
                oid=hashlib.sha256(PAYLOAD).hexdigest(),
            )
    metadata = meta_path(tmp_path / '0.part').read_text(encoding='utf-8')
    assert signed_url not in metadata
    assert 'secret-signature' not in metadata
    assert 'secret-token' not in metadata
    assert 'X-Amz-Signature' not in metadata
    assert '"url"' not in metadata


def test_legacy_sidecar_with_raw_url_is_not_trusted(tmp_path):
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    meta_path(partial).write_text(
        '{"url":"https://user:secret@example.test/object?signature=secret","size":16,'
        '"etag":null,"lfs":false,"oid":null}',
        encoding='utf-8',
    )
    assert read_resume_state(partial) is None


def test_resume_state_atomic_write_roundtrip(tmp_path):
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    expected = ResumeState(
        key=resume_key_for_url(URL),
        size=len(PAYLOAD),
        etag='"v1"',
        last_modified='Wed, 01 Apr 2026 00:00:00 GMT',
        lfs=False,
    )

    write_resume_state(partial, expected)

    assert read_resume_state(partial) == expected
    # 正式替换完成后不得遗留临时 JSON，读取路径也只认正式 sidecar。
    assert not (tmp_path / '0.part.meta.tmp').exists()


def test_clear_resume_state_removes_temporary_meta(tmp_path):
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    write_resume_state(
        partial,
        ResumeState(key=resume_key_for_url(URL), size=len(PAYLOAD), etag=None, lfs=False),
    )
    temporary = tmp_path / '0.part.meta.tmp'
    temporary.write_text('{unfinished', encoding='utf-8')

    clear_resume_state(partial)

    assert not meta_path(partial).exists()
    assert not temporary.exists()


def test_resume_state_write_failure_preserves_previous_meta(tmp_path, monkeypatch):
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    previous = ResumeState(key=resume_key_for_url(URL), size=len(PAYLOAD), etag='"old"', lfs=False)
    write_resume_state(partial, previous)
    original_bytes = meta_path(partial).read_bytes()
    real_write_text = Path.write_text

    def fail_temporary_write(self, *args, **kwargs):
        if self.name == '0.part.meta.tmp':
            raise OSError('模拟临时 sidecar 写入失败')
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'write_text', fail_temporary_write)
    replacement = ResumeState(key=resume_key_for_url(URL), size=len(PAYLOAD), etag='"new"', lfs=False)
    with pytest.raises(OSError, match='模拟临时 sidecar 写入失败'):
        write_resume_state(partial, replacement)

    # 新 JSON 未写完就不能替换旧文件，上次断点仍可安全恢复。
    assert meta_path(partial).read_bytes() == original_bytes
    assert read_resume_state(partial) == previous


async def test_short_ranges_continue_in_order_without_progress_duplication(httpserver, tmp_path):
    """普通文件与 LFS 都能把多个合法短区间顺序拼成完整内容。"""
    for lfs in (False, True):
        root = tmp_path / ('lfs' if lfs else 'raw')
        root.mkdir()
        oid = hashlib.sha256(PAYLOAD).hexdigest() if lfs else None
        _stage_partial(root, lfs=lfs, oid=oid)
        ranges = [(CUT, 8), (9, 11), (12, len(PAYLOAD) - 1)]
        responses = []
        for start, end in ranges:
            body = PAYLOAD[start : end + 1]
            responses.append(
                ScriptedResponse(
                    206,
                    {
                        'Content-Range': f'bytes {start}-{end}/{len(PAYLOAD)}',
                        'Content-Length': str(len(body)),
                        'ETag': '"v1"',
                    },
                    chunks=[body],
                )
            )
        stub = ScriptedClient(responses)
        seen: list[int] = []
        async with make_downloader(httpserver, root, max_retries=0) as downloader:
            downloader._client = stub  # type: ignore[assignment]
            await _stream(downloader, root, on_bytes=seen.append, lfs=lfs, oid=oid)

        assert (root / '0').read_bytes() == PAYLOAD
        assert [headers['Range'] for _, headers in stub.requests] == ['bytes=7-', 'bytes=9-', 'bytes=12-']
        assert [headers['If-Range'] for _, headers in stub.requests] == ['"v1"'] * 3
        assert seen == [2, 3, 4]
        assert not (root / '0.part').exists()
        assert not meta_path(root / '0.part').exists()


async def test_short_range_normal_short_end_retries_from_saved_prefix(httpserver, tmp_path):
    """206 声明两字节却正常提前结束：保存已写的 1 字节，再从新偏移取剩余全部内容。"""
    _stage_partial(tmp_path)
    first = ScriptedResponse(
        206,
        {'Content-Range': f'bytes {CUT}-{CUT + 1}/{len(PAYLOAD)}', 'ETag': '"v1"'},
        chunks=[PAYLOAD[CUT : CUT + 1]],
    )
    second = ScriptedResponse(
        206,
        {
            'Content-Range': f'bytes {CUT + 1}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}',
            'ETag': '"v1"',
        },
        chunks=[PAYLOAD[CUT + 1 :]],
    )
    stub = ScriptedClient([first, second])
    async with make_downloader(
        httpserver,
        tmp_path,
        max_retries=1,
        backoff_base=0.001,
        backoff_cap=0.001,
    ) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert not (tmp_path / '0.part').exists()
    assert not meta_path(tmp_path / '0.part').exists()
    assert stub.requests[1][1]['Range'] == f'bytes={CUT + 1}-'
    assert stub.requests[1][1]['If-Range'] == '"v1"'


async def test_short_range_rejects_body_outside_declared_interval(httpserver, tmp_path):
    """声明两字节的区间，正文超出仍按损坏处理，不进入下一轮或正式文件。"""
    _stage_partial(tmp_path)
    stub = ScriptedClient(
        [
            ScriptedResponse(
                206,
                {'Content-Range': f'bytes {CUT}-{CUT + 1}/{len(PAYLOAD)}', 'ETag': '"v1"'},
                chunks=[PAYLOAD[CUT : CUT + 3]],
            )
        ]
    )
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path)

    assert not (tmp_path / '0.part').exists()
    assert not meta_path(tmp_path / '0.part').exists()
    assert not (tmp_path / '0').exists()


async def test_normal_short_end_exhaustion_keeps_checkpoint_for_next_call(httpserver, tmp_path):
    """正常短响应耗尽后保留已确认前缀和 sidecar，后续调用无需重下这些字节。"""
    stub = ScriptedClient([ScriptedResponse(200, {'ETag': '"v1"'}, chunks=[PAYLOAD[:CUT]])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted) as info:
            await _stream(downloader, tmp_path)

        assert info.value.original_code == 'GITEA_DOWNLOAD_ERROR'
        assert info.value.attempts == 1
        partial = tmp_path / '0.part'
        assert partial.read_bytes() == PAYLOAD[:CUT]
        state = read_resume_state(partial)
        assert state is not None
        assert state.downloaded_bytes == CUT
        assert state.prefix_sha256 == hashlib.sha256(PAYLOAD[:CUT]).hexdigest()
        assert not (tmp_path / '0').exists()

        fresh = ScriptedClient(
            [
                ScriptedResponse(
                    206,
                    {
                        'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}',
                        'ETag': '"v1"',
                    },
                    chunks=[PAYLOAD[CUT:]],
                )
            ]
        )
        downloader._client = fresh  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert (tmp_path / '0').read_bytes() == PAYLOAD
    assert not (tmp_path / '0.part').exists()
    assert not meta_path(tmp_path / '0.part').exists()
    assert fresh.requests[0][1]['Range'] == f'bytes={CUT}-'
    assert fresh.requests[0][1]['If-Range'] == '"v1"'


async def test_zero_byte_normal_end_is_retryable_and_keeps_empty_checkpoint(httpserver, tmp_path):
    """零字节正常结束也归入连接类可重试失败；无新增进展，重试耗尽仍保留空现场。"""
    stub = ScriptedClient([ScriptedResponse(200, {'ETag': '"v1"'})])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted) as info:
            await _stream(downloader, tmp_path)

    assert info.value.original_code == 'GITEA_DOWNLOAD_ERROR'
    assert info.value.attempts == 1
    partial = tmp_path / '0.part'
    assert partial.exists() and partial.stat().st_size == 0
    state = read_resume_state(partial)
    assert state is not None
    assert state.downloaded_bytes == 0
    assert state.prefix_sha256 == hashlib.sha256(b'').hexdigest()
    assert meta_path(partial).exists()
    assert not (tmp_path / '0').exists()


async def test_short_range_content_length_describes_interval(httpserver, tmp_path):
    """短区间的 Content-Length 是区间长度，不是全部剩余字节。"""
    _stage_partial(tmp_path)
    stub = ScriptedClient(
        [
            ScriptedResponse(
                206,
                {
                    'Content-Range': f'bytes {CUT}-{CUT + 1}/{len(PAYLOAD)}',
                    'Content-Length': str(len(PAYLOAD) - CUT),
                    'ETag': '"v1"',
                },
                chunks=[PAYLOAD[CUT : CUT + 2]],
            )
        ]
    )
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path)

    assert not (tmp_path / '0').exists()


async def test_last_modified_is_saved_and_used_when_strong_etag_is_absent(httpserver, tmp_path):
    modified = 'Wed, 01 Apr 2026 00:00:00 GMT'
    first = ScriptedResponse(
        200,
        {'Last-Modified': modified},
        chunks=[PAYLOAD[:CUT]],
        error=httpx.RemoteProtocolError('connection lost'),
    )
    second = ScriptedResponse(
        206,
        {
            'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}',
            'Last-Modified': modified,
        },
        chunks=[PAYLOAD[CUT:]],
    )
    stub = ScriptedClient([first, second])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(InmindHubRetryExhausted):
            await _stream(downloader, tmp_path)
        state = read_resume_state(tmp_path / '0.part')
        assert state is not None and state.last_modified == modified
        await _stream(downloader, tmp_path)

    assert stub.requests[1][1]['If-Range'] == modified
    assert (tmp_path / '0').read_bytes() == PAYLOAD


@pytest.mark.parametrize('etag', [None, 'W/"v1"'])
async def test_last_modified_is_fallback_for_missing_or_weak_etag(httpserver, tmp_path, etag):
    modified = 'Wed, 01 Apr 2026 00:00:00 GMT'
    _stage_partial(tmp_path, etag=etag, last_modified=modified)
    stub = ScriptedClient(
        [
            ScriptedResponse(
                206,
                {
                    'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}',
                    'ETag': etag,
                    'Last-Modified': modified,
                },
                chunks=[PAYLOAD[CUT:]],
            )
        ]
    )
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert stub.requests[0][1]['If-Range'] == modified
    assert (tmp_path / '0').read_bytes() == PAYLOAD


@pytest.mark.parametrize('response_modified', [None, 'Thu, 02 Apr 2026 00:00:00 GMT'])
async def test_last_modified_change_or_omission_rejects_resume(httpserver, tmp_path, response_modified):
    modified = 'Wed, 01 Apr 2026 00:00:00 GMT'
    _stage_partial(tmp_path, etag=None, last_modified=modified)
    headers = {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}'}
    if response_modified is not None:
        headers['Last-Modified'] = response_modified
    stub = ScriptedClient([ScriptedResponse(206, headers, chunks=[PAYLOAD[CUT:]])])
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path)

    assert not (tmp_path / '0.part').exists()
    assert not meta_path(tmp_path / '0.part').exists()


async def test_strong_etag_takes_precedence_over_last_modified(httpserver, tmp_path):
    _stage_partial(tmp_path, etag='"v1"', last_modified='Wed, 01 Apr 2026 00:00:00 GMT')
    stub = ScriptedClient(
        [
            ScriptedResponse(
                206,
                {
                    'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD)}',
                    'ETag': '"v1"',
                },
                chunks=[PAYLOAD[CUT:]],
            )
        ]
    )
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path)

    assert stub.requests[0][1]['If-Range'] == '"v1"'
    assert (tmp_path / '0').read_bytes() == PAYLOAD


def test_resume_state_rejects_non_string_last_modified(tmp_path):
    partial = tmp_path / '0.part'
    partial.write_bytes(PAYLOAD[:CUT])
    meta_path(partial).write_text(
        '{"key":"abc","size":16,"etag":null,"last_modified":123,"lfs":false,"oid":null}',
        encoding='utf-8',
    )

    assert read_resume_state(partial) is None


async def test_lfs_html_range_response_retries_full_once(httpserver, tmp_path):
    oid = hashlib.sha256(PAYLOAD).hexdigest()
    _stage_partial(tmp_path, lfs=True, oid=oid)
    stub = ScriptedClient(
        [
            ScriptedResponse(200, {'Content-Type': 'text/html; charset=UTF-8'}, chunks=[b'<html>error</html>']),
            ScriptedResponse(200, {'Content-Type': 'application/octet-stream'}, chunks=[PAYLOAD]),
        ]
    )
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, lfs=True, oid=oid)

    assert stub.requests[0][1]['Range'] == f'bytes={CUT}-'
    assert 'Range' not in stub.requests[1][1]
    assert 'If-Range' not in stub.requests[1][1]
    assert (tmp_path / '0').read_bytes() == PAYLOAD


async def test_lfs_html_response_after_full_fallback_is_rejected(httpserver, tmp_path):
    oid = hashlib.sha256(PAYLOAD).hexdigest()
    _stage_partial(tmp_path, lfs=True, oid=oid)
    responses = [ScriptedResponse(200, {'Content-Type': 'text/html'}, chunks=[b'<html>error</html>']) for _ in range(2)]
    stub = ScriptedClient(responses)
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        with pytest.raises(GiteaDownloadSizeMismatch):
            await _stream(downloader, tmp_path, lfs=True, oid=oid)

    assert len(stub.requests) == 2
    assert 'Range' not in stub.requests[1][1]
    assert not (tmp_path / '0').exists()
    assert not (tmp_path / '0.part').exists()


async def test_lfs_incomplete_416_retries_full_once(httpserver, tmp_path):
    oid = hashlib.sha256(PAYLOAD).hexdigest()
    _stage_partial(tmp_path, lfs=True, oid=oid)
    stub = ScriptedClient(
        [
            ScriptedResponse(416, {'Content-Range': f'bytes */{CUT}'}),
            ScriptedResponse(200, {'Content-Type': 'application/octet-stream'}, chunks=[PAYLOAD]),
        ]
    )
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, lfs=True, oid=oid)

    assert stub.requests[0][1]['Range'] == f'bytes={CUT}-'
    assert 'Range' not in stub.requests[1][1]
    assert (tmp_path / '0').read_bytes() == PAYLOAD


async def test_lfs_invalid_206_retries_full_once(httpserver, tmp_path):
    oid = hashlib.sha256(PAYLOAD).hexdigest()
    _stage_partial(tmp_path, lfs=True, oid=oid)
    stub = ScriptedClient(
        [
            ScriptedResponse(
                206,
                {'Content-Range': f'bytes {CUT}-{len(PAYLOAD) - 1}/{len(PAYLOAD) - 1}', 'ETag': '"v1"'},
                chunks=[PAYLOAD[CUT:]],
            ),
            ScriptedResponse(200, {'Content-Type': 'application/octet-stream'}, chunks=[PAYLOAD]),
        ]
    )
    async with make_downloader(httpserver, tmp_path, max_retries=0) as downloader:
        downloader._client = stub  # type: ignore[assignment]
        await _stream(downloader, tmp_path, lfs=True, oid=oid)

    assert 'Range' not in stub.requests[1][1]
    assert (tmp_path / '0').read_bytes() == PAYLOAD
