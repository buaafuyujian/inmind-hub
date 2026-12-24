"""已完成文件的 manifest 命中、校验与安全回退测试。"""

from __future__ import annotations

import hashlib
import json

import pytest
from werkzeug import Response

from inmind_hub.downloader.manifest import manifest_path
from tests.downloader.support import (
    BATCH_URI,
    COMMIT,
    DATA,
    PAYLOAD,
    RAW_RE,
    batch_dict,
    entry,
    git_blob_sha,
    json_response,
    make_downloader,
    pointer_bytes,
)

OID = hashlib.sha256(PAYLOAD).hexdigest()
PTR = pointer_bytes(PAYLOAD)


def register_lfs(httpserver, pointer=PTR):
    counts = {'raw': 0, 'batch': 0, 'object': 0}

    def raw_handler(request):
        counts['raw'] += 1
        return Response(response=pointer, content_type='application/octet-stream')

    def batch_handler(request):
        counts['batch'] += 1
        return json_response(batch_dict(PAYLOAD, href=httpserver.url_for('/objects/data')))

    def object_handler(request):
        counts['object'] += 1
        return Response(response=PAYLOAD, content_type='application/octet-stream')

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    httpserver.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    httpserver.expect_request('/objects/data').respond_with_handler(object_handler)
    return counts


def register_mixed_files(httpserver, ordinary_path):
    lfs_path = 'weights/model.bin'
    counts = {'raw_ordinary': 0, 'raw_pointer': 0, 'batch': 0, 'object': 0}

    def raw_handler(request):
        if request.path.endswith('/' + ordinary_path):
            counts['raw_ordinary'] += 1
            return Response(response=DATA, content_type='application/octet-stream')
        if request.path.endswith('/' + lfs_path):
            counts['raw_pointer'] += 1
            return Response(response=PTR, content_type='application/octet-stream')
        return Response(status=404)

    def batch_handler(request):
        counts['batch'] += 1
        return json_response(batch_dict(PAYLOAD, href=httpserver.url_for('/objects/data')))

    def object_handler(request):
        counts['object'] += 1
        return Response(response=PAYLOAD, content_type='application/octet-stream')

    httpserver.expect_request(RAW_RE).respond_with_handler(raw_handler)
    httpserver.expect_request(BATCH_URI, method='POST').respond_with_handler(batch_handler)
    httpserver.expect_request('/objects/data').respond_with_handler(object_handler)
    return counts


async def test_completed_file_is_skipped_after_hash_verification(httpserver, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return Response(response=DATA)

    httpserver.expect_request(RAW_RE).respond_with_handler(handler)
    async with make_downloader(httpserver, tmp_path) as downloader:
        first = await downloader.download([entry('a.json', len(DATA))])
    async with make_downloader(httpserver, tmp_path) as downloader:
        second = await downloader.download([entry('a.json', len(DATA))])

    assert first == second
    assert len(requests) == 1
    payload = json.loads(manifest_path(tmp_path).read_text(encoding='utf-8'))
    assert payload['version'] == 3
    assert payload['commit'] == COMMIT
    assert payload['files']['a.json']['size'] == len(DATA)
    assert len(payload['files']['a.json']['sha256']) == 64
    assert payload['files']['a.json']['lfs'] is False
    assert payload['files']['a.json']['pointer'] is None


@pytest.mark.parametrize('version', [1, 2])
async def test_legacy_manifest_is_not_reused(httpserver, tmp_path, version):
    destination = tmp_path / 'a.json'
    destination.write_bytes(DATA)
    path = manifest_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                'version': version,
                'commit': COMMIT,
                'files': {'a.json': {'size': len(DATA), 'sha256': hashlib.sha256(DATA).hexdigest()}},
            }
        ),
        encoding='utf-8',
    )
    requests = []

    def handler(request):
        requests.append(request)
        return Response(response=DATA)

    httpserver.expect_request(RAW_RE).respond_with_handler(handler)
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = await downloader.download([entry('a.json', len(DATA), git_sha=git_blob_sha(DATA))])
    assert result[0].local.read_bytes() == DATA
    assert len(requests) == 1


