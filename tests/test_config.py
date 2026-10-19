"""HubConfig 优先级合并、凭证环境变量、LFS pattern 匹配测试。"""

from __future__ import annotations

import pytest

from inmind_hub.config import (
    DEFAULT_LFS_PATTERNS,
    DEFAULT_LFS_THRESHOLD,
    DEFAULT_LFS_USER_AGENT,
    HubConfig,
    is_lfs_path,
    matches_pattern,
)


class TestResolvePrecedence:
    def test_defaults_when_nothing_set(self):
        cfg = HubConfig().resolve(env={})
        assert cfg.max_workers == 4
        assert cfg.connect_timeout == 10.0
        assert cfg.read_timeout == 60.0
        assert cfg.max_retries == 5
        assert cfg.backoff_base == 0.5
        assert cfg.backoff_cap == 8.0
        assert cfg.chunk_size == 262144
        assert cfg.lfs_batch_size == 50
        assert cfg.lfs_threshold == DEFAULT_LFS_THRESHOLD
        assert cfg.lfs_user_agent == DEFAULT_LFS_USER_AGENT
        assert cfg.base_url is None
        assert cfg.token is None

    def test_env_overrides_default(self):
        env = {
            'INMIND_HUB_MAX_WORKERS': '8',
            'INMIND_HUB_CONNECT_TIMEOUT': '3.5',
            'INMIND_HUB_LFS_USER_AGENT': 'custom-agent/1.0',
            'INMIND_HUB_LFS_BATCH_SIZE': '20',
        }
        cfg = HubConfig().resolve(env=env)
        assert cfg.max_workers == 8
        assert cfg.connect_timeout == 3.5
        assert cfg.lfs_user_agent == 'custom-agent/1.0'
        assert cfg.lfs_batch_size == 20

    def test_explicit_beats_env(self):
        env = {'INMIND_HUB_MAX_WORKERS': '8'}
        cfg = HubConfig(max_workers=2).resolve(env=env)
        assert cfg.max_workers == 2

    def test_partial_explicit_rest_from_env(self):
        env = {'INMIND_HUB_MAX_WORKERS': '8', 'INMIND_HUB_CHUNK_SIZE': '1024'}
        cfg = HubConfig(max_workers=1).resolve(env=env)
        assert cfg.max_workers == 1
        assert cfg.chunk_size == 1024

    def test_credentials_default_to_none_without_env(self):
        cfg = HubConfig().resolve(env={})
        assert cfg.base_url is None
        assert cfg.token is None

    def test_credentials_explicit_pass_through(self):
        cfg = HubConfig(base_url='https://gitea.example.com', token='t').resolve(env={})
        assert cfg.base_url == 'https://gitea.example.com'
        assert cfg.token == 't'

    def test_resolve_is_frozen_and_non_destructive(self):
        original = HubConfig()
        original.resolve(env={'INMIND_HUB_MAX_WORKERS': '16'})
        assert original.max_workers is None  # 原对象不被修改

    def test_invalid_env_value_raises(self):
        with pytest.raises(ValueError, match='INMIND_HUB_MAX_WORKERS'):
            HubConfig().resolve(env={'INMIND_HUB_MAX_WORKERS': 'abc'})

    def test_invalid_explicit_value_raises(self):
        with pytest.raises(ValueError, match='max_workers'):
            HubConfig(max_workers=0).resolve(env={})

    @pytest.mark.parametrize(
        'field,value',
        [
            ('max_workers', 0),
            ('connect_timeout', 0),
            ('read_timeout', -1),
            ('chunk_size', 0),
            ('lfs_batch_size', 0),
            ('lfs_threshold', -1),
            ('backoff_cap', 0),
            ('max_retries', -1),
        ],
    )
    def test_validation_ranges(self, field, value):
        with pytest.raises(ValueError, match=field):
            HubConfig(**{field: value}).resolve(env={})


class TestLfsPatterns:
    def test_builtin_template_is_default(self):
        cfg = HubConfig().resolve(env={})
        assert cfg.lfs_patterns is None
        assert cfg.effective_lfs_patterns == DEFAULT_LFS_PATTERNS

    def test_custom_patterns_append_to_builtin(self):
        cfg = HubConfig(lfs_patterns=('*.xyz',)).resolve(env={})
        assert cfg.effective_lfs_patterns == DEFAULT_LFS_PATTERNS + ('*.xyz',)
        assert is_lfs_path('a.xyz', cfg.effective_lfs_patterns)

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

    def test_backslash_path_normalized(self):
        assert matches_pattern('a\\b\\c.bin', '*.bin')

    def test_dot_slash_prefix_stripped(self):
        assert matches_pattern('./a.bin', '*.bin')
        assert matches_pattern('./d/f.bin', 'd/*.bin')

    def test_credentials_from_env(self):
        env = {
            'INMIND_HUB_BASE_URL': 'https://gitea.example.com',
            'INMIND_HUB_TOKEN': 'env-token',
        }
        cfg = HubConfig().resolve(env=env)
        assert cfg.base_url == 'https://gitea.example.com'
        assert cfg.token == 'env-token'

    def test_explicit_credentials_override_env(self):
        env = {'INMIND_HUB_TOKEN': 'env-token', 'INMIND_HUB_BASE_URL': 'https://env.example.com'}
        cfg = HubConfig(base_url='https://explicit.example.com', token='explicit-token').resolve(env=env)
        assert cfg.base_url == 'https://explicit.example.com'
        assert cfg.token == 'explicit-token'

    def test_blank_credential_env_ignored(self):
        env = {'INMIND_HUB_TOKEN': '   '}
        cfg = HubConfig().resolve(env=env)
        assert cfg.token is None
