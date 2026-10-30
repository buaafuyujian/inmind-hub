"""Client 外观的参数路由与包级函数签名契约。"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

import inmind_hub.client as client_module
from inmind_hub import AsyncClient, Client, DownloadRequest, HubConfig, UploadRequest, aio, api


def config(host='https://client.example'):
    return HubConfig(base_url=host)


def download_request(tmp_path: Path) -> DownloadRequest:
    return DownloadRequest(
        config=config('https://request.example'), repo='owner/repo', branch='main', directory=tmp_path
    )


def upload_request(tmp_path: Path) -> UploadRequest:
    local = tmp_path / 'a.txt'
    local.write_text('a')
    return UploadRequest(
        config=config('https://request.example'),
        repo='owner/repo',
        branch='main',
        files={'a.txt': local},
        message='publish',
        author_name='Alice',
        author_email='alice@example.com',
    )


@pytest.mark.parametrize(
    'method,function',
    [
        (Client.download, api.download),
        (Client.download_async, aio.download_async),
        (Client.upload, api.upload),
        (Client.upload_async, aio.upload_async),
        (Client.upload_directory, api.upload_directory),
        (Client.upload_directory_async, aio.upload_directory_async),
        (AsyncClient.download_async, aio.download_async),
        (AsyncClient.upload_async, aio.upload_async),
        (AsyncClient.upload_directory_async, aio.upload_directory_async),
    ],
)
def test_client_method_parameter_names_match_package_function(method, function):
    method_names = list(inspect.signature(method).parameters)[1:]  # self
    function_names = list(inspect.signature(function).parameters)[1:]  # config
    assert method_names == function_names


def test_sync_download_request_uses_request_and_passthrough_provider(monkeypatch, tmp_path: Path):
    request = download_request(tmp_path)
    provider = object()
    seen = {}
    monkeypatch.setattr(
        client_module.api, 'download', lambda *args, **kwargs: seen.update(args=args, kwargs=kwargs) or []
    )

    assert Client(config()).download(request, provider=provider) == []
    assert seen['args'] == (request,)
    assert seen['kwargs']['provider'] is provider


async def test_async_download_request_uses_request_and_passthrough_provider(monkeypatch, tmp_path: Path):
    request = download_request(tmp_path)
    provider = object()
    seen = {}

    async def fake(*args, **kwargs):
        seen.update(args=args, kwargs=kwargs)
        return []

    monkeypatch.setattr(client_module.aio, 'download_async', fake)
    assert await Client(config()).download_async(request, provider=provider) == []
    assert seen['args'] == (request,)
    assert seen['kwargs']['provider'] is provider


def test_sync_upload_request_uses_request_and_passthrough_backend(monkeypatch, tmp_path: Path):
    request = upload_request(tmp_path)
    backend = object()
    seen = {}
    monkeypatch.setattr(
        client_module.api, 'upload', lambda *args, **kwargs: seen.update(args=args, kwargs=kwargs) or 'done'
    )

    assert Client(config()).upload(request, backend=backend) == 'done'
    assert seen['args'] == (request,)
    assert seen['kwargs']['backend'] is backend


async def test_async_upload_request_uses_request_and_passthrough_backend(monkeypatch, tmp_path: Path):
    request = upload_request(tmp_path)
    backend = object()
    seen = {}

    async def fake(*args, **kwargs):
        seen.update(args=args, kwargs=kwargs)
        return 'done'

    monkeypatch.setattr(client_module.aio, 'upload_async', fake)
    assert await Client(config()).upload_async(request, backend=backend) == 'done'
    assert seen['args'] == (request,)
    assert seen['kwargs']['backend'] is backend


async def test_client_directory_async_forwards_gitignore_and_backend(monkeypatch, tmp_path: Path):
    backend = object()
    seen = {}

    async def fake(*args, **kwargs):
        seen.update(args=args, kwargs=kwargs)
        return 'done'

    monkeypatch.setattr(client_module.aio, 'upload_directory_async', fake)
    result = await Client(config()).upload_directory_async(
        'owner/repo',
        'main',
        tmp_path,
        message='publish',
        author_name='Alice',
        author_email='alice@example.com',
        gitignore_content='*.tmp',
        backend=backend,
    )
    assert result == 'done'
    assert seen['args'][:4] == (Client(config()).config, 'owner/repo', 'main', tmp_path)
    assert seen['kwargs']['gitignore_content'] == '*.tmp'
    assert seen['kwargs']['backend'] is backend


def test_client_ordinary_sync_methods_use_client_config(monkeypatch, tmp_path: Path):
    cfg = config()
    client = Client(cfg)
    local = tmp_path / 'a.txt'
    local.write_text('a')
    calls = []
    monkeypatch.setattr(client_module.api, 'download', lambda *args, **kwargs: calls.append(('download', args)) or [])
    monkeypatch.setattr(
        client_module.api, 'upload', lambda *args, **kwargs: calls.append(('upload', args)) or 'uploaded'
    )
    monkeypatch.setattr(
        client_module.api,
        'upload_directory',
        lambda *args, **kwargs: calls.append(('directory', args)) or 'directory-done',
    )

    assert client.download('owner/repo', 'main', tmp_path) == []
    assert (
        client.upload(
            'owner/repo',
            'main',
            {'a.txt': local},
            message='publish',
            author_name='Alice',
            author_email='alice@example.com',
        )
        == 'uploaded'
    )
    assert (
        client.upload_directory(
            'owner/repo',
            'main',
            tmp_path,
            message='publish',
            author_name='Alice',
            author_email='alice@example.com',
        )
        == 'directory-done'
    )
    assert [call[0] for call in calls] == ['download', 'upload', 'directory']
    assert all(call[1][0] is cfg for call in calls)


async def test_client_ordinary_async_methods_use_client_config(monkeypatch, tmp_path: Path):
    cfg = config()
    client = Client(cfg)
    local = tmp_path / 'a.txt'
    local.write_text('a')
    calls = []

    async def fake_download(*args, **kwargs):
        calls.append(('download', args))
        return []

    async def fake_upload(*args, **kwargs):
        calls.append(('upload', args))
        return 'done'

    monkeypatch.setattr(client_module.aio, 'download_async', fake_download)
    monkeypatch.setattr(client_module.aio, 'upload_async', fake_upload)
    assert await client.download_async('owner/repo', 'main', tmp_path) == []
    assert (
        await client.upload_async(
            'owner/repo',
            'main',
            {'a.txt': local},
            message='publish',
            author_name='Alice',
            author_email='alice@example.com',
        )
        == 'done'
    )
    assert [call[0] for call in calls] == ['download', 'upload']
    assert all(call[1][0] is cfg for call in calls)


async def test_async_client_upload_request_keeps_request_backend(monkeypatch, tmp_path: Path):
    request = upload_request(tmp_path)
    seen = {}

    async def fake(*args, **kwargs):
        seen.update(args=args, kwargs=kwargs)
        return 'done'

    monkeypatch.setattr(client_module.aio, 'upload_async', fake)
    async with AsyncClient(config(), backend=object()) as client:
        assert await client.upload_async(request) == 'done'
    assert seen['args'] == (request,)
    assert seen['kwargs']['backend'] is None


async def test_async_client_directory_uses_shared_backend(monkeypatch, tmp_path: Path):
    backend = object()
    seen = {}

    async def fake(*args, **kwargs):
        seen.update(args=args, kwargs=kwargs)
        return 'done'

    monkeypatch.setattr(client_module.aio, 'upload_directory_async', fake)
    async with AsyncClient(config(), backend=backend) as client:
        assert (
            await client.upload_directory_async(
                'owner/repo',
                'main',
                tmp_path,
                message='publish',
                author_name='Alice',
                author_email='alice@example.com',
                gitignore_content='*.tmp',
            )
            == 'done'
        )
    assert seen['kwargs']['backend'] is backend
    assert seen['kwargs']['gitignore_content'] == '*.tmp'
