"""HubConfig 优先级合并、默认值与字段登记测试。"""

from __future__ import annotations

import pytest

from inmind_hub.config import (
    DEFAULT_LFS_PATTERNS,
    DEFAULT_LFS_THRESHOLD,
    DEFAULT_LFS_USER_AGENT,
    DEFAULT_RAW_USER_AGENT,
    HubConfig,
)


class TestResolvePrecedence:
    def test_defaults_when_nothing_set(self):
        cfg = HubConfig().resolve(env={})
        assert cfg.max_workers == 4
        assert cfg.connect_timeout == 10.0
        assert cfg.read_timeout == 60.0
        assert cfg.download_lock_timeout == 60.0
        assert cfg.download_replace_retry_timeout == 1.0
        assert cfg.max_retries == 5
        assert cfg.backoff_base == 0.5
        assert cfg.backoff_cap == 8.0
        assert cfg.chunk_size == 262144
        assert cfg.lfs_upload_batch_size == 50
        assert cfg.lfs_download_batch_size == 50
        assert cfg.lfs_threshold == DEFAULT_LFS_THRESHOLD
        assert cfg.lfs_user_agent == DEFAULT_LFS_USER_AGENT
        assert cfg.raw_user_agent == DEFAULT_RAW_USER_AGENT
        assert cfg.hf_checkpointed_upload_optimization is False
        assert cfg.base_url is None
        assert cfg.token is None
        assert cfg.hosts == {}

    def test_env_overrides_default(self):
        env = {
            'INMIND_HUB_MAX_WORKERS': '8',
            'INMIND_HUB_CONNECT_TIMEOUT': '3.5',
            'INMIND_HUB_LFS_USER_AGENT': 'custom-agent/1.0',
            'INMIND_HUB_RAW_USER_AGENT': 'git/9.9.9 (custom)',
            'INMIND_HUB_LFS_UPLOAD_BATCH_SIZE': '20',
            'INMIND_HUB_LFS_DOWNLOAD_BATCH_SIZE': '30',
            'INMIND_HUB_DOWNLOAD_LOCK_TIMEOUT': '12.5',
            'INMIND_HUB_DOWNLOAD_REPLACE_RETRY_TIMEOUT': '0.375',
        }
        cfg = HubConfig().resolve(env=env)
        assert cfg.max_workers == 8
        assert cfg.connect_timeout == 3.5
        assert cfg.lfs_user_agent == 'custom-agent/1.0'
        assert cfg.raw_user_agent == 'git/9.9.9 (custom)'
        assert cfg.lfs_upload_batch_size == 20
        assert cfg.lfs_download_batch_size == 30
        assert cfg.download_lock_timeout == 12.5
        assert cfg.download_replace_retry_timeout == 0.375

    def test_lfs_batch_sizes_are_direction_specific(self):
        cfg = HubConfig(lfs_upload_batch_size=7, lfs_download_batch_size=9).resolve(
            env={
                'INMIND_HUB_LFS_UPLOAD_BATCH_SIZE': '20',
                'INMIND_HUB_LFS_DOWNLOAD_BATCH_SIZE': '30',
            }
        )
        assert cfg.lfs_upload_batch_size == 7
        assert cfg.lfs_download_batch_size == 9
        assert not hasattr(cfg, 'lfs_batch_size')
        assert HubConfig().resolve(env={'INMIND_HUB_LFS_BATCH_SIZE': '1'}).lfs_upload_batch_size == 50
        assert HubConfig().resolve(env={'INMIND_HUB_LFS_BATCH_SIZE': '1'}).lfs_download_batch_size == 50
        with pytest.raises(TypeError):
            HubConfig(lfs_batch_size=10)  # type: ignore[call-arg]

    @pytest.mark.parametrize('field', ['lfs_upload_batch_size', 'lfs_download_batch_size'])
    @pytest.mark.parametrize('value', [True, 1.5, '4'])
    def test_lfs_batch_sizes_require_integers(self, field, value):
        with pytest.raises(ValueError, match=field):
            HubConfig(**{field: value}).resolve(env={})

    def test_hf_checkpointed_upload_optimization_bool_and_env(self):
        enabled = {
            'INMIND_HUB_HF_CHECKPOINTED_UPLOAD_OPTIMIZATION': 'Yes',
        }
        assert HubConfig().resolve(env=enabled).hf_checkpointed_upload_optimization is True
        assert (
            HubConfig(hf_checkpointed_upload_optimization=True).resolve(env={}).hf_checkpointed_upload_optimization
            is True
        )
        assert (
            HubConfig(hf_checkpointed_upload_optimization=False)
            .resolve(env={'INMIND_HUB_HF_CHECKPOINTED_UPLOAD_OPTIMIZATION': 'true'})
            .hf_checkpointed_upload_optimization
            is False
        )

    def test_download_lock_timeout_explicit_beats_env(self):
        cfg = HubConfig(download_lock_timeout=3.0).resolve(env={'INMIND_HUB_DOWNLOAD_LOCK_TIMEOUT': '9'})
        assert cfg.download_lock_timeout == 3.0

    def test_download_replace_retry_timeout_explicit_and_zero(self):
        env = {'INMIND_HUB_DOWNLOAD_REPLACE_RETRY_TIMEOUT': '9'}
        assert HubConfig(download_replace_retry_timeout=0).resolve(env=env).download_replace_retry_timeout == 0
        assert HubConfig(download_replace_retry_timeout=0.5).resolve(env={}).download_replace_retry_timeout == 0.5
        with pytest.raises(ValueError, match='download_replace_retry_timeout'):
            HubConfig(download_replace_retry_timeout=True).resolve(env={})
        with pytest.raises(ValueError, match='INMIND_HUB_DOWNLOAD_REPLACE_RETRY_TIMEOUT'):
            HubConfig().resolve(env={'INMIND_HUB_DOWNLOAD_REPLACE_RETRY_TIMEOUT': 'slow'})

    @pytest.mark.parametrize('value', [True, '10'])
    def test_download_lock_timeout_rejects_non_numeric_values(self, value):
        with pytest.raises(ValueError, match='download_lock_timeout'):
            HubConfig(download_lock_timeout=value).resolve(env={})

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
        first = HubConfig(base_url='https://gitea.example.com', token='explicit', max_workers=2).resolve(
            env={'INMIND_HUB_CHUNK_SIZE': '1024'}
        )
        second = first.resolve(
            env={
                'INMIND_HUB_BASE_URL': 'https://other.example.com',
                'INMIND_HUB_TOKEN': 'other',
                'INMIND_HUB_MAX_WORKERS': '8',
                'INMIND_HUB_CHUNK_SIZE': '2048',
            }
        )
        assert second == first

    def test_invalid_env_value_raises(self):
        with pytest.raises(ValueError, match='INMIND_HUB_MAX_WORKERS'):
            HubConfig().resolve(env={'INMIND_HUB_MAX_WORKERS': 'abc'})

    def test_invalid_explicit_value_raises(self):
        with pytest.raises(ValueError, match='max_workers'):
            HubConfig(max_workers=0).resolve(env={})

    @pytest.mark.parametrize(
        'field',
        [
            'connect_timeout',
            'read_timeout',
            'download_lock_timeout',
            'download_replace_retry_timeout',
            'backoff_base',
            'backoff_cap',
        ],
    )
    @pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
    def test_validation_rejects_non_finite_floats(self, field, value):
        with pytest.raises(ValueError, match='有限数值'):
            HubConfig(**{field: value}).resolve(env={})

    @pytest.mark.parametrize('value', [True, 1.5, '4'])
    def test_validation_rejects_non_integer_values(self, value):
        with pytest.raises(ValueError, match='必须是整数'):
            HubConfig(max_workers=value).resolve(env={})

    @pytest.mark.parametrize('value', [True, '10'])
    def test_validation_rejects_non_numeric_timeouts(self, value):
        with pytest.raises(ValueError, match='有限数值'):
            HubConfig(connect_timeout=value).resolve(env={})

    @pytest.mark.parametrize(
        'field,value',
        [
            ('max_workers', 0),
            ('connect_timeout', 0),
            ('read_timeout', -1),
            ('download_lock_timeout', 0),
            ('download_lock_timeout', -1),
            ('download_replace_retry_timeout', -1),
            ('chunk_size', 0),
            ('lfs_upload_batch_size', 0),
            ('lfs_download_batch_size', 0),
            ('lfs_threshold', -1),
            ('backoff_cap', 0),
            ('max_retries', -1),
        ],
    )
    def test_validation_ranges(self, field, value):
        with pytest.raises(ValueError, match=field):
            HubConfig(**{field: value}).resolve(env={})


