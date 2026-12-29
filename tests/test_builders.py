"""DownloadBuilder / UploadBuilder 与 Client 请求对象形态测试。"""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

import inmind_hub
from inmind_hub import aio, api
from inmind_hub.providers import HubBackend, RepoBackend

AUTHOR = ('Alice', 'alice@example.com')


def config(url: str = 'https://gitea.example.com') -> inmind_hub.HubConfig:
    return inmind_hub.HubConfig(base_url=url, token='token')


def test_download_builder_builds_complete_request(tmp_path: Path):
    cfg = config()
    progress = inmind_hub.TransferHandle()
    provider = cast(RepoBackend, object())

    builder = inmind_hub.DownloadBuilder()
    result = (
        builder.config(cfg)
        .repo('owner/dataset')
        .branch('main')
        .directory(tmp_path)
        .paths(['README.md'])
        .progress(progress)
        .provider(provider)
    )
    assert result is builder

    request = result.build()

    assert isinstance(request, inmind_hub.DownloadRequest)
    assert request.config is cfg
    assert request.repo == 'owner/dataset'
    assert request.branch == 'main'
    assert request.directory == tmp_path
    assert request.paths == ['README.md']
    assert request.progress is progress
    assert request.provider is provider


def test_download_builder_requires_fields(tmp_path: Path):
    with pytest.raises(TypeError, match='config'):
        inmind_hub.DownloadBuilder().repo('owner/dataset').branch('main').directory(tmp_path).build()
    with pytest.raises(TypeError, match='repo'):
        inmind_hub.DownloadBuilder(config()).branch('main').directory(tmp_path).build()
    default_request = inmind_hub.DownloadBuilder(config()).repo('owner/dataset').directory(tmp_path).build()
    assert default_request.branch is None and default_request.commit is None
    with pytest.raises(TypeError, match='directory'):
        inmind_hub.DownloadBuilder(config()).repo('owner/dataset').branch('main').build()


def test_download_builder_commit_alternative_and_exclusivity(tmp_path: Path):
    sha = 'A' * 40
    request = inmind_hub.DownloadBuilder(config()).repo('owner/dataset').commit(sha).directory(tmp_path).build()
    assert request.branch is None and request.commit == sha
    assert request.directory == tmp_path
    with pytest.raises(ValueError, match='只能指定一个'):
        (
            inmind_hub.DownloadBuilder(config())
            .repo('owner/dataset')
            .branch('main')
            .commit(sha)
            .directory(tmp_path)
            .build()
        )


def test_upload_builder_builds_files_request(tmp_path: Path):
    cfg = config()
    local = tmp_path / 'note.txt'
    files = {'note.txt': local}
    progress = inmind_hub.TransferHandle()
    committer = cast(inmind_hub.committer.Committer, object())
    backend = cast(HubBackend, object())

    request = (
        inmind_hub.UploadBuilder(cfg)
        .repo('owner/dataset')
        .branch('out')
        .files(files)
        .message('publish')
        .author(*AUTHOR)
        .mode(inmind_hub.UploadMode.REPLACE)
        .policy(inmind_hub.GitattributesPolicy.CUSTOM)
        .gitattributes_content(b'*.bin filter=lfs diff=lfs merge=lfs -text\n')
        .committer(committer)
        .progress(progress)
        .backend(backend)
        .build()
    )

    assert isinstance(request, inmind_hub.UploadRequest)
    assert request.config is cfg
    assert request.files is files
    assert request.message == 'publish'
    assert request.author_name == AUTHOR[0]
    assert request.author_email == AUTHOR[1]
    assert request.mode is inmind_hub.UploadMode.REPLACE
    assert request.policy is inmind_hub.GitattributesPolicy.CUSTOM
    assert request.gitattributes_content == b'*.bin filter=lfs diff=lfs merge=lfs -text\n'
    assert request.committer is committer
    assert request.progress is progress
    assert request.backend is backend


def test_upload_builder_builds_directory_request_with_default_mode(tmp_path: Path):
    root = tmp_path / 'input'
    (root / 'nested').mkdir(parents=True)
    (root / 'a.txt').write_text('a')
    (root / 'nested/b.txt').write_text('b')

    request = (
        inmind_hub.UploadBuilder(config())
        .repo('owner/dataset')
        .branch('out')
        .directory(root)
        .message('publish')
        .author(*AUTHOR)
        .build()
    )

    assert request.files == {
        '.gitignore': root / '.gitignore',
        'a.txt': root / 'a.txt',
        'nested/b.txt': root / 'nested/b.txt',
    }
    assert request.mode is inmind_hub.UploadMode.REPLACE
    assert request.policy is inmind_hub.GitattributesPolicy.AUTO


def test_upload_builder_rejects_conflicting_or_missing_source(tmp_path: Path):
    base = inmind_hub.UploadBuilder(config()).repo('owner/dataset').branch('out').message('publish').author(*AUTHOR)
    with pytest.raises(TypeError, match='files'):
        base.build()

    local = tmp_path / 'note.txt'
    local.write_text('note')
    with pytest.raises(ValueError, match='不能同时设置'):
        base.files({'note.txt': local}).directory(tmp_path).build()


def test_upload_builder_validates_mode_at_build(tmp_path: Path):
    request = (
        inmind_hub.UploadBuilder(config())
        .repo('owner/dataset')
        .branch('out')
        .files({'note.txt': tmp_path / 'note.txt'})
        .message('publish')
        .author(*AUTHOR)
        .mode('invalid-mode')
    )
    with pytest.raises(ValueError, match='不支持的上传模式'):
        request.build()


def test_client_download_request_uses_request_config(monkeypatch, tmp_path: Path):
    default_config = config('https://default.example.com')
    request_config = config('https://request.example.com')
    request = (
        inmind_hub.DownloadBuilder(request_config).repo('owner/dataset').branch('main').directory(tmp_path).build()
    )
    captured = {}

    def fake_download(config, *args, **kwargs):
        captured['config'] = config
        return []

    monkeypatch.setattr(api, 'download', fake_download)

    assert inmind_hub.Client(default_config).download(request) == []
    assert captured['config'] is request
    assert captured['config'].config is request_config


async def test_client_upload_request_uses_request_config(monkeypatch, tmp_path: Path):
    default_config = config('https://default.example.com')
    request_config = config('https://request.example.com')
    request = (
        inmind_hub.UploadBuilder(request_config)
        .repo('owner/dataset')
        .branch('out')
        .files({'note.txt': tmp_path / 'note.txt'})
        .message('publish')
        .author(*AUTHOR)
        .build()
    )
    captured = {}

    async def fake_upload(config, *args, **kwargs):
        captured['config'] = config
        return 'outcome'

    monkeypatch.setattr(aio, 'upload_async', fake_upload)

    assert await inmind_hub.Client(default_config).upload_async(request) == 'outcome'
    assert captured['config'] is request
    assert captured['config'].config is request_config


def test_client_request_rejects_additional_parameters(tmp_path: Path):
    request = inmind_hub.DownloadBuilder(config()).repo('owner/dataset').branch('main').directory(tmp_path).build()
    with pytest.raises(TypeError, match='不得再传其他参数'):
        inmind_hub.Client(config()).download(request, 'main')
