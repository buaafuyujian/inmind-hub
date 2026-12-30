"""CLI 参数、安全确认、JSON 与退出码测试。"""

from __future__ import annotations

import json
from pathlib import Path

import inmind_hub.cli as cli
from inmind_hub.downloader import DownloadedFile
from inmind_hub.errors import RepositoryAuthenticationError
from inmind_hub.uploader import UploadOutcome


def upload_args(root: Path, *extra: str) -> list[str]:
    return [
        'upload',
        'owner/repo',
        str(root),
        '--revision',
        'main',
        '--message',
        'publish',
        *extra,
    ]


def test_upload_dry_run_filters_without_side_effects(tmp_path: Path, capsys):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data/a.json').write_text('{}')
    (tmp_path / 'data/b.json').write_text('{}')
    (tmp_path / 'data/c.txt').write_text('c')

    code = cli.main(
        upload_args(
            tmp_path,
            '--include',
            'data/*.json',
            '--exclude',
            '**/b.json',
            '--dry-run',
            '--json',
        )
    )

    assert code == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload['files'] == ['data/a.json']
    assert payload['generates_gitignore'] is True
    assert not (tmp_path / '.gitignore').exists()


def test_upload_requires_yes_outside_interactive_terminal(tmp_path: Path, monkeypatch, capsys):
    (tmp_path / 'a.txt').write_text('a')
    monkeypatch.setattr(cli, 'upload', lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('network called')))

    code = cli.main(upload_args(tmp_path, '--author-name', 'Alice', '--author-email', 'alice@example.com', '--json'))

    assert code == cli.EXIT_USAGE
    assert '--yes' in capsys.readouterr().err


def test_download_uses_environment_and_emits_json(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv('INMIND_HUB_BASE_URL', 'https://gitea.example')
    seen = {}

    def fake_download(config, repo, branch, directory, paths):
        seen.update(config=config, repo=repo, branch=branch, directory=directory, paths=paths)
        return [DownloadedFile(path='a.txt', local=directory / 'a.txt', size=1)]

    monkeypatch.setattr(cli, 'download', fake_download)
    code = cli.main(
        ['download', 'owner/repo', '--revision', 'dev', '--local-dir', str(tmp_path), '--paths', 'a.txt', '--json']
    )

    assert code == cli.EXIT_OK
    assert seen['config'].base_url == 'https://gitea.example'
    assert seen['paths'] == ['a.txt']
    assert json.loads(capsys.readouterr().out)['files_total'] == 1


def test_upload_yes_calls_sdk_with_selected_files(tmp_path: Path, monkeypatch, capsys):
    (tmp_path / 'a.txt').write_text('a')
    (tmp_path / 'ignored.tmp').write_text('b')
    seen = {}

    def fake_upload(config, repo, branch, files, **kwargs):
        seen.update(repo=repo, branch=branch, files=files, kwargs=kwargs)
        return UploadOutcome(
            commit_sha='a' * 40,
            base_commit=None,
            branch_created=True,
            uploaded=0,
            skipped=0,
            bytes_sent=0,
        )

    monkeypatch.setattr(cli, 'upload', fake_upload)
    monkeypatch.setenv('INMIND_HUB_BASE_URL', 'https://gitea.example')
    code = cli.main(
        upload_args(
            tmp_path,
            '--exclude',
            '*.tmp',
            '--author-name',
            'Alice',
            '--author-email',
            'alice@example.com',
            '--yes',
            '--json',
        )
    )

    assert code == cli.EXIT_OK
    assert set(seen['files']) == {'.gitignore', 'a.txt'}
    assert seen['kwargs']['author_name'] == 'Alice'
    assert seen['kwargs']['mode'] == 'commit'
    assert json.loads(capsys.readouterr().out)['commit_sha'] == 'a' * 40


def test_upload_overlay_mode_reaches_sdk(tmp_path: Path, monkeypatch):
    (tmp_path / 'a.txt').write_text('a')
    seen = {}

    def fake_upload(config, repo, branch, files, **kwargs):
        seen.update(kwargs)
        return UploadOutcome('a' * 40, 'b' * 40, False, 0, 0, 0)

    monkeypatch.setattr(cli, 'upload', fake_upload)
    monkeypatch.setenv('INMIND_HUB_BASE_URL', 'https://gitea.example')
    code = cli.main(
        upload_args(
            tmp_path,
            '--mode',
            'overlay',
            '--author-name',
            'Alice',
            '--author-email',
            'alice@example.com',
            '--yes',
        )
    )

    assert code == cli.EXIT_OK
    assert seen['mode'] == 'overlay'


def test_upload_orphan_mode_reaches_sdk(tmp_path: Path, monkeypatch):
    (tmp_path / 'a.txt').write_text('a')
    seen = {}

    def fake_upload(config, repo, branch, files, **kwargs):
        seen.update(kwargs)
        return UploadOutcome('a' * 40, None, False, 0, 0, 0)

    monkeypatch.setattr(cli, 'upload', fake_upload)
    monkeypatch.setenv('INMIND_HUB_BASE_URL', 'https://gitea.example')
    code = cli.main(
        upload_args(
            tmp_path,
            '--mode',
            'orphan',
            '--author-name',
            'Alice',
            '--author-email',
            'alice@example.com',
            '--yes',
        )
    )

    assert code == cli.EXIT_OK
    assert seen['mode'] == 'orphan'


def test_sdk_errors_have_stable_exit_code_and_json(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv('INMIND_HUB_BASE_URL', 'https://gitea.example')
    monkeypatch.setattr(cli, 'download', lambda *args, **kwargs: (_ for _ in ()).throw(RepositoryAuthenticationError()))

    code = cli.main(['download', 'owner/repo', '--local-dir', str(tmp_path), '--json'])

    assert code == cli.EXIT_AUTH
    assert json.loads(capsys.readouterr().err)['error']['code'] == 'GITEA_AUTHENTICATION_ERROR'
