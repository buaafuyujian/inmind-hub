"""上传属性规划器：最终生效值、精确覆盖、旧规则整理与策略边界。"""

from __future__ import annotations

from pathlib import Path

import pytest

from inmind_hub.committer import (
    CommitRequest,
    GitattributesPolicy,
    RemoteTreeEntry,
)
from inmind_hub.committer.gitattributes_overrides import apply_auto_gitattributes
from inmind_hub.errors import GitCommitFailed
from inmind_hub.gitattributes import literal_lfs_pattern
from inmind_hub.lfs import build_pointer

ROOT = b'*.bin filter=lfs diff=lfs merge=lfs -text\n'
POINTER = build_pointer('a' * 64, 123)
NEGATIVE = b'-filter -diff -merge -text'
POSITIVE = b'filter=lfs diff=lfs merge=lfs -text'
ATTR_SHA = '1' * 40


def _request(*, policy: GitattributesPolicy = GitattributesPolicy.AUTO) -> CommitRequest:
    return CommitRequest(
        repo='owner/repo',
        branch='main',
        files=(),
        message='upload',
        author_name='tester',
        author_email='tester@example.invalid',
        policy=policy,
        gitattributes_content=b'' if policy is GitattributesPolicy.CUSTOM else None,
    )


def _apply(
    files: tuple[tuple[str, bytes | Path, int], ...],
    *,
    policy: GitattributesPolicy = GitattributesPolicy.AUTO,
    lfs_patterns: tuple[str, ...] = ('*',),
    base: tuple[RemoteTreeEntry, ...] = (),
    attributes: dict[str, bytes] | None = None,
) -> tuple[tuple[str, bytes | Path, int], ...]:
    mapping = attributes or {}

    def read_base(path: str) -> bytes | None:
        return mapping.get(path)

    return apply_auto_gitattributes(
        _request(policy=policy),
        files,
        lfs_patterns=lfs_patterns,
        base_entries=base,
        read_base_file=read_base,
    )


def _contents(entries: tuple[tuple[str, bytes | Path, int], ...]) -> dict[str, bytes]:
    return {path: content for path, content, _mode in entries if isinstance(content, bytes)}


def test_pointer_already_declared_by_root_template_is_unchanged():
    files = (('.gitattributes', ROOT, 0o100644), ('models/a.bin', POINTER, 0o100644))

    assert _apply(files) == files


def test_pointer_below_nested_negative_rule_updates_only_nearest_existing_file():
    old = b'*.dat -filter -diff -merge -text\n'
    files = (('.gitattributes', ROOT, 0o100644), ('sub/big.dat', POINTER, 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o100755, ATTR_SHA),)

    result = _apply(files, base=base, attributes={'sub/.gitattributes': old})

    assert result[:2] == files
    assert result[2] == ('sub/.gitattributes', old + b'"/big.dat" ' + POSITIVE + b'\n', 0o100755)


def test_deep_pointer_uses_existing_ancestor_file_without_creating_child_attribute():
    old = b'*.dat -filter -diff -merge -text\n'
    files = (('.gitattributes', ROOT, 0o100644), ('sub/deep/big.dat', POINTER, 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o100644, ATTR_SHA),)

    result = _apply(files, base=base, attributes={'sub/.gitattributes': old})

    assert [entry[0] for entry in result] == ['.gitattributes', 'sub/deep/big.dat', 'sub/.gitattributes']
    assert result[-1][1] == old + b'"/deep/big.dat" ' + POSITIVE + b'\n'


def test_pointer_cleans_stale_exact_rules_and_keeps_unrelated_attributes():
    old = (
        b'# keep comment and broad rule\r\n'
        b'*.dat -filter -diff -merge -text\r\n'
        b'"/big.dat" -filter -diff -merge -text\r\n'
        b'"/big.dat" eol=lf filter=lfs diff=lfs merge=lfs -text custom=1\r\n'
    )
    files = (('.gitattributes', ROOT, 0o100644), ('sub/big.dat', POINTER, 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o100644, ATTR_SHA),)

    result = _apply(files, base=base, attributes={'sub/.gitattributes': old})

    expected = (
        b'# keep comment and broad rule\r\n'
        b'*.dat -filter -diff -merge -text\r\n'
        b'"/big.dat" eol=lf custom=1\r\n'
        b'"/big.dat" ' + POSITIVE + b'\n'
    )
    assert result[-1][1] == expected


