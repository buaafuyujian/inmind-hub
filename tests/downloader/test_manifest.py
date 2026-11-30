"""已完成文件的 manifest 命中、校验与安全回退测试。"""

from __future__ import annotations

import hashlib
import json

from werkzeug import Response

from inmind_hub.downloader.manifest import manifest_path
from tests.downloader.support import COMMIT, DATA, RAW_RE, entry, git_blob_sha, make_downloader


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
    assert payload['version'] == 2
    assert payload['commit'] == COMMIT
    assert payload['files']['a.json']['size'] == len(DATA)
    assert len(payload['files']['a.json']['sha256']) == 64


async def test_legacy_manifest_is_not_reused(httpserver, tmp_path):
    destination = tmp_path / 'a.json'
    destination.write_bytes(DATA)
    path = manifest_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                'version': 1,
                'commit': COMMIT,
                'files': {'a.json': {'size': len(DATA), 'sha256': hashlib.sha256(DATA).hexdigest()}},
            }
        ),
        encoding='utf-8',
    )
    httpserver.expect_oneshot_request(RAW_RE).respond_with_data(DATA)
    async with make_downloader(httpserver, tmp_path) as downloader:
        result = await downloader.download([entry('a.json', len(DATA), git_sha=git_blob_sha(DATA))])
    assert result[0].local.read_bytes() == DATA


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
