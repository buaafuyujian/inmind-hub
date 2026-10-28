"""仓库目录树落盘的本地路径安全与冲突契约。"""

from __future__ import annotations

import os

import pytest

from inmind_hub.downloader.local_paths import destination_for, plan_destinations


def test_destination_preserves_repository_tree(tmp_path):
    assert destination_for(tmp_path, 'images/train/a.json') == tmp_path / 'images' / 'train' / 'a.json'


@pytest.mark.parametrize('path', ['../escape', '/absolute', 'a//b', 'a/./b', 'a/../b'])
def test_destination_rejects_unsafe_paths(tmp_path, path):
    with pytest.raises(ValueError):
        destination_for(tmp_path, path)


@pytest.mark.parametrize('paths', [('a', 'a/b'), ('a/b', 'a'), ('same', 'same')])
def test_plan_rejects_path_conflicts_before_download(tmp_path, paths):
    with pytest.raises(ValueError):
        plan_destinations(tmp_path, paths)


@pytest.mark.skipif(os.name != 'nt', reason='Windows 文件名规则')
@pytest.mark.parametrize('path', ['CON', 'dir/aux.txt', 'dir/a:b', 'dir/name.'])
def test_plan_rejects_windows_incompatible_names(tmp_path, path):
    with pytest.raises(ValueError):
        plan_destinations(tmp_path, [path])


@pytest.mark.skipif(os.name != 'nt', reason='Windows 大小写不敏感')
def test_plan_rejects_case_insensitive_collision(tmp_path):
    with pytest.raises(ValueError):
        plan_destinations(tmp_path, ['Readme.md', 'readme.md'])