def test_plain_file_under_custom_root_lfs_rule_gets_one_exact_negative():
    root = b'*.custom filter=lfs diff=lfs merge=lfs -text\n' + ROOT
    files = (('.gitattributes', root, 0o100644), ('data/a.custom', b'plain', 0o100644))

    result = _apply(files)

    assert result[0][1] == root + b'"/data/a.custom" ' + NEGATIVE + b'\n'
    assert result[1] == files[1]


def test_plain_file_under_nested_lfs_rule_is_overridden_in_same_directory_file():
    old = b'*.custom filter=lfs diff=lfs merge=lfs -text\n'
    files = (('.gitattributes', ROOT, 0o100644), ('sub/a.custom', b'plain', 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o100644, ATTR_SHA),)

    result = _apply(files, base=base, attributes={'sub/.gitattributes': old})

    assert result[-1][1] == old + b'"/a.custom" ' + NEGATIVE + b'\n'


def test_plain_file_without_effective_managed_attributes_is_unchanged(tmp_path):
    local = tmp_path / 'readme.md'
    local.write_bytes(b'plain')
    files = (('.gitattributes', ROOT, 0o100644), ('docs/readme.md', Path(local), 0o100644))

    assert _apply(files) == files


def test_empty_non_pointer_matching_lfs_pattern_is_declared_plain():
    files = (('.gitattributes', ROOT, 0o100644), ('images/empty.bin', b'', 0o100644))

    result = _apply(files)

    assert result[0][1] == ROOT + b'"/images/empty.bin" ' + NEGATIVE + b'\n'


def test_shrunk_path_replaces_stale_positive_literal_with_negative_protection():
    root = b'"/data/result.dat" ' + POSITIVE + b'\n' + ROOT
    files = (('.gitattributes', root, 0o100644), ('data/result.dat', b'small', 0o100644))

    result = _apply(files)

    assert result == (
        ('.gitattributes', ROOT + b'"/data/result.dat" ' + NEGATIVE + b'\n', 0o100644),
        files[1],
    )


def test_macros_and_unspecified_reset_participate_in_effective_values():
    root = (
        b'[attr]asset filter=lfs diff=lfs merge=lfs -text\n'
        b'*.asset asset\n'
        b'*.txt filter=lfs\n'
        b'*.txt !filter\n'
        b'*.log binary\n' + ROOT
    )
    files = (
        ('.gitattributes', root, 0o100644),
        ('models/a.asset', POINTER, 0o100644),
        ('notes/a.txt', b'notes', 0o100644),
        ('logs/a.log', b'logs', 0o100644),
    )

    result = _apply(files)
    assert result[0][1] == root + b'"/logs/a.log" ' + NEGATIVE + b'\n'
    assert result[1:] == files[1:]


def test_uninterpretable_pattern_is_conservatively_overridden_for_plain_file():
    root = b'"bad\\q" filter=lfs\n' + ROOT
    files = (('.gitattributes', root, 0o100644), ('docs/a.txt', b'plain', 0o100644))

    result = _apply(files)

    assert result[0][1] == root + b'"/docs/a.txt" ' + NEGATIVE + b'\n'


def test_malformed_attribute_token_is_conservatively_overridden_and_never_deleted():
    old = b'*.dat -filter=x\n"/big.dat" filter=lfs -broken=x custom=1\n'
    files = (('.gitattributes', ROOT, 0o100644), ('sub/big.dat', POINTER, 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o100644, ATTR_SHA),)

    result = _apply(files, base=base, attributes={'sub/.gitattributes': old})

    expected_old = b'*.dat -filter=x\n"/big.dat" -broken=x custom=1\n'
    assert result[-1][1] == expected_old + b'"/big.dat" ' + POSITIVE + b'\n'