@pytest.mark.parametrize(
    'pointer',
    [PTR, PTR.replace(b'\n', b'\r\n'), PTR.rstrip(b'\n')],
    ids=['lf', 'crlf', 'no-final-newline'],
)
async def test_lfs_manifest_hit_uses_pointer_identity_and_skips_all_transport(httpserver, tmp_path, pointer):
    counts = register_lfs(httpserver, pointer)
    pointer_git_sha = git_blob_sha(pointer)

    for _ in range(2):
        async with make_downloader(httpserver, tmp_path) as downloader:
            result = await downloader.download([entry('a.bin', len(pointer), git_sha=pointer_git_sha)])
        assert result[0].size == len(PAYLOAD)
        assert (tmp_path / 'a.bin').read_bytes() == PAYLOAD

    assert counts == {'raw': 1, 'batch': 1, 'object': 1}
    payload = json.loads(manifest_path(tmp_path).read_text(encoding='utf-8'))
    record = payload['files']['a.bin']
    assert payload['version'] == 3
    assert record == {'size': len(PAYLOAD), 'sha256': OID, 'lfs': True, 'pointer': pointer.decode('ascii')}


async def test_tampered_lfs_file_and_manifest_cannot_forge_provider_git_identity(httpserver, tmp_path):
    counts = register_lfs(httpserver)
    pointer_git_sha = git_blob_sha(PTR)
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = await downloader.download([entry('a.bin', len(PTR), git_sha=pointer_git_sha)])

    malicious = b'X' * len(PAYLOAD)
    result[0].local.write_bytes(malicious)
    path = manifest_path(tmp_path)
    payload = json.loads(path.read_text(encoding='utf-8'))
    payload['files']['a.bin'].update(
        {
            'size': len(malicious),
            'sha256': hashlib.sha256(malicious).hexdigest(),
            'pointer': pointer_bytes(malicious).decode('ascii'),
        }
    )
    path.write_text(json.dumps(payload), encoding='utf-8')

    async with make_downloader(httpserver, tmp_path) as downloader:
        restored = await downloader.download([entry('a.bin', len(PTR), git_sha=pointer_git_sha)])

    assert restored[0].local.read_bytes() == PAYLOAD
    assert counts == {'raw': 2, 'batch': 2, 'object': 2}


@pytest.mark.parametrize('selected_path', ['notes/a.json', 'weights/model.bin'])
async def test_partial_download_preserves_other_manifest_records(httpserver, tmp_path, selected_path):
    ordinary_path = 'notes/a.json'
    lfs_path = 'weights/model.bin'
    counts = register_mixed_files(httpserver, ordinary_path)
    entries = [
        entry(ordinary_path, len(DATA), git_sha=git_blob_sha(DATA)),
        entry(lfs_path, len(PTR), git_sha=git_blob_sha(PTR)),
    ]

    async with make_downloader(httpserver, tmp_path) as downloader:
        first = await downloader.download(entries)
    assert [result.path for result in first] == [ordinary_path, lfs_path]
    before = json.loads(manifest_path(tmp_path).read_text(encoding='utf-8'))
    assert set(before['files']) == {ordinary_path, lfs_path}
    assert counts == {'raw_ordinary': 1, 'raw_pointer': 1, 'batch': 1, 'object': 1}

    selected = entries[0] if selected_path == ordinary_path else entries[1]
    async with make_downloader(httpserver, tmp_path) as downloader:
        partial = await downloader.download([selected])
    assert [result.path for result in partial] == [selected_path]
    after_partial = json.loads(manifest_path(tmp_path).read_text(encoding='utf-8'))
    assert after_partial == before
    assert counts == {'raw_ordinary': 1, 'raw_pointer': 1, 'batch': 1, 'object': 1}

    async with make_downloader(httpserver, tmp_path) as downloader:
        reused = await downloader.download(entries)
    assert [result.path for result in reused] == [ordinary_path, lfs_path]
    assert counts == {'raw_ordinary': 1, 'raw_pointer': 1, 'batch': 1, 'object': 1}
    assert json.loads(manifest_path(tmp_path).read_text(encoding='utf-8')) == before
    assert (tmp_path / ordinary_path).read_bytes() == DATA
    assert (tmp_path / lfs_path).read_bytes() == PAYLOAD


