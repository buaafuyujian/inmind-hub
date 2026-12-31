"""包级公开门面、Client 和生命周期测试。"""

from __future__ import annotations

import re

import pytest
from pytest_httpserver import HTTPServer

import inmind_hub
from inmind_hub import aio, api
from inmind_hub.committer.base import CommitOutcome
from inmind_hub.config import HubConfig
from inmind_hub.providers import FileEntry, GiteaProvider

COMMIT = 'a' * 40
TOKEN = 'fake-gitea-secret'
API = '/api/v1/repos/owner/repo'
RAW_RE = re.compile(r'/api/v1/repos/owner/repo/raw/')
PAYLOAD = b'x' * 64
BLOB_SHA = '2036367ceafc6ad317a509db8f6b9c2773f731e0'  # PAYLOAD 对应的 Git blob SHA-1
AUTHOR = ('inmind-hub test', 'test@inmind-hub.local')


def make_config(server: HTTPServer, **kwargs: object) -> HubConfig:
    return HubConfig(base_url=server.url_for('/'), token=TOKEN, **kwargs).resolve(env={})  # type: ignore[arg-type]


def entry(path: str, size: int) -> FileEntry:
    return FileEntry(name=path.rsplit('/', 1)[-1], path=path, is_directory=False, size=size)


def expect_branch(server: HTTPServer) -> None:
    server.expect_request(f'{API}/branches/main').respond_with_json({'name': 'main', 'commit': {'id': COMMIT}})


def expect_tree(server: HTTPServer, files: list[FileEntry]) -> None:
    server.expect_request(f'{API}/git/trees/{COMMIT}', query_string={'recursive': 'true'}).respond_with_json(
        {
            'sha': COMMIT,
            'tree': [
                {'path': item.path, 'type': 'blob', 'mode': '100644', 'size': item.size, 'sha': BLOB_SHA}
                for item in files
            ],
            'truncated': False,
        }
    )


class FakeCommitter:
    def __init__(self) -> None:
        self.requests: list = []

    def commit(self, request):
        self.requests.append(request)
        return CommitOutcome(commit_sha='c' * 40, base_commit='b' * 40, created=True)


def test_public_surface():
    for name in inmind_hub.__all__:
        assert hasattr(inmind_hub, name), f'公开面缺少: {name}'
    assert inmind_hub.upload is api.upload
    assert inmind_hub.download is api.download
    assert inmind_hub.upload_directory is api.upload_directory
    assert inmind_hub.upload_async is aio.upload_async
    assert inmind_hub.download_async is aio.download_async
    assert inmind_hub.upload_directory_async is aio.upload_directory_async


def test_sync_module_shim_keeps_working():
    from inmind_hub import sync

    assert sync.upload is inmind_hub.upload
    assert sync.download is inmind_hub.download
    assert sync.upload_directory is inmind_hub.upload_directory


def test_sync_download_via_package_facade(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(6)]
    expect_branch(httpserver)
    expect_tree(httpserver, files)

    results = inmind_hub.download(make_config(httpserver), 'owner/repo', 'main', tmp_path)

    assert [r.path for r in results] == [f'dir/f{i}.json' for i in range(6)]


async def test_async_download_via_package_facade(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    files = [entry(f'dir/f{i}.json', len(PAYLOAD)) for i in range(6)]
    expect_branch(httpserver)
    expect_tree(httpserver, files)

    results = await inmind_hub.download_async(make_config(httpserver), 'owner/repo', 'main', tmp_path)

    assert [r.path for r in results] == [f'dir/f{i}.json' for i in range(6)]


def test_download_selected_paths(httpserver, tmp_path):
    expect_branch(httpserver)
    (tmp_path / 'keep-user-file.txt').write_bytes(b'keep')
    httpserver.expect_request(f'{API}/contents/dir', query_string={'ref': COMMIT}).respond_with_json(
        [
            {'name': 'a.json', 'path': 'dir/a.json', 'type': 'file', 'size': len(PAYLOAD), 'sha': BLOB_SHA},
            {'name': 'b.json', 'path': 'dir/b.json', 'type': 'file', 'size': len(PAYLOAD), 'sha': BLOB_SHA},
        ]
    )
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)

    results = inmind_hub.download(
        make_config(httpserver), 'owner/repo', 'main', tmp_path, paths=['dir/a.json', 'dir/a.json']
    )

    assert [item.path for item in results] == ['dir/a.json']
    assert not (tmp_path / 'dir/b.json').exists()
    assert (tmp_path / 'keep-user-file.txt').read_bytes() == b'keep'