def test_special_nested_path_is_idempotent_and_multiple_files_accumulate():
    old = b'*.dat -filter -diff -merge -text\n'
    bases = (RemoteTreeEntry('sub dir/.gitattributes', 0o100644, ATTR_SHA),)
    special = 'sub dir/space [1]*?中文.dat'
    first_files = (
        ('.gitattributes', ROOT, 0o100644),
        (special, POINTER, 0o100644),
        ('sub dir/b.dat', POINTER, 0o100644),
    )

    first = _apply(first_files, base=bases, attributes={'sub dir/.gitattributes': old})
    attributes = _contents(first)['sub dir/.gitattributes']
    assert attributes == (
        old
        + b'"/b.dat" '
        + POSITIVE
        + b'\n'
        + literal_lfs_pattern('space [1]*?中文.dat').encode('utf-8')
        + b' '
        + POSITIVE
        + b'\n'
    )

    final_files = tuple(
        (path, attributes if path == 'sub dir/.gitattributes' else content, mode) for path, content, mode in first
    )
    second = _apply(final_files)
    assert _contents(second) == _contents(final_files)


@pytest.mark.parametrize('policy', [GitattributesPolicy.CUSTOM, GitattributesPolicy.NONE])
def test_custom_and_none_are_never_reconciled(policy):
    files = (('.gitattributes', b'mine\n', 0o100644), ('sub/big.dat', POINTER, 0o100644))

    assert _apply(files, policy=policy) == files


def test_missing_remote_attribute_content_fails_instead_of_overwriting_blindly():
    files = (('.gitattributes', ROOT, 0o100644), ('sub/big.dat', POINTER, 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o100644, ATTR_SHA),)

    with pytest.raises(GitCommitFailed):
        _apply(files, base=base, attributes={})


def test_symlinked_base_attribute_is_not_treated_as_regular_rules():
    files = (('.gitattributes', ROOT, 0o100644), ('sub/big.dat', POINTER, 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o120000, ATTR_SHA),)

    result = _apply(files, base=base)

    assert result[0][1] == ROOT + b'"/sub/big.dat" ' + POSITIVE + b'\n'
    assert [entry[0] for entry in result] == ['.gitattributes', 'sub/big.dat']


def test_root_attribute_missing_from_auto_entries_is_left_untouched():
    files = (('models/a.bin', POINTER, 0o100644),)

    assert _apply(files) == files


def test_malformed_pointer_like_blob_is_treated_as_plain_content():
    files = (
        ('.gitattributes', ROOT, 0o100644),
        ('models/a.bin', b'version https://git-lfs.github.com/spec/v1\nbroken\n', 0o100644),
    )

    result = _apply(files)

    assert result[0][1] == ROOT + b'"/models/a.bin" ' + NEGATIVE + b'\n'


def test_git_c_quoted_octal_pattern_and_unknown_attributes_are_understood():
    root = (
        b'"caf\\303\\251.txt" filter=lfs diff=lfs merge=lfs -text\n'
        b'"bad\\q" custom=1\n'
        b'*.txt linguist-language=Text\n' + ROOT
    )
    files = (
        ('.gitattributes', root, 0o100644),
        ('café.txt', POINTER, 0o100644),
        ('docs/readme.txt', b'plain', 0o100644),
    )

    assert _apply(files) == files


@pytest.mark.parametrize(
    'rule',
    [
        b'[z-a] filter=lfs\n',
        b'\xff filter=lfs\n',
    ],
)
def test_malformed_or_non_utf8_pattern_is_conservatively_overridden(rule):
    root = rule + ROOT
    files = (('.gitattributes', root, 0o100644), ('docs/a.txt', b'plain', 0o100644))

    result = _apply(files)

    assert result[0][1] == root + b'"/docs/a.txt" ' + NEGATIVE + b'\n'


def test_recursive_custom_macro_affects_plain_file_and_invalid_definition_is_ignored():
    root = b'[attr]bad !filter\n[attr]base filter=lfs\n[attr]full base diff=lfs merge=lfs -text\n*.chain full\n' + ROOT
    files = (('.gitattributes', root, 0o100644), ('notes/a.chain', b'plain', 0o100644))

    result = _apply(files)

    assert result[0][1] == root + b'"/notes/a.chain" ' + NEGATIVE + b'\n'


