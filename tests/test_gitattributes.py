"""gitattributes pattern 匹配与字面模式生成测试。"""

from __future__ import annotations

import pytest

from inmind_hub.config import DEFAULT_LFS_PATTERNS
from inmind_hub.gitattributes import is_lfs_path, literal_lfs_pattern, matches_pattern


class TestDefaultLfsPatterns:
    def test_template_representative_entries(self):
        p = DEFAULT_LFS_PATTERNS
        assert is_lfs_path('model.safetensors', p)
        assert is_lfs_path('deep/nested/model.bin', p)  # 任意深度
        assert is_lfs_path('saved_model/variables/variables.data-00000-of-00001', p)
        assert is_lfs_path('train/events.out.tfevents.1690000000.host', p)
        assert is_lfs_path('audio/sample.wav', p)
        assert is_lfs_path('images/photo.jpeg', p)
        assert not is_lfs_path('README.md', p)
        assert not is_lfs_path('script.py', p)
        assert not is_lfs_path('model.json', p)


class TestPatternMatching:
    """gitattributes 子集语义（含路径模式，不按后缀简化）。"""

    @pytest.mark.parametrize(
        'path,pattern,expected',
        [
            ('a.bin', '*.bin', True),
            ('x/y/z.bin', '*.bin', True),  # 无斜杠 pattern 匹配任意深度
            ('a/B.BIN', '*.bin', False),  # 大小写敏感
            ('saved_model/x', 'saved_model/**/*', True),
            ('saved_model/a/b/c', 'saved_model/**/*', True),
            ('saved_model', 'saved_model/**/*', False),  # 目录本身不命中
            ('other/x/y', 'saved_model/**/*', False),
            ('a.tar.gz', '*.tar.*', True),
            ('archive.tar', '*.tar', True),
            ('events.out.tfevents.1', '*tfevents*', True),
            ('x.lfs.bin', '*.lfs.*', True),
            ('train/data.npy', 'train/*.npy', True),  # 含斜杠：整串路径匹配
            ('train/sub/data.npy', 'train/*.npy', False),  # 单 * 不跨目录
            ('train/sub/data.npy', 'train/**/*.npy', True),
            ('data/file[1].bin', 'data/*.bin', True),  # '*' 匹配任意字符含 '['
            ('data/f.bin', 'data/file[1].bin', False),
        ],
    )
    def test_match_semantics(self, path, pattern, expected):
        assert matches_pattern(path, pattern) is expected

    def test_anchored_pattern(self):
        assert matches_pattern('data/x.bin', '/data/*.bin')
        assert not matches_pattern('other/data/x.bin', '/data/*.bin')

    def test_escaped_glob_metachar(self):
        # 阈值兜底的字面量路径：'/' 锚定 + 转义 glob 元字符
        assert matches_pattern('weird[1]/f.bin', '/weird\\[1\\]/f\\.bin')
        assert not matches_pattern('weirdX1/f.bin', '/weird\\[1\\]/f\\.bin')

    def test_quoted_pattern_unquoted_before_match(self):
        # C 风格双引号是 git 对含空白 pattern 的规定写法：先反转义再匹配
        assert matches_pattern('my dir/f.bin', '"/my dir/f.bin"')
        assert not matches_pattern('other/f.bin', '"/my dir/f.bin"')
        # 引号未闭合/不完整时按字面字符处理（确定性，不抛异常）
        assert not matches_pattern('a.bin', '"broken/a.bin')

    def test_quoted_pattern_with_anchor_inside(self):
        # 引号在锚定符之外：解析顺序是先剥引号再判 '/'
        assert matches_pattern('data/x.bin', '"/data/*.bin"')
        assert not matches_pattern('other/data/x.bin', '"/data/*.bin"')

    def test_backslash_path_normalized(self):
        assert matches_pattern('a\\b\\c.bin', '*.bin')

    def test_dot_slash_prefix_stripped(self):
        assert matches_pattern('./a.bin', '*.bin')
        assert matches_pattern('./d/f.bin', 'd/*.bin')


class TestLiteralLfsPattern:
    """阈值兜底字面模式：生成（gitattributes.literal_lfs_pattern）与匹配往返一致。

    同一字符串有两个消费者：自家匹配器（matches_pattern）与真实 git
    （clone 时解析 .gitattributes），往返一致是本特性的核心断言。
    """

    @pytest.mark.parametrize(
        'path',
        [
            'raw/big.dat',                    # 普通路径
            'my dir/f[1]*?.bin',              # 空白 + 全部 glob 元字符
            'weird#name"q".dat',              # '#' 与双引号
            'a\tb.dat',                       # 制表符
            'deep/nested/dir/big.file',       # 深层路径锚定
        ],
    )
    def test_round_trip(self, path):
        literal = literal_lfs_pattern(path)
        assert literal.startswith('"/') and literal.endswith('"')  # 恒引号包裹（LS 同款）
        assert matches_pattern(path, literal)

    def test_no_cross_path_false_positive(self):
        literal = literal_lfs_pattern('raw/big.dat')
        assert not matches_pattern('other/big.dat', literal)   # 锚定根目录
        assert not matches_pattern('raw/bigXdat', literal)     # 字面匹配，不含通配

    def test_metachars_are_literal_not_glob(self):
        # f[1]*.dat 的 pattern 不得命中 f[1]X.dat 以外的相似名
        literal = literal_lfs_pattern('raw/f[1].dat')
        assert not matches_pattern('raw/f1.dat', literal)
        assert matches_pattern('raw/f[1].dat', literal)