def test_gitattributes_compatibility_exports():
    """旧 config 导入路径继续指向 gitattributes 中的同一实现。"""
    from inmind_hub import config as config_mod
    from inmind_hub import gitattributes as gitattributes_mod

    assert config_mod.matches_pattern is gitattributes_mod.matches_pattern
    assert config_mod.is_lfs_path is gitattributes_mod.is_lfs_path
    assert config_mod.literal_lfs_pattern is gitattributes_mod.literal_lfs_pattern


class TestCredentials:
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


class TestLfsPatterns:
    def test_builtin_template_is_default(self):
        cfg = HubConfig().resolve(env={})
        assert cfg.lfs_patterns is None
        assert cfg.effective_lfs_patterns == DEFAULT_LFS_PATTERNS

    def test_custom_patterns_append_to_builtin(self):
        cfg = HubConfig(lfs_patterns=('*.xyz',)).resolve(env={})
        assert cfg.effective_lfs_patterns == DEFAULT_LFS_PATTERNS + ('*.xyz',)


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

        typed = (
            config_mod._INT_FIELDS
            | config_mod._FLOAT_FIELDS
            | config_mod._BOOL_FIELDS
            | {'verify_remote', 'single_file_download_mode'}
        )
        assert config_mod._INT_FIELDS.isdisjoint(config_mod._FLOAT_FIELDS)
        assert config_mod._INT_FIELDS.isdisjoint(config_mod._BOOL_FIELDS)
        assert config_mod._FLOAT_FIELDS.isdisjoint(config_mod._BOOL_FIELDS)
        strings = set(config_mod._ENV_VARS) - typed
        assert strings == {
            'base_url',
            'token',
            'lfs_user_agent',
            'raw_user_agent',
            'hosts',
            'cache_dir',
            'cache_lfs_dir',
        }, '新增 string 字段请显式加入本断言集合（静默走 string 分支的护栏）'


