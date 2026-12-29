"""可选的真实 Git 对照：验证上传分类与生成的 .gitattributes 语义一致。

运行时上传仍只用纯 Python 匹配器；本测试仅在开发或 CI 环境找得到 Git 时，
让真实 Git 读取临时 index 中由 A 生成的 .gitattributes，独立回答 filter 属性。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from inmind_hub.committer.base import CommitRequest, GitattributesPolicy, RemoteTreeEntry, TreeFile
from inmind_hub.committer.dulwich_git import _merge_gitattributes
from inmind_hub.committer.gitattributes_overrides import apply_auto_gitattributes
from inmind_hub.config import DEFAULT_LFS_PATTERNS
from inmind_hub.lfs import build_pointer
from inmind_hub.uploader.core import UploadArtifact
from inmind_hub.uploader.scanning import scan_file, threshold_literal_patterns

GIT = shutil.which('git')
THRESHOLD = 64

pytestmark = pytest.mark.skipif(GIT is None, reason='需要本机 Git 作为 attributes 语义的独立参照')


@dataclass(frozen=True)
class Case:
    """独立写明的预期：是否应上传 LFS 实体，以及 Git 的 filter 是否命中 LFS。"""

    path: str
    size: int
    upload_lfs: bool
    git_filter_lfs: bool


CASES = (
    # 内置模板命中：不受目录深度影响，大小写敏感。
    Case('models/tiny.safetensors', 1, True, True),
    Case('images/photo.png', 1, True, True),
    Case('audio/sample.wav', 1, True, True),
    Case('archives/data.tar.gz', 1, True, True),
    Case('datasets/part.lfs.data', 1, True, True),
    Case('logs/train.tfevents.123', 1, True, True),
    Case('saved_model/variables/weights', 1, True, True),
    Case('saved_model/direct', 1, True, True),
    Case('images/photo.PNG', 1, False, False),
    Case('README.md', 1, False, False),
    Case('saved_model', 1, False, False),
    Case('saved_modelish/notes.txt', 1, False, False),
    Case('other/saved_model/notes', 1, False, False),
    Case('archives/data.gz.bak', 1, False, False),
    # 大小阈值边界：命中模板的文件无需额外字面规则，其余文件由上传追加。
    Case('threshold/below.txt', THRESHOLD - 1, False, False),
    Case('threshold/exact.txt', THRESHOLD, True, True),
    Case('threshold/above.txt', THRESHOLD + 1, True, True),
    Case('threshold/matched.png', THRESHOLD + 1, True, True),
    Case('threshold/empty-zero.txt', 0, False, False),
    # 空文件即使命中模板也不写 pointer；Git 属性仍可由规则命中。
    Case('images/empty.png', 0, False, True),
    # 阈值兜底生成根锚定、转义并加引号的字面规则。
    Case('threshold dir/space name.dat', THRESHOLD, True, True),
    Case('threshold [1]/star*question?.dat', THRESHOLD + 1, True, True),
    Case('threshold/special #hash & quote"name.dat', THRESHOLD, True, True),
    Case('阈值/模型数据.数据', THRESHOLD, True, True),
    Case('threshold/#leading-hash.txt', THRESHOLD, True, True),
    Case('threshold/.env.big', THRESHOLD, True, True),
    Case("threshold/single'quote.dat", THRESHOLD, True, True),
    Case('threshold/brace{1}+plus.dat', THRESHOLD, True, True),
    Case('threshold/trailing space .dat', THRESHOLD, True, True),
    Case('threshold/!bang.dat', THRESHOLD, True, True),
    # 近似路径保持小体积，验证转义后的字面规则既命中目标，也不误伤其他路径。
    Case('threshold [1]/starXquestionY.dat', 1, False, False),
    Case('threshold 1/star*question?.dat', 1, False, False),
    Case('threshold/special #hash & quoteXname.dat', 1, False, False),
    Case('threshold dir/space name.dat.bak', 1, False, False),
    Case('thresholds/#leading-hash.txt', 1, False, False),
    Case('阈值X模型数据.数据', 1, False, False),
    Case("threshold/single'quoteX.dat", 1, False, False),
    Case('threshold/above.txt.bak', 1, False, False),
)


def _git_env() -> dict[str, str]:
    """隔离用户与系统 Git 配置，避免 attributes、换行转换或模板污染结果。"""
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env.update(
        {
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_TERMINAL_PROMPT': '0',
            'LC_ALL': 'C',
        }
    )
    return env


def _git_filters(
    root: Path,
    attributes: bytes,
    paths: list[str],
    *,
    nested: dict[str, bytes] | None = None,
    attribute: str = 'filter',
) -> dict[str, str]:
    """把属性文件放进真实 Git index，让 Git 独立报告指定属性。"""
    git = GIT
    assert git is not None
    env = _git_env()
    repo = root / 'git'
    template = root / 'empty-template'
    repo.mkdir()
    template.mkdir()

    def run(*args: str, input: bytes | None = None) -> bytes:
        completed = subprocess.run(
            [git, *args],
            input=input,
            capture_output=True,
            env=env,
            check=True,
        )
        return completed.stdout

    run('init', '-q', '--template=' + str(template), str(repo))
    (repo / '.gitattributes').write_bytes(attributes)
    added = ['.gitattributes']
    for relative, content in (nested or {}).items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        added.append(relative)
    run('-C', str(repo), '-c', 'core.autocrlf=false', 'add', '--', *added)
    stdout = run(
        '-C',
        str(repo),
        '-c',
        'core.ignoreCase=false',
        'check-attr',
        '--cached',
        '-z',
        '--stdin',
        attribute,
        input=b''.join(path.encode('utf-8') + b'\0' for path in paths),
    )
    fields = stdout.split(b'\0')
    assert fields[-1] == b''
    fields.pop()
    assert len(fields) % 3 == 0
    filters: dict[str, str] = {}
    for offset in range(0, len(fields), 3):
        path = fields[offset].decode('utf-8')
        assert fields[offset + 1] == attribute.encode('ascii')
        assert path not in filters
        filters[path] = fields[offset + 2].decode('ascii')
    assert set(filters) == set(paths)
    return filters


def _upload_attributes(root: Path) -> tuple[list[UploadArtifact], bytes]:
    """走真实的扫描分类与 AUTO 渲染，产出待提交的根 .gitattributes。"""
    source = root / 'source'
    source.mkdir()
    artifacts: list[UploadArtifact] = []
    for index, case in enumerate(CASES):
        local = source / f'local-{index}'
        local.write_bytes(b'x' * case.size)
        artifact = scan_file(case.path, local, DEFAULT_LFS_PATTERNS, THRESHOLD)
        assert artifact.size == case.size
        artifacts.append(artifact)
    request = CommitRequest(
        repo='owner/repo',
        branch='out',
        files=tuple(TreeFile(path=artifact.path, content=b'') for artifact in artifacts),
        message='gitattributes conformance',
        author_name='conformance',
        author_email='conformance@example.invalid',
        policy=GitattributesPolicy.AUTO,
        extra_lfs_patterns=threshold_literal_patterns(artifacts, DEFAULT_LFS_PATTERNS),
    )
    entries = _merge_gitattributes(request, DEFAULT_LFS_PATTERNS)
    attributes = next(content for path, content, _mode in entries if path == '.gitattributes')
    assert isinstance(attributes, bytes)
    return artifacts, attributes


def test_real_git_agrees_with_upload_lfs_classification(tmp_path):
    """A 写 pointer 的非空文件，真实 Git 必命中 LFS；其余非空文件不得误命中。"""
    artifacts, attributes = _upload_attributes(tmp_path)
    by_path = {artifact.path: artifact for artifact in artifacts}
    assert set(by_path) == {case.path for case in CASES}
    filters = _git_filters(tmp_path, attributes, [case.path for case in CASES])

    for case in CASES:
        artifact = by_path[case.path]
        expected_filter = 'lfs' if case.git_filter_lfs else 'unspecified'
        assert artifact.lfs == case.upload_lfs, f'A 分类不符: {case.path!r}'
        assert filters[case.path] == expected_filter, f'真实 Git 属性不符: {case.path!r}'
        if artifact.size > 0:
            assert artifact.lfs == (filters[case.path] == 'lfs'), f'两侧不一致: {case.path!r}'

    empty = by_path['images/empty.png']
    assert empty.lfs is False
    assert filters['images/empty.png'] == 'lfs'


def test_real_git_nested_pointer_override_only_changes_target_path(tmp_path):
    root = b'*.bin filter=lfs diff=lfs merge=lfs -text\n'
    old = b'*.dat -filter -diff -merge -text\n'
    pointer = build_pointer('a' * 64, 123)
    files = (('.gitattributes', root, 0o100644), ('sub/big.dat', pointer, 0o100644))
    request = CommitRequest(
        repo='owner/repo',
        branch='main',
        files=tuple(TreeFile(path, content) for path, content, _mode in files),
        message='nested override',
        author_name='conformance',
        author_email='conformance@example.invalid',
    )
    entries = apply_auto_gitattributes(
        request,
        files,
        lfs_patterns=('*',),
        base_entries=(RemoteTreeEntry('sub/.gitattributes', 0o100644, '1' * 40),),
        read_base_file={'sub/.gitattributes': old}.get,
    )
    updated = {path: content for path, content, _mode in entries if isinstance(content, bytes)}

    filters = _git_filters(
        tmp_path,
        updated['.gitattributes'],
        ['sub/big.dat', 'sub/other.dat'],
        nested={'sub/.gitattributes': updated['sub/.gitattributes']},
    )

    assert filters == {'sub/big.dat': 'lfs', 'sub/other.dat': 'unset'}
    assert updated['sub/.gitattributes'] == old + b'"/big.dat" filter=lfs diff=lfs merge=lfs -text\n'


def test_real_git_root_negative_override_only_disables_lfs_on_target(tmp_path):
    root = b'*.custom filter=lfs diff=lfs merge=lfs -text\n'
    files = (
        ('.gitattributes', root, 0o100644),
        ('data/small.custom', b'plain', 0o100644),
    )
    request = CommitRequest(
        repo='owner/repo',
        branch='main',
        files=tuple(TreeFile(path, content) for path, content, _mode in files),
        message='plain override',
        author_name='conformance',
        author_email='conformance@example.invalid',
    )
    entries = apply_auto_gitattributes(request, files, lfs_patterns=('*',))
    updated = {path: content for path, content, _mode in entries if isinstance(content, bytes)}

    filter_root = tmp_path / 'filter'
    filter_root.mkdir()
    filters = _git_filters(filter_root, updated['.gitattributes'], ['data/small.custom', 'data/other.custom'])
    diff_root = tmp_path / 'diff'
    diff_root.mkdir()
    diff = _git_filters(diff_root, updated['.gitattributes'], ['data/small.custom'], attribute='diff')

    assert filters == {'data/small.custom': 'unset', 'data/other.custom': 'lfs'}
    assert diff == {'data/small.custom': 'unset'}


def test_real_git_non_boundary_double_star_needs_explicit_pointer_rule(tmp_path):
    old = b'a/**b.dat filter=lfs diff=lfs merge=lfs -text\n'
    pointer = build_pointer('a' * 64, 123)
    files = (('.gitattributes', old, 0o100644), ('a/x/y/b.dat', pointer, 0o100644))
    request = CommitRequest(
        repo='owner/repo',
        branch='main',
        files=tuple(TreeFile(path, content) for path, content, _mode in files),
        message='double star semantics',
        author_name='conformance',
        author_email='conformance@example.invalid',
    )
    entries = apply_auto_gitattributes(request, files, lfs_patterns=('*',))
    updated = {path: content for path, content, _mode in entries if isinstance(content, bytes)}

    filters = _git_filters(tmp_path, updated['.gitattributes'], ['a/x/y/b.dat', 'a/xb.dat'])

    assert updated['.gitattributes'] == old + b'"/a/x/y/b.dat" filter=lfs diff=lfs merge=lfs -text\n'
    assert filters == {'a/x/y/b.dat': 'lfs', 'a/xb.dat': 'lfs'}
