"""目录上传辅助函数测试。"""

from pathlib import Path

import pytest

from inmind_hub.directory import collect_directory_files


def test_collect_directory_files_uses_relative_posix_paths(tmp_path: Path):
    (tmp_path / 'nested').mkdir()
    (tmp_path / 'a.txt').write_text('a')
    (tmp_path / 'nested/b.txt').write_text('b')

    files = collect_directory_files(tmp_path)

    assert files == {
        '.gitignore': tmp_path / '.gitignore',
        'a.txt': tmp_path / 'a.txt',
        'nested/b.txt': tmp_path / 'nested/b.txt',
    }


def test_collect_directory_files_generates_default_gitignore(tmp_path: Path):
    for name in ('a.txt', '.env', '.env.local', '.env.example', '.DS_Store', 'data.part', 'data.lfs.part'):
        (tmp_path / name).write_text('content')
    (tmp_path / '.git').mkdir()
    (tmp_path / '.git/config').write_text('credential=secret')
    (tmp_path / '__pycache__').mkdir()
    (tmp_path / '__pycache__/module.pyc').write_bytes(b'bytecode')

    files = collect_directory_files(tmp_path)

    assert set(files) == {'.gitignore', '.env.example', 'a.txt'}
    assert '.git/' in (tmp_path / '.gitignore').read_text(encoding='utf-8')


def test_collect_directory_files_uses_existing_gitignore_over_parameter(tmp_path: Path):
    (tmp_path / '.gitignore').write_text('*.tmp\n', encoding='utf-8')
    (tmp_path / 'a.txt').write_text('a')
    (tmp_path / 'b.tmp').write_text('b')

    files = collect_directory_files(tmp_path, gitignore_content='*.txt\n')

    assert set(files) == {'.gitignore', 'a.txt'}
    assert (tmp_path / '.gitignore').read_text(encoding='utf-8') == '*.tmp\n'


def test_collect_directory_files_generates_custom_gitignore(tmp_path: Path):
    (tmp_path / 'a.txt').write_text('a')
    (tmp_path / 'b.tmp').write_text('b')

    files = collect_directory_files(tmp_path, gitignore_content=b'*.tmp\n')

    assert set(files) == {'.gitignore', 'a.txt'}
    assert (tmp_path / '.gitignore').read_bytes() == b'*.tmp\n'


def test_collect_directory_files_supports_gitignore_negation(tmp_path: Path):
    (tmp_path / '.gitignore').write_text('*.json\n!important.json\n', encoding='utf-8')
    (tmp_path / 'normal.json').write_text('{}')
    (tmp_path / 'important.json').write_text('{}')

    assert set(collect_directory_files(tmp_path)) == {'.gitignore', 'important.json'}


def test_collect_directory_files_rejects_missing_directory_and_invalid_ignore(tmp_path: Path):
    with pytest.raises(ValueError, match='不存在'):
        collect_directory_files(tmp_path / 'missing')
    (tmp_path / '.gitignore').write_bytes(b'\xff')
    with pytest.raises(ValueError, match='UTF-8'):
        collect_directory_files(tmp_path)


def test_collect_directory_files_include_exclude_and_read_only_plan(tmp_path: Path):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data/a.json').write_text('{}')
    (tmp_path / 'data/b.json').write_text('{}')
    (tmp_path / 'data/c.txt').write_text('c')

    files = collect_directory_files(
        tmp_path,
        include=['data/*.json'],
        exclude=['**/b.json'],
        write_gitignore=False,
    )

    assert set(files) == {'data/a.json'}
    assert not (tmp_path / '.gitignore').exists()