def test_verify_remote_config_precedence_and_validation():
    from inmind_hub import RemoteVerifyLevel

    assert HubConfig().resolve(env={}).verify_remote is RemoteVerifyLevel.OFF
    assert not RemoteVerifyLevel.OFF
    assert RemoteVerifyLevel.METADATA
    assert HubConfig().resolve(env={'INMIND_HUB_VERIFY_REMOTE': 'true'}).verify_remote is RemoteVerifyLevel.METADATA
    assert (
        HubConfig(verify_remote=False).resolve(env={'INMIND_HUB_VERIFY_REMOTE': '1'}).verify_remote
        is RemoteVerifyLevel.OFF
    )
    for raw, expected in (
        ('on', RemoteVerifyLevel.METADATA),
        ('metadata', RemoteVerifyLevel.METADATA),
        ('blob_content', RemoteVerifyLevel.BLOB_CONTENT),
        ('FULL', RemoteVerifyLevel.FULL),
        ('off', RemoteVerifyLevel.OFF),
        ('0', RemoteVerifyLevel.OFF),
    ):
        assert HubConfig().resolve(env={'INMIND_HUB_VERIFY_REMOTE': raw}).verify_remote is expected
    for value in (True, False, RemoteVerifyLevel.BLOB_CONTENT, RemoteVerifyLevel.FULL):
        assert HubConfig(verify_remote=value).resolve(env={}).verify_remote is (
            value
            if isinstance(value, RemoteVerifyLevel)
            else (RemoteVerifyLevel.METADATA if value else RemoteVerifyLevel.OFF)
        )
    with pytest.raises(ValueError, match='verify_remote'):
        HubConfig(verify_remote='full').resolve(env={})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='INMIND_HUB_VERIFY_REMOTE'):
        HubConfig().resolve(env={'INMIND_HUB_VERIFY_REMOTE': 'invalid'})


def test_reuse_identical_commit_default_false_env_and_explicit_precedence():
    assert HubConfig().resolve(env={}).reuse_identical_commit is False
    for raw in ('1', 'true', 'yes', 'on', 'TRUE'):
        assert HubConfig().resolve(env={'INMIND_HUB_REUSE_IDENTICAL_COMMIT': raw}).reuse_identical_commit is True
    for raw in ('0', 'false', 'no', 'off'):
        assert HubConfig().resolve(env={'INMIND_HUB_REUSE_IDENTICAL_COMMIT': raw}).reuse_identical_commit is False
    assert (
        HubConfig(reuse_identical_commit=False)
        .resolve(env={'INMIND_HUB_REUSE_IDENTICAL_COMMIT': 'true'})
        .reuse_identical_commit
        is False
    )
    assert (
        HubConfig(reuse_identical_commit=True)
        .resolve(env={'INMIND_HUB_REUSE_IDENTICAL_COMMIT': 'false'})
        .reuse_identical_commit
        is True
    )
    with pytest.raises(ValueError, match='INMIND_HUB_REUSE_IDENTICAL_COMMIT'):
        HubConfig().resolve(env={'INMIND_HUB_REUSE_IDENTICAL_COMMIT': 'invalid'})


