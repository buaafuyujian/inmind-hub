"""目录上传辅助函数测试。"""

from pathlib import Path

import pytest

from inmind_hub.directory import collect_directory_files


def test_collect_directory_files_uses_relative_posix_paths(tmp_path: Path):
    (tmp_path / 'nested').mkdir()
    (tmp_path / 'a.txt').write_text('a')
    (tmp_path / 'nested/b.txt').write_text('b')

    files = collect_directory_files(tmp_path)

    assert files == {'a.txt': tmp_path / 'a.txt', 'nested/b.txt': tmp_path / 'nested/b.txt'}


def test_collect_directory_files_rejects_missing_and_empty_directories(tmp_path: Path):
    with pytest.raises(ValueError, match='不存在'):
        collect_directory_files(tmp_path / 'missing')
    with pytest.raises(ValueError, match='没有文件'):
        collect_directory_files(tmp_path)