def test_noncanonical_relative_exact_rule_is_cleaned_and_unrelated_line_kept():
    old = (
        b'*.dat filter=lfs diff=lfs merge=lfs -text\n'
        b'deep/big.dat -filter -diff -merge -text custom=1\n'
        b'"/deep/big.dat" eol=lf\n'
    )
    files = (('.gitattributes', ROOT, 0o100644), ('sub/deep/big.dat', POINTER, 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o100644, ATTR_SHA),)

    result = _apply(files, base=base, attributes={'sub/.gitattributes': old})

    expected_old = b'*.dat filter=lfs diff=lfs merge=lfs -text\ndeep/big.dat custom=1\n"/deep/big.dat" eol=lf\n'
    # 清理后保留的宽泛 *.dat 已经正确声明 LFS，不再追加冗余的精确规则。
    assert result[-1][1] == expected_old


def test_existing_attribute_without_final_newline_is_preserved_before_append():
    old = b'*.dat -filter -diff -merge -text'
    files = (('.gitattributes', ROOT, 0o100644), ('sub/big.dat', POINTER, 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o100644, ATTR_SHA),)

    result = _apply(files, base=base, attributes={'sub/.gitattributes': old})

    assert result[-1][1] == old + b'\n"/big.dat" ' + POSITIVE + b'\n'


def test_uploaded_nested_attribute_file_is_read_as_later_rules(tmp_path):
    local = tmp_path / '.gitattributes'
    local.write_bytes(b'*.custom filter=lfs diff=lfs merge=lfs -text\n')
    files = (
        ('.gitattributes', ROOT, 0o100644),
        ('sub/.gitattributes', Path(local), 0o100644),
        ('sub/a.custom', b'plain', 0o100644),
    )

    result = _apply(files)

    assert result[1][1] == local.read_bytes() + b'"/a.custom" ' + NEGATIVE + b'\n'


def test_existing_base_attribute_without_reader_fails_closed():
    files = (('.gitattributes', ROOT, 0o100644), ('sub/big.dat', POINTER, 0o100644))
    base = (RemoteTreeEntry('sub/.gitattributes', 0o100644, ATTR_SHA),)

    with pytest.raises(GitCommitFailed):
        apply_auto_gitattributes(_request(), files, lfs_patterns=('*',), base_entries=base)


def test_plain_file_with_canonical_negative_rule_is_preserved_not_deleted():
    old = b'"/blob.dat" ' + NEGATIVE + b'\n'
    files = (
        ('.gitattributes', ROOT, 0o100644),
        ('data/blob.dat', b'plain', 0o100644),
        ('data/.gitattributes', old, 0o100644),
    )

    result = _apply(files)

    assert _contents(result)['data/.gitattributes'] == old


def test_partial_unset_rule_is_completed_for_plain_file_but_full_unset_is_kept():
    partial = b'*.dat -filter\n'
    full = b'*.dat -filter -diff -merge -text\n'
    partial_files = (
        ('.gitattributes', ROOT, 0o100644),
        ('data/.gitattributes', partial, 0o100644),
        ('data/a.dat', b'plain', 0o100644),
    )
    full_files = (
        ('.gitattributes', ROOT, 0o100644),
        ('other/.gitattributes', full, 0o100644),
        ('other/a.dat', b'plain', 0o100644),
    )

    partial_result = _apply(partial_files)
    full_result = _apply(full_files)

    assert _contents(partial_result)['data/.gitattributes'] == partial + b'"/a.dat" ' + NEGATIVE + b'\n'
    assert _contents(full_result)['other/.gitattributes'] == full


def test_non_boundary_double_star_is_treated_as_ordinary_stars_for_pointer_declaration():
    invalid = b'a/**b.dat ' + POSITIVE + b'\n'
    valid = b'a/**/c.dat ' + POSITIVE + b'\n'
    root = invalid + valid + ROOT
    files = (
        ('.gitattributes', root, 0o100644),
        ('a/x/y/b.dat', POINTER, 0o100644),
        ('a/x/y/c.dat', POINTER, 0o100644),
    )

    result = _apply(files)

    assert result[0][1] == root + b'"/a/x/y/b.dat" ' + POSITIVE + b'\n'


def test_pointer_shaped_plain_bytes_are_not_lfs_when_path_was_not_classified_lfs():
    root = b'*.txt filter=lfs diff=lfs merge=lfs -text\n' + ROOT
    files = (
        ('.gitattributes', root, 0o100644),
        ('docs/example.txt', POINTER, 0o100644),
    )

    result = _apply(files, lfs_patterns=())

    assert result[0][1] == root + b'"/docs/example.txt" ' + NEGATIVE + b'\n'
