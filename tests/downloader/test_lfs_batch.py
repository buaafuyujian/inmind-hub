"""下载批量协商：多对象协议校验、去重分批、串行/并发接入及错误隔离。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections import Counter

import httpx
import pytest
from werkzeug import Request, Response

from inmind_hub.downloader.artifacts import FetchRequest
from inmind_hub.downloader.batch import LfsBatchRequester
from inmind_hub.errors import GiteaLfsInvalidResponse, GiteaLfsObjectError, InmindHubRetryExhausted
from inmind_hub.progress import TransferHandle
from inmind_hub.retry import RetryPolicy
from tests.downloader.support import (
    BATCH_URI,
    DATA,
    RAW_RE,
    TOKEN,
    entry,
    json_response,
    make_downloader,
    pointer_bytes,
)


def _oid(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _batch_objects(request: Request) -> list[tuple[str, int]]:
    assert request.method == 'POST'
    assert request.headers.get('Authorization') == f'token {TOKEN}'
    body = json.loads(request.data)
    assert body['operation'] == 'download'
    assert body['transfers'] == ['basic']
    return [(item['oid'], item['size']) for item in body['objects']]


@pytest.mark.parametrize('workers', [1, 4], ids=['serial', 'concurrent'])
async def test_download_groups_distinct_lfs_oids_by_download_batch_size(threaded_server, tmp_path, workers):
    contents = {f'f{i}.bin': bytes([65 + i]) * (16 + i) for i in range(5)}
    pointers = {name: pointer_bytes(content) for name, content in contents.items()}
    by_oid = {_oid(content): (name, content) for name, content in contents.items()}
    batches: list[list[tuple[str, int]]] = []
    entities: Counter[str] = Counter()
    lock = threading.Lock()

    def raw_handler(request: Request) -> Response:
        return Response(response=pointers[request.path.rsplit('/', 1)[-1]], content_type='application/octet-stream')

    def batch_handler(request: Request) -> Response:
        objects = _batch_objects(request)
        with lock:
            batches.append(objects)
        rows = []
        for oid, size in reversed(objects):
            name, _ = by_oid[oid]
            rows.append(
                {
                    'oid': oid,
                    'size': size,
                    'authenticated': True,
                    'actions': {'download': {'href': threaded_server.url_for(f'/objects/{name}')}},
                }
            )
        return json_response({'objects': rows})

    def entity_handler(request: Request) -> Response:
        name = request.path.rsplit('/', 1)[-1]
        with lock:
            entities[name] += 1
        return Response(response=contents[name], content_type='application/octet-stream')

    threaded_server.expect_request(RAW_RE).respond_with_handler(raw_handler)
    threaded_server.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    threaded_server.expect_request('/objects/f0.bin').respond_with_handler(entity_handler)
    threaded_server.expect_request('/objects/f1.bin').respond_with_handler(entity_handler)
    threaded_server.expect_request('/objects/f2.bin').respond_with_handler(entity_handler)
    threaded_server.expect_request('/objects/f3.bin').respond_with_handler(entity_handler)
    threaded_server.expect_request('/objects/f4.bin').respond_with_handler(entity_handler)

    files = [entry(name, len(pointer)) for name, pointer in pointers.items()]
    async with make_downloader(
        threaded_server,
        tmp_path,
        max_workers=workers,
        lfs_download_batch_size=2,
        max_retries=0,
    ) as downloader:
        result = await downloader.download(files)

    assert [item.path for item in result] == list(contents)
    for name, content in contents.items():
        assert (tmp_path / name).read_bytes() == content
    assert [len(batch) for batch in batches] == [2, 2, 1]
    assert {oid for batch in batches for oid, _ in batch} == set(by_oid)
    assert set(entities) == set(contents)
    assert set(entities.values()) == {1}


@pytest.mark.parametrize('workers', [1, 4], ids=['serial', 'concurrent'])
async def test_mixed_batch_keeps_regular_files_out_and_deduplicates_oid(threaded_server, tmp_path, workers):
    content_a = b'A' * 40
    content_b = b'B' * 41
    ptr_a = pointer_bytes(content_a)
    ptr_b = pointer_bytes(content_b)
    raw = {'normal.json': DATA, 'a.bin': ptr_a, 'dup.bin': ptr_a, 'b.bin': ptr_b}
    batches: list[list[tuple[str, int]]] = []
    entities: Counter[str] = Counter()
    lock = threading.Lock()

    def raw_handler(request: Request) -> Response:
        return Response(response=raw[request.path.rsplit('/', 1)[-1]])

    def batch_handler(request: Request) -> Response:
        objects = _batch_objects(request)
        with lock:
            batches.append(objects)
        lookup = {_oid(content_a): ('a', content_a), _oid(content_b): ('b', content_b)}
        rows = []
        for oid, size in reversed(objects):
            name, content = lookup[oid]
            assert size == len(content)
            rows.append(
                {
                    'oid': oid,
                    'size': size,
                    'authenticated': True,
                    'actions': {'download': {'href': threaded_server.url_for(f'/mixed/{name}')}},
                }
            )
        return json_response({'objects': rows})

    def entity_handler(request: Request) -> Response:
        name = request.path.rsplit('/', 1)[-1]
        with lock:
            entities[name] += 1
        return Response(response=content_a if name == 'a' else content_b)

    threaded_server.expect_request(RAW_RE).respond_with_handler(raw_handler)
    threaded_server.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    threaded_server.expect_request('/mixed/a').respond_with_handler(entity_handler)
    threaded_server.expect_request('/mixed/b').respond_with_handler(entity_handler)
    files = [
        entry('normal.json', len(DATA)),
        entry('a.bin', len(ptr_a)),
        entry('dup.bin', len(ptr_a)),
        entry('b.bin', len(ptr_b)),
    ]
    async with make_downloader(
        threaded_server,
        tmp_path,
        max_workers=workers,
        lfs_download_batch_size=50,
        max_retries=0,
    ) as downloader:
        result = await downloader.download(files)

    assert [item.path for item in result] == ['normal.json', 'a.bin', 'dup.bin', 'b.bin']
    assert (tmp_path / 'normal.json').read_bytes() == DATA
    assert (tmp_path / 'a.bin').read_bytes() == content_a
    assert (tmp_path / 'dup.bin').read_bytes() == content_a
    assert (tmp_path / 'b.bin').read_bytes() == content_b
    assert len(batches) == 1
    assert [oid for oid, _ in batches[0]] == [_oid(content_a), _oid(content_b)]
    assert entities == {'a': 1, 'b': 1}


async def test_multi_object_batch_transient_failure_retries_same_shared_request(threaded_server, tmp_path):
    contents = {'a.bin': b'A' * 32, 'b.bin': b'B' * 33}
    pointers = {name: pointer_bytes(content) for name, content in contents.items()}
    by_oid = {_oid(content): (name, content) for name, content in contents.items()}
    batches: list[list[tuple[str, int]]] = []
    entities: Counter[str] = Counter()
    lock = threading.Lock()

    def raw_handler(request: Request) -> Response:
        return Response(response=pointers[request.path.rsplit('/', 1)[-1]])

    def batch_handler(request: Request) -> Response:
        objects = _batch_objects(request)
        with lock:
            batches.append(objects)
            first = len(batches) == 1
        if first:
            return json_response({}, status=503)
        rows = []
        for oid, size in reversed(objects):
            name, _ = by_oid[oid]
            rows.append(
                {
                    'oid': oid,
                    'size': size,
                    'authenticated': True,
                    'actions': {'download': {'href': threaded_server.url_for(f'/retry/{name}')}},
                }
            )
        return json_response({'objects': rows})

    def entity_handler(request: Request) -> Response:
        name = request.path.rsplit('/', 1)[-1]
        with lock:
            entities[name] += 1
        return Response(response=contents[name])

    threaded_server.expect_request(RAW_RE).respond_with_handler(raw_handler)
    threaded_server.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    threaded_server.expect_request('/retry/a.bin').respond_with_handler(entity_handler)
    threaded_server.expect_request('/retry/b.bin').respond_with_handler(entity_handler)
    files = [entry(name, len(pointer)) for name, pointer in pointers.items()]
    async with make_downloader(
        threaded_server,
        tmp_path,
        max_workers=1,
        lfs_download_batch_size=50,
        max_retries=1,
        backoff_base=0.001,
        backoff_cap=0.001,
    ) as downloader:
        await downloader.download(files)

    assert len(batches) == 2
    assert batches[0] == batches[1]
    assert [oid for oid, _ in batches[0]] == [_oid(contents['a.bin']), _oid(contents['b.bin'])]
    assert entities == {'a.bin': 1, 'b.bin': 1}
    assert (tmp_path / 'a.bin').read_bytes() == contents['a.bin']
    assert (tmp_path / 'b.bin').read_bytes() == contents['b.bin']


async def test_entity_retry_is_local_until_exhausted_then_fail_fast(threaded_server, tmp_path):
    content_a, content_b = b'A' * 48, b'B' * 49
    ptr_a, ptr_b = pointer_bytes(content_a), pointer_bytes(content_b)
    lookup = {_oid(content_a): ('a', content_a), _oid(content_b): ('b', content_b)}
    a_failed = threading.Event()
    counts: Counter[str] = Counter()
    lock = threading.Lock()

    def raw_handler(request: Request) -> Response:
        return Response(response=ptr_a if request.path.endswith('/a.bin') else ptr_b)

    def batch_handler(request: Request) -> Response:
        rows = []
        for oid, size in _batch_objects(request):
            name, _ = lookup[oid]
            rows.append(
                {
                    'oid': oid,
                    'size': size,
                    'authenticated': True,
                    'actions': {'download': {'href': threaded_server.url_for(f'/entities/{name}')}},
                }
            )
        return json_response({'objects': list(reversed(rows))})

    def entity_handler(request: Request) -> Response:
        name = request.path.rsplit('/', 1)[-1]
        with lock:
            counts[name] += 1
            attempt = counts[name]
        if name == 'a':
            if attempt == 1:
                a_failed.set()
            return Response(response=b'boom', status=500)
        assert a_failed.wait(timeout=2)
        return Response(response=content_b)

    threaded_server.expect_request(RAW_RE).respond_with_handler(raw_handler)
    threaded_server.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    threaded_server.expect_request('/entities/a').respond_with_handler(entity_handler)
    threaded_server.expect_request('/entities/b').respond_with_handler(entity_handler)
    target = tmp_path / 'target'
    target.mkdir()
    requests = [
        FetchRequest(entry('a.bin', len(ptr_a)), target / 'a.bin'),
        FetchRequest(entry('b.bin', len(ptr_b)), target / 'b.bin'),
    ]
    async with make_downloader(
        threaded_server,
        target,
        max_workers=2,
        lfs_download_batch_size=50,
        max_retries=1,
        backoff_base=0.2,
        backoff_cap=0.2,
    ) as downloader:
        with pytest.raises(InmindHubRetryExhausted) as info:
            await downloader.fetch(requests)

    assert info.value.path == 'a.bin'
    assert info.value.attempts == 2
    assert counts == {'a': 2, 'b': 1}
    assert (target / 'b.bin').read_bytes() == content_b


async def test_entity_exhaustion_cancels_slow_sibling_in_same_batch(threaded_server, tmp_path):
    content_a, content_c = b'A' * 52, b'C' * 53
    ptr_a, ptr_c = pointer_bytes(content_a), pointer_bytes(content_c)
    lookup = {_oid(content_a): ('a', content_a), _oid(content_c): ('c', content_c)}
    c_started = threading.Event()
    release_c = threading.Event()
    counts: Counter[str] = Counter()
    lock = threading.Lock()

    def raw_handler(request: Request) -> Response:
        return Response(response=ptr_a if request.path.endswith('/a.bin') else ptr_c)

    def batch_handler(request: Request) -> Response:
        rows = []
        for oid, size in _batch_objects(request):
            name, _ = lookup[oid]
            rows.append(
                {
                    'oid': oid,
                    'size': size,
                    'authenticated': True,
                    'actions': {'download': {'href': threaded_server.url_for(f'/slow/{name}')}},
                }
            )
        return json_response({'objects': rows})

    def entity_handler(request: Request) -> Response:
        name = request.path.rsplit('/', 1)[-1]
        with lock:
            counts[name] += 1
        if name == 'a':
            assert c_started.wait(timeout=2)
            return Response(response=b'boom', status=500)
        c_started.set()
        assert release_c.wait(timeout=5)
        return Response(response=content_c)

    threaded_server.expect_request(RAW_RE).respond_with_handler(raw_handler)
    threaded_server.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    threaded_server.expect_request('/slow/a').respond_with_handler(entity_handler)
    threaded_server.expect_request('/slow/c').respond_with_handler(entity_handler)
    target = tmp_path / 'target'
    target.mkdir()
    requests = [
        FetchRequest(entry('a.bin', len(ptr_a)), target / 'a.bin'),
        FetchRequest(entry('c.bin', len(ptr_c)), target / 'c.bin'),
    ]
    handle = TransferHandle()
    try:
        async with make_downloader(
            threaded_server,
            target,
            max_workers=2,
            lfs_download_batch_size=50,
            max_retries=1,
            backoff_base=0.01,
            backoff_cap=0.01,
            progress=handle,
        ) as downloader:
            with pytest.raises(InmindHubRetryExhausted) as info:
                await downloader.fetch(requests)
    finally:
        release_c.set()

    assert info.value.path == 'a.bin'
    assert counts == {'a': 2, 'c': 1}
    assert (target / 'c.bin').read_bytes() == ptr_c
    assert handle.snapshot().files == ()


@pytest.mark.parametrize('workers', [1, 4], ids=['serial', 'concurrent'])
async def test_object_error_fails_whole_batch_fast_without_starting_entities(httpserver, tmp_path, workers):
    content_a, content_b = b'A' * 20, b'B' * 21
    ptr_a, ptr_b = pointer_bytes(content_a), pointer_bytes(content_b)
    batch_calls = 0
    entity_calls: list[str] = []

    def raw_handler(request: Request) -> Response:
        return Response(response=ptr_a if request.path.endswith('/a.bin') else ptr_b)

    def batch_handler(request: Request) -> Response:
        nonlocal batch_calls
        batch_calls += 1
        objects = _batch_objects(request)
        rows = []
        for oid, size in reversed(objects):
            if oid == _oid(content_b):
                rows.append({'oid': oid, 'size': size, 'error': {'code': 404, 'message': 'missing'}})
            else:
                rows.append(
                    {
                        'oid': oid,
                        'size': size,
                        'authenticated': True,
                        'actions': {'download': {'href': httpserver.url_for('/never/a')}},
                    }
                )
        return json_response({'objects': rows})

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    httpserver.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    httpserver.expect_request('/never/a').respond_with_handler(
        lambda request: entity_calls.append('a') or Response(content_a)
    )
    handle = TransferHandle()
    async with make_downloader(
        httpserver,
        tmp_path,
        max_workers=workers,
        lfs_download_batch_size=50,
        max_retries=3,
        backoff_base=0.001,
        backoff_cap=0.001,
        progress=handle,
    ) as downloader:
        with pytest.raises(GiteaLfsObjectError) as info:
            await downloader.download([entry('a.bin', len(ptr_a)), entry('b.bin', len(ptr_b))])

    assert info.value.path == 'b.bin'
    assert batch_calls == 1
    assert entity_calls == []
    assert handle.snapshot().files == ()


async def test_cancelling_fetch_during_entity_stage_finishes_workers(threaded_server, tmp_path):
    content = b'L' * 45
    pointer = pointer_bytes(content)
    entered = threading.Event()
    release = threading.Event()

    def raw_handler(request: Request) -> Response:
        return Response(response=pointer)

    def batch_handler(request: Request) -> Response:
        oid, size = _batch_objects(request)[0]
        return json_response(
            {
                'objects': [
                    {
                        'oid': oid,
                        'size': size,
                        'authenticated': True,
                        'actions': {'download': {'href': threaded_server.url_for('/cancel/entity')}},
                    }
                ]
            }
        )

    def entity_handler(request: Request) -> Response:
        entered.set()
        assert release.wait(timeout=5)
        return Response(response=content)

    threaded_server.expect_request(RAW_RE).respond_with_handler(raw_handler)
    threaded_server.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    threaded_server.expect_request('/cancel/entity').respond_with_handler(entity_handler)
    target = tmp_path / 'target'
    target.mkdir()
    request = FetchRequest(entry('a.bin', len(pointer)), target / 'a.bin')
    try:
        async with make_downloader(
            threaded_server,
            target,
            max_workers=2,
            max_retries=0,
        ) as downloader:
            task = asyncio.create_task(downloader.fetch([request]))
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        release.set()

    assert (target / 'a.bin').read_bytes() == pointer


def _pointers() -> tuple[dict, dict]:
    content_a, content_b = DATA, DATA + b'x'
    pointers = [
        {'oid': _oid(content_a), 'size': len(content_a)},
        {'oid': _oid(content_b), 'size': len(content_b)},
    ]
    paths = {_oid(content_a): 'a.bin', _oid(content_b): 'b.bin'}
    return {'pointers': pointers, 'paths': paths, 'content': (content_a, content_b)}


async def test_multi_object_protocol_accepts_reordered_response_and_applies_auth_rules():
    case = _pointers()
    p_a, p_b = case['pointers']
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen['body'] = json.loads(request.content)
        seen['auth'] = request.headers.get('Authorization')
        payload = {
            'objects': [
                {
                    'oid': p_b['oid'],
                    'size': p_b['size'],
                    'authenticated': True,
                    'actions': {'download': {'href': f'https://objects.example/{p_b["oid"]}'}},
                },
                {
                    'oid': p_a['oid'],
                    'size': p_a['size'],
                    'actions': {'download': {'href': 'https://gitea.example/objects/a'}},
                },
            ]
        }
        return httpx.Response(200, json=payload, headers={'Set-Cookie': 'session=secret'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        requester = LfsBatchRequester(
            client,
            base='https://gitea.example',
            repo_quoted='owner/repo',
            token='batch-token',
            lfs_user_agent='git-lfs/test',
            retry=RetryPolicy(max_retries=0),
        )
        actions = await requester.request_download_actions(case['pointers'], paths=case['paths'])
        assert len(client.cookies) == 0

    assert seen['auth'] == 'token batch-token'
    assert seen['body']['objects'] == [p_a, p_b]
    assert set(actions) == {p_a['oid'], p_b['oid']}
    same_href, same_headers = actions[p_a['oid']]
    cross_href, cross_headers = actions[p_b['oid']]
    assert same_href == 'https://gitea.example/objects/a'
    assert same_headers['authorization'] == 'token batch-token'
    assert same_headers['user-agent'] == 'git-lfs/test'
    assert same_headers['accept-encoding'] == 'identity'
    assert cross_href == f'https://objects.example/{p_b["oid"]}'
    assert 'authorization' not in cross_headers
    assert cross_headers['user-agent'] == 'git-lfs/test'


@pytest.mark.parametrize(
    'case',
    ['missing', 'duplicate', 'unknown', 'wrong_size', 'missing_action', 'bad_header', 'not_object'],
)
async def test_multi_object_protocol_rejects_untrusted_batch(case):
    pointers = _pointers()['pointers']
    p_a, p_b = pointers
    row_a = {
        'oid': p_a['oid'],
        'size': p_a['size'],
        'actions': {'download': {'href': 'https://gitea.example/a'}},
    }
    row_b = {
        'oid': p_b['oid'],
        'size': p_b['size'],
        'actions': {'download': {'href': 'https://gitea.example/b'}},
    }
    if case == 'missing':
        rows = [row_a]
    elif case == 'duplicate':
        rows = [row_b, row_b]
    elif case == 'unknown':
        rows = [row_b, {**row_a, 'oid': 'c' * 64}]
    elif case == 'wrong_size':
        rows = [row_a, {**row_b, 'size': p_b['size'] + 1}]
    elif case == 'missing_action':
        rows = [row_a, {'oid': p_b['oid'], 'size': p_b['size']}]
    elif case == 'not_object':
        rows = [row_a, 'not-an-object']
    else:
        rows = [
            row_a,
            {**row_b, 'actions': {'download': {'href': 'https://gitea.example/b', 'header': {'Host': 'evil'}}}},
        ]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={'objects': rows})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        requester = LfsBatchRequester(
            client,
            base='https://gitea.example',
            repo_quoted='owner/repo',
            token='batch-token',
            lfs_user_agent='git-lfs/test',
            retry=RetryPolicy(max_retries=0),
        )
        with pytest.raises(GiteaLfsInvalidResponse):
            await requester.request_download_actions(pointers, paths=_pointers()['paths'])


async def test_multi_object_protocol_object_error_uses_earliest_input_path():
    case = _pointers()
    p_a, p_b = case['pointers']

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                'objects': [
                    {'oid': p_b['oid'], 'size': p_b['size'], 'error': {'code': 404, 'message': TOKEN}},
                    {'oid': p_a['oid'], 'size': p_a['size'], 'error': {'code': 404, 'message': TOKEN}},
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        requester = LfsBatchRequester(
            client,
            base='https://gitea.example',
            repo_quoted='owner/repo',
            token='batch-token',
            lfs_user_agent='git-lfs/test',
            retry=RetryPolicy(max_retries=0),
        )
        with pytest.raises(GiteaLfsObjectError) as info:
            await requester.request_download_actions(case['pointers'], paths=case['paths'])
    assert info.value.path == 'a.bin'
    assert TOKEN not in str(info.value)
