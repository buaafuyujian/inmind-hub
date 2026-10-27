"""HubConfig 优先级合并、凭证环境变量、LFS pattern 匹配测试。"""

from __future__ import annotations

import pytest

from inmind_hub.config import (
    DEFAULT_LFS_PATTERNS,
    DEFAULT_LFS_THRESHOLD,
    DEFAULT_LFS_USER_AGENT,
    DEFAULT_RAW_USER_AGENT,
    HubConfig,
    is_lfs_path,
    literal_lfs_pattern,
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
        assert cfg.raw_user_agent == DEFAULT_RAW_USER_AGENT
        assert cfg.base_url is None
        assert cfg.token is None

    def test_env_overrides_default(self):
        env = {
            'INMIND_HUB_MAX_WORKERS': '8',
            'INMIND_HUB_CONNECT_TIMEOUT': '3.5',
            'INMIND_HUB_LFS_USER_AGENT': 'custom-agent/1.0',
            'INMIND_HUB_RAW_USER_AGENT': 'git/9.9.9 (custom)',
            'INMIND_HUB_LFS_BATCH_SIZE': '20',
        }
        cfg = HubConfig().resolve(env=env)
        assert cfg.max_workers == 8
        assert cfg.connect_timeout == 3.5
        assert cfg.lfs_user_agent == 'custom-agent/1.0'
        assert cfg.raw_user_agent == 'git/9.9.9 (custom)'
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

    def test_user_agent_fields_reject_blank(self):
        # UA 为空会让网关路由异常：显式空白一律拒绝（lfs/raw 同一规则）。
        # 注意此处同时锁定修复：原 lfs_user_agent 空串校验被数值字段门禁挡死。
        for field in ('lfs_user_agent', 'raw_user_agent'):
            with pytest.raises(ValueError, match='不能为空'):
                HubConfig(**{field: '   '}).resolve(env={})
            with pytest.raises(ValueError, match='不能为空'):
                HubConfig(**{field: ''}).resolve(env={})
        # 空白环境变量视为未设置，回退默认值而不是报错。
        env = {'INMIND_HUB_RAW_USER_AGENT': '  '}
        assert HubConfig().resolve(env=env).raw_user_agent == DEFAULT_RAW_USER_AGENT

    def test_resolve_is_frozen_and_non_destructive(self):
        original = HubConfig()
        original.resolve(env={'INMIND_HUB_MAX_WORKERS': '16'})
        assert original.max_workers is None  # 原对象不被修改

    def test_resolve_already_resolved_is_idempotent(self):
        """已解析配置再次解析时不受新环境变量影响。"""
        first = HubConfig(
            base_url='https://gitea.example.com', token='explicit', max_workers=2
        ).resolve(env={'INMIND_HUB_CHUNK_SIZE': '1024'})
        second = first.resolve(env={
            'INMIND_HUB_BASE_URL': 'https://other.example.com',
            'INMIND_HUB_TOKEN': 'other',
            'INMIND_HUB_MAX_WORKERS': '8',
            'INMIND_HUB_CHUNK_SIZE': '2048',
        })
        assert second == first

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


class TestLiteralLfsPattern:
    """阈值兜底字面模式：生成（config.literal_lfs_pattern）与匹配往返一致。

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


class TestFieldRegistrationInvariant:
    """登记不变量：HubConfig 新增字段时的全部登记点由本类守住。

    resolve() 依赖模块级登记表（_ENV_VARS / _DEFAULTS / 类型分桶），漏登记
    会以 KeyError 或静默走 string 分支的形式爆发——这里失败即提示登记位置。
    """

    def test_every_field_has_env_var_and_default_or_credential(self):
        from dataclasses import fields

        from inmind_hub import config as config_mod

        names = {f.name for f in fields(HubConfig)} - {'lfs_patterns'}
        assert names == set(config_mod._ENV_VARS), '字段与 _ENV_VARS 登记不一致'
        for name in names:
            is_credential = name in ('base_url', 'token')  # 凭证无默认值
            assert is_credential or name in config_mod._DEFAULTS, f'{name} 未在 _DEFAULTS 登记'

    def test_type_buckets_disjoint_and_complete(self):
        from inmind_hub import config as config_mod

        typed = config_mod._INT_FIELDS | config_mod._FLOAT_FIELDS | config_mod._BOOL_FIELDS
        assert config_mod._INT_FIELDS.isdisjoint(config_mod._FLOAT_FIELDS)
        assert config_mod._INT_FIELDS.isdisjoint(config_mod._BOOL_FIELDS)
        assert config_mod._FLOAT_FIELDS.isdisjoint(config_mod._BOOL_FIELDS)
        strings = set(config_mod._ENV_VARS) - typed
        assert strings == {'base_url', 'token', 'lfs_user_agent', 'raw_user_agent'}, \
            '新增 string 字段请显式加入本断言集合（静默走 string 分支的护栏）'