def test_full_download_is_exact_remote_mirror(httpserver, tmp_path):
    expect_branch(httpserver)
    files = [entry('dir/current.json', len(PAYLOAD))]
    expect_tree(httpserver, files)
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    (tmp_path / 'dir').mkdir()
    (tmp_path / 'dir' / 'old.json').write_bytes(b'stale')
    (tmp_path / 'untracked.txt').write_bytes(b'user file')

    results = inmind_hub.download(make_config(httpserver), 'owner/repo', 'main', tmp_path)

    assert [item.path for item in results] == ['dir/current.json']
    assert (tmp_path / 'dir' / 'current.json').read_bytes() == PAYLOAD
    assert not (tmp_path / 'dir' / 'old.json').exists()
    assert not (tmp_path / 'untracked.txt').exists()
    files = sorted(path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob('*') if path.is_file())
    mirrored_files = [path for path in files if not path.startswith('.inmind_hub/')]
    metadata_files = set(files) - set(mirrored_files)
    assert mirrored_files == ['dir/current.json']
    assert '.inmind_hub/manifest.json' in metadata_files
    # POSIX 锁释放后保留同一 inode 的锁文件；Windows 回收它。两者都只允许已有元数据。
    assert metadata_files <= {'.inmind_hub/manifest.json', '.inmind_hub/download.lock'}


def test_sync_upload_via_package_facade(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    fake = FakeCommitter()

    outcome = inmind_hub.upload(
        make_config(httpserver),
        'owner/repo',
        'out',
        {'note.txt': local},
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode=inmind_hub.UploadMode.COMMIT,
        committer=fake,
    )

    assert outcome.commit_sha == 'c' * 40
    assert outcome.uploaded == 0
    assert len(fake.requests) == 1


async def test_async_upload_via_package_facade(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    fake = FakeCommitter()

    outcome = await inmind_hub.upload_async(
        make_config(httpserver),
        'owner/repo',
        'out',
        {'note.txt': local},
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
        committer=fake,
    )

    assert outcome.commit_sha == 'c' * 40
    assert len(fake.requests) == 1


def test_upload_defaults_to_commit(httpserver, tmp_path):
    local = tmp_path / 'note.txt'
    local.write_bytes(b'hello\n')
    fake = FakeCommitter()

    outcome = inmind_hub.upload(
        make_config(httpserver),
        'owner/repo',
        'out',
        {'note.txt': local},
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        committer=fake,
    )

    assert outcome.commit_sha == 'c' * 40
    assert len(fake.requests) == 1


def test_upload_directory_and_client(httpserver, tmp_path):
    root = tmp_path / 'input'
    (root / 'nested').mkdir(parents=True)
    (root / 'a.txt').write_text('a')
    (root / 'nested/b.txt').write_text('b')
    fake = FakeCommitter()
    client = inmind_hub.Client(make_config(httpserver))

    outcome = client.upload_directory(
        'owner/repo',
        'out',
        root,
        message='publish',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        committer=fake,
    )

    assert outcome.commit_sha == 'c' * 40
    assert {item.path for item in fake.requests[0].files} == {'.gitignore', 'a.txt', 'nested/b.txt'}


async def test_sync_facade_rejects_running_loop(httpserver, tmp_path):
    cfg = make_config(httpserver)
    with pytest.raises(RuntimeError, match='事件循环'):
        inmind_hub.upload(cfg, 'owner/repo', 'out', {}, message='msg')
    with pytest.raises(RuntimeError, match='事件循环'):
        inmind_hub.download(cfg, 'owner/repo', 'main', tmp_path)


class CloseSpyProvider(GiteaProvider):
    def __init__(self, config: HubConfig) -> None:
        super().__init__(config)
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True
        await super().aclose()


async def test_default_provider_created_and_closed(httpserver, tmp_path, monkeypatch):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    expect_branch(httpserver)
    expect_tree(httpserver, [entry('f.json', len(PAYLOAD))])
    created: list[CloseSpyProvider] = []

    def factory(config: HubConfig) -> CloseSpyProvider:
        provider = CloseSpyProvider(config)
        created.append(provider)
        return provider

    monkeypatch.setattr(aio, 'create_backend', factory)
    results = await inmind_hub.download_async(make_config(httpserver), 'owner/repo', 'main', tmp_path)

    assert len(created) == 1
    assert created[0].closed is True
    assert results[0].path == 'f.json'


async def test_injected_provider_used_and_not_closed(httpserver, tmp_path):
    httpserver.expect_request(RAW_RE).respond_with_data(PAYLOAD)
    expect_branch(httpserver)
    expect_tree(httpserver, [entry('f.json', len(PAYLOAD))])
    provider = CloseSpyProvider(make_config(httpserver))

    results = await inmind_hub.download_async(
        make_config(httpserver), 'owner/repo', 'main', tmp_path, provider=provider
    )

    assert results[0].path == 'f.json'
    assert provider.closed is False
    await provider.aclose()
    assert provider.closed is True


async def test_walk_files_handles_deep_trees_without_python_recursion():
    depth = 1050

    class DeepProvider:
        async def list_files(self, repo, ref, path=''):
            current = 0 if not path else len(path.split('/'))
            if current < depth:
                child = f'd{current}'
                child_path = f'{path}/{child}' if path else child
                return [FileEntry(name=child, path=child_path, is_directory=True)]
            return [FileEntry(name='leaf.txt', path=f'{path}/leaf.txt', is_directory=False, size=1)]

    entries = await aio._walk_files(DeepProvider(), 'owner/repo', COMMIT)
    assert len(entries) == 1
    assert entries[0].path.endswith('/leaf.txt')
    assert len(entries[0].path.split('/')) == depth + 1
