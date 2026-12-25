"""AsyncClient 的连接复用与资源所有权测试。"""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from inmind_hub import AsyncClient, DownloadRequest, HubConfig, UploadOutcome
from inmind_hub import async_client as client_module
from inmind_hub.providers import HubBackend


class FakeBackend:
    def __init__(self):
        self.closed = 0

    async def aclose(self):
        self.closed += 1


def backend() -> HubBackend:
    return cast(HubBackend, FakeBackend())


async def test_async_client_reuses_owned_backend_and_closes_it(monkeypatch, tmp_path: Path):
    fake = backend()
    monkeypatch.setattr(client_module, 'create_backend', lambda config: fake)
    providers = []

    async def fake_download(*args, **kwargs):
        providers.append(kwargs['provider'])
        return []

    monkeypatch.setattr(client_module.aio, 'download_async', fake_download)
    async with AsyncClient(HubConfig(base_url='https://gitea.example')) as client:
        await client.download_async('owner/repo', 'main', tmp_path)
        await client.download_async('owner/repo', 'main', tmp_path)

    assert providers == [fake, fake]
    assert cast(FakeBackend, fake).closed == 1
    with pytest.raises(RuntimeError, match='已关闭'):
        await client.download_async('owner/repo', 'main', tmp_path)


async def test_async_client_does_not_close_injected_backend(tmp_path: Path):
    fake = backend()
    client = AsyncClient(HubConfig(base_url='https://gitea.example'), backend=fake)
    await client.aclose()
    await client.aclose()
    assert cast(FakeBackend, fake).closed == 0


async def test_async_client_request_uses_its_own_configuration(monkeypatch, tmp_path: Path):
    created = []
    monkeypatch.setattr(client_module, 'create_backend', lambda config: created.append(config))
    seen = []

    async def fake_download(*args, **kwargs):
        seen.append(kwargs['provider'])
        return []

    monkeypatch.setattr(client_module.aio, 'download_async', fake_download)
    request = DownloadRequest(
        config=HubConfig(base_url='https://other.example'),
        repo='owner/repo',
        branch='main',
        directory=tmp_path,
    )
    async with AsyncClient(HubConfig(base_url='https://gitea.example')) as client:
        await client.download_async(request)

    assert seen == [None]
    assert created == []


async def test_async_client_upload_uses_shared_backend(monkeypatch, tmp_path: Path):
    fake = backend()
    seen = []

    async def fake_upload(*args, **kwargs):
        seen.append(kwargs['backend'])
        return UploadOutcome(
            commit_sha='a' * 40, base_commit=None, branch_created=True, uploaded=0, skipped=0, bytes_sent=0
        )

    monkeypatch.setattr(client_module.aio, 'upload_async', fake_upload)
    local = tmp_path / 'a.txt'
    local.write_text('a')
    async with AsyncClient(HubConfig(base_url='https://gitea.example'), backend=fake) as client:
        await client.upload_async(
            'owner/repo',
            'main',
            {'a.txt': local},
            message='publish',
            author_name='Alice',
            author_email='alice@example.com',
        )
    assert seen == [fake]