def test_single_file_download_mode_default_enum_env_and_explicit_precedence():
    from inmind_hub import SingleFileDownloadMode
    from inmind_hub.config import SingleFileDownloadMode as ConfigMode

    assert SingleFileDownloadMode is ConfigMode
    assert HubConfig().resolve(env={}).single_file_download_mode is SingleFileDownloadMode.RESUMABLE
    for raw, expected in (
        ('resumable', SingleFileDownloadMode.RESUMABLE),
        ('  ISOLATED  ', SingleFileDownloadMode.ISOLATED),
        ('Isolated', SingleFileDownloadMode.ISOLATED),
    ):
        resolved = HubConfig().resolve(env={'INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE': raw})
        assert resolved.single_file_download_mode is expected
    assert (
        HubConfig(single_file_download_mode=SingleFileDownloadMode.RESUMABLE)
        .resolve(env={'INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE': 'isolated'})
        .single_file_download_mode
        is SingleFileDownloadMode.RESUMABLE
    )
    assert (
        HubConfig(single_file_download_mode=SingleFileDownloadMode.ISOLATED)
        .resolve(env={'INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE': 'resumable'})
        .single_file_download_mode
        is SingleFileDownloadMode.ISOLATED
    )
    with pytest.raises(ValueError, match='single_file_download_mode'):
        HubConfig(single_file_download_mode='isolated').resolve(env={})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match='INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE'):
        HubConfig().resolve(env={'INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE': 'unique'})


def test_cache_dir_defaults_and_environment(tmp_path):
    assert HubConfig().resolve(env={}).cache_dir is None
    assert HubConfig().resolve(env={'INMIND_HUB_CACHE_DIR': 'cache/objects'}).cache_dir == 'cache/objects'
    assert HubConfig(cache_dir=tmp_path).resolve(env={'INMIND_HUB_CACHE_DIR': 'other'}).cache_dir == tmp_path


def test_cache_lfs_dir_and_size_threshold_defaults_and_precedence(tmp_path):
    from inmind_hub.config import DEFAULT_CACHE_SIZE_THRESHOLD

    cfg = HubConfig().resolve(env={})
    assert cfg.cache_dir is None and cfg.cache_lfs_dir is None
    assert cfg.cache_size_threshold == DEFAULT_CACHE_SIZE_THRESHOLD == 1024 * 1024

    # 只填新 LFS 目录：路径解析成功，默认阈值 1 MiB 不算显式设置，不要求 cache_dir。
    lfs_only = HubConfig(cache_lfs_dir=tmp_path / 'lfs').resolve(env={})
    assert lfs_only.cache_lfs_dir == tmp_path / 'lfs'
    assert lfs_only.cache_dir is None
    assert lfs_only.cache_size_threshold == DEFAULT_CACHE_SIZE_THRESHOLD

    cfg = HubConfig(cache_dir=tmp_path / 'general').resolve(
        env={
            'INMIND_HUB_CACHE_LFS_DIR': str(tmp_path / 'lfs-env'),
            'INMIND_HUB_CACHE_SIZE_THRESHOLD': '4096',
        }
    )
    assert cfg.cache_dir == tmp_path / 'general'
    assert cfg.cache_lfs_dir == str(tmp_path / 'lfs-env')
    assert cfg.cache_size_threshold == 4096

    cfg = HubConfig(
        cache_dir=tmp_path / 'general',
        cache_lfs_dir=tmp_path / 'explicit-lfs',
        cache_size_threshold=0,
    ).resolve(
        env={
            'INMIND_HUB_CACHE_LFS_DIR': str(tmp_path / 'ignored'),
            'INMIND_HUB_CACHE_SIZE_THRESHOLD': '9999',
        }
    )
    assert cfg.cache_lfs_dir == tmp_path / 'explicit-lfs'
    assert cfg.cache_size_threshold == 0


def test_explicit_nondefault_cache_threshold_requires_cache_dir_and_validation(tmp_path):
    with pytest.raises(ValueError, match='cache_size_threshold.*cache_dir'):
        HubConfig(cache_size_threshold=4096).resolve(env={})
    with pytest.raises(ValueError, match='cache_size_threshold.*cache_dir'):
        HubConfig(cache_lfs_dir=tmp_path / 'lfs').resolve(env={'INMIND_HUB_CACHE_SIZE_THRESHOLD': '4096'})
    for invalid in ('-1', 'abc'):
        with pytest.raises(ValueError, match=r'INMIND_HUB_CACHE_SIZE_THRESHOLD|cache_size_threshold'):
            HubConfig(cache_dir=tmp_path / 'cache').resolve(env={'INMIND_HUB_CACHE_SIZE_THRESHOLD': invalid})
    with pytest.raises(ValueError, match='cache_size_threshold'):
        HubConfig(cache_dir=tmp_path / 'cache', cache_size_threshold=True).resolve(env={})  # type: ignore[arg-type]