async def test_preserved_manifest_record_is_still_revalidated_on_next_use(httpserver, tmp_path):
    ordinary_path = 'notes/a.json'
    lfs_path = 'weights/model.bin'
    counts = register_mixed_files(httpserver, ordinary_path)
    entries = [
        entry(ordinary_path, len(DATA), git_sha=git_blob_sha(DATA)),
        entry(lfs_path, len(PTR), git_sha=git_blob_sha(PTR)),
    ]
    async with make_downloader(httpserver, tmp_path) as downloader:
        await downloader.download(entries)

    tampered = b'Z' * len(DATA)
    (tmp_path / ordinary_path).write_bytes(tampered)
    path = manifest_path(tmp_path)
    payload = json.loads(path.read_text(encoding='utf-8'))
    payload['files'][ordinary_path]['sha256'] = hashlib.sha256(tampered).hexdigest()
    path.write_text(json.dumps(payload), encoding='utf-8')

    async with make_downloader(httpserver, tmp_path) as downloader:
        await downloader.download([entries[1]])
    after_partial = json.loads(path.read_text(encoding='utf-8'))
    assert after_partial['files'][ordinary_path]['sha256'] == hashlib.sha256(tampered).hexdigest()

    async with make_downloader(httpserver, tmp_path) as downloader:
        restored = await downloader.download(entries)
    assert [result.path for result in restored] == [ordinary_path, lfs_path]
    assert (tmp_path / ordinary_path).read_bytes() == DATA
    assert counts == {'raw_ordinary': 2, 'raw_pointer': 1, 'batch': 1, 'object': 1}


async def test_locally_modified_file_is_downloaded_again(httpserver, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return Response(response=DATA)

    httpserver.expect_request(RAW_RE).respond_with_handler(handler)
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = (await downloader.download([entry('a.json', len(DATA))]))[0]
    result.local.write_bytes(b'X' * len(DATA))
    async with make_downloader(httpserver, tmp_path) as downloader:
        restored = (await downloader.download([entry('a.json', len(DATA))]))[0]

    assert restored.local.read_bytes() == DATA
    assert len(requests) == 2


async def test_tampered_file_and_manifest_do_not_skip_download(httpserver, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        return Response(response=DATA)

    httpserver.expect_request(RAW_RE).respond_with_handler(handler)
    expected = git_blob_sha(DATA)
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = (await downloader.download([entry('a.json', len(DATA), git_sha=expected)]))[0]

    # 同时修改文件和 manifest 的 SHA-256；旧校验只看这两者时会错误跳过。
    tampered = b'X' * len(DATA)
    result.local.write_bytes(tampered)
    path = manifest_path(tmp_path)
    payload = json.loads(path.read_text(encoding='utf-8'))
    payload['files']['a.json']['sha256'] = hashlib.sha256(tampered).hexdigest()
    path.write_text(json.dumps(payload), encoding='utf-8')

    async with make_downloader(httpserver, tmp_path) as downloader:
        restored = (await downloader.download([entry('a.json', len(DATA), git_sha=expected)]))[0]

    assert restored.local.read_bytes() == DATA
    assert len(requests) == 2


async def test_corrupt_manifest_falls_back_to_download(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(DATA)
    manifest_path(tmp_path).parent.mkdir(parents=True)
    manifest_path(tmp_path).write_text('{broken', encoding='utf-8')
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = await downloader.download([entry('a.json', len(DATA))])
    assert result[0].local.read_bytes() == DATA


async def test_metadata_directory_is_reserved(httpserver, tmp_path):
    async with make_downloader(httpserver, tmp_path) as downloader:
        try:
            await downloader.download([entry('.inmind_hub/manifest.json', 1)])
        except ValueError as exc:
            assert '保留目录' in str(exc)
        else:
            raise AssertionError('reserved metadata path must be rejected')
