"""HubConfig：显式参数 > INMIND_HUB_* 环境变量 > 默认值（D7 修订）。

凭证字段（base_url / token）支持环境变量默认值，显式参数优先覆盖；
注意：环境变量对同机其他进程可见，生产环境建议显式传参。
内置 LFS pattern 模板沿用 Label Studio 已确认的 HF ∪ ModelScope 并集清单（D9），
支持追加自定义 pattern；匹配语义为 gitattributes 子集（路径模式不按后缀简化）。
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from enum import Enum
from pathlib import Path

from .gitattributes import is_lfs_path as is_lfs_path
from .gitattributes import literal_lfs_pattern as literal_lfs_pattern
from .gitattributes import matches_pattern as matches_pattern
from .hosts import parse_hosts

# 内置 LFS pattern 模板：HF Hub 默认 .gitattributes 模板 ∪ ModelScope 默认列表，
# 与 Label Studio lfs_client.PATTERNS 保持顺序一致（已确认清单，D9）。
DEFAULT_LFS_PATTERNS: tuple[str, ...] = (
    '*.7z',
    '*.arrow',
    '*.bin',
    '*.bz2',
    '*.ckpt',
    '*.ftz',
    '*.gz',
    '*.h5',
    '*.joblib',
    '*.lfs.*',
    '*.lz4',
    '*.mlmodel',
    '*.model',
    '*.msgpack',
    '*.npy',
    '*.npz',
    '*.onnx',
    '*.ot',
    '*.parquet',
    '*.pb',
    '*.pickle',
    '*.pkl',
    '*.pt',
    '*.pth',
    '*.rar',
    '*.safetensors',
    'saved_model/**/*',
    '*.tar.*',
    '*.tar',
    '*.tflite',
    '*.tgz',
    '*.wasm',
    '*.xz',
    '*.zip',
    '*.zst',
    '*tfevents*',
    # ModelScope 侧媒体类型扩展（音频/图像数据集）
    '*.pcm',
    '*.sam',
    '*.raw',
    '*.aac',
    '*.flac',
    '*.mp3',
    '*.ogg',
    '*.wav',
    '*.bmp',
    '*.gif',
    '*.png',
    '*.tiff',
    '*.jpg',
    '*.jpeg',
    '*.webp',
)

DEFAULT_LFS_USER_AGENT = 'git-lfs/3.7.0 (inmind-hub basic transfer)'
# raw 文件下载经 InMind 网关时按 UA 分流（与 LFS 的 S3 同款网关行为）：
# 伪装成 git 客户端才能被路由到正确的后端，默认保留 git/ 前缀。
DEFAULT_RAW_USER_AGENT = 'git/2.40.0 (inmind-hub)'
DEFAULT_LFS_THRESHOLD = 10 * 1024 * 1024  # 10 MiB，D9 沿用
DEFAULT_CHUNK_SIZE = 262144  # 流式读写块大小（256 KiB）
DEFAULT_MAX_WORKERS = 4  # 文件级并发度
DEFAULT_LFS_UPLOAD_BATCH_SIZE = 50  # 上传方向 LFS Batch 单批对象数
DEFAULT_LFS_DOWNLOAD_BATCH_SIZE = 50  # 下载方向 LFS Batch 单批对象数
DEFAULT_DOWNLOAD_LOCK_TIMEOUT = 60.0  # 等待同目录下载锁的默认秒数
DEFAULT_DOWNLOAD_REPLACE_RETRY_TIMEOUT = 1.0  # 下载最终 os.replace 的总重试预算（秒）
DEFAULT_CACHE_SIZE_THRESHOLD = 1024 * 1024  # 普通文件缓存默认阈值 1 MiB
# 重试默认值的单一来源；retry.RetryPolicy 复用这组私有常量。
_DEFAULT_MAX_RETRIES = 5
_DEFAULT_BACKOFF_BASE = 0.5
_DEFAULT_BACKOFF_CAP = 8.0


class RemoteVerifyLevel(Enum):
    """上传后远端核验深度；默认关闭，True 兼容映射到 METADATA。"""

    OFF = 'off'
    METADATA = 'metadata'
    BLOB_CONTENT = 'blob_content'
    FULL = 'full'

    def __bool__(self) -> bool:
        return self is not RemoteVerifyLevel.OFF


class SingleFileDownloadMode(Enum):
    """单个文件尚未下完时，如何处理它的未完成碎片。

    RESUMABLE 保留可核验进度，供同一次或之后的下载调用继续；ISOLATED 每次调用使用
    独享临时文件，同一次调用内的重试仍继续写它，最终失败或取消后清理，不再跨调用续传。
    """

    RESUMABLE = 'resumable'
    ISOLATED = 'isolated'


_DEFAULTS: dict[str, object] = {
    'max_workers': DEFAULT_MAX_WORKERS,
    'connect_timeout': 10.0,
    'read_timeout': 60.0,
    'download_lock_timeout': DEFAULT_DOWNLOAD_LOCK_TIMEOUT,
    'download_replace_retry_timeout': DEFAULT_DOWNLOAD_REPLACE_RETRY_TIMEOUT,
    'max_retries': _DEFAULT_MAX_RETRIES,
    'backoff_base': _DEFAULT_BACKOFF_BASE,
    'backoff_cap': _DEFAULT_BACKOFF_CAP,
    'chunk_size': DEFAULT_CHUNK_SIZE,
    'lfs_upload_batch_size': DEFAULT_LFS_UPLOAD_BATCH_SIZE,
    'lfs_download_batch_size': DEFAULT_LFS_DOWNLOAD_BATCH_SIZE,
    'lfs_threshold': DEFAULT_LFS_THRESHOLD,
    'lfs_user_agent': DEFAULT_LFS_USER_AGENT,
    'raw_user_agent': DEFAULT_RAW_USER_AGENT,
    # C18：LFS 实体下载重定向行为配置化（上传 PUT 禁跳是 S1 安全不变量，不开关）
    'lfs_follow_redirects': True,
    'max_redirect_hops': 5,
    # 内建脱敏 HTTP 日志 filter（filters.py）：默认关闭，开启后走 logging DEBUG 级
    'http_log': False,
    'verify_remote': RemoteVerifyLevel.OFF,
    'reuse_identical_commit': False,
    'hf_checkpointed_upload_optimization': False,
    'cache_dir': None,
    'cache_lfs_dir': None,
    'cache_size_threshold': DEFAULT_CACHE_SIZE_THRESHOLD,
    'hosts': {},
    'single_file_download_mode': SingleFileDownloadMode.RESUMABLE,
}

_INT_FIELDS = {
    'max_workers',
    'max_retries',
    'chunk_size',
    'lfs_upload_batch_size',
    'lfs_download_batch_size',
    'lfs_threshold',
    'max_redirect_hops',
    'cache_size_threshold',
}
_FLOAT_FIELDS = {
    'connect_timeout',
    'read_timeout',
    'download_lock_timeout',
    'download_replace_retry_timeout',
    'backoff_base',
    'backoff_cap',
}
_BOOL_FIELDS = {'lfs_follow_redirects', 'http_log', 'reuse_identical_commit', 'hf_checkpointed_upload_optimization'}

# 凭证字段也有环境变量默认值（D7 修订）：显式参数 > env > None，空白 env 视为未设置
_ENV_VARS: dict[str, str] = {
    'base_url': 'INMIND_HUB_BASE_URL',
    'token': 'INMIND_HUB_TOKEN',
    'max_workers': 'INMIND_HUB_MAX_WORKERS',
    'connect_timeout': 'INMIND_HUB_CONNECT_TIMEOUT',
    'read_timeout': 'INMIND_HUB_READ_TIMEOUT',
    'download_lock_timeout': 'INMIND_HUB_DOWNLOAD_LOCK_TIMEOUT',
    'download_replace_retry_timeout': 'INMIND_HUB_DOWNLOAD_REPLACE_RETRY_TIMEOUT',
    'max_retries': 'INMIND_HUB_MAX_RETRIES',
    'backoff_base': 'INMIND_HUB_BACKOFF_BASE',
    'backoff_cap': 'INMIND_HUB_BACKOFF_CAP',
    'chunk_size': 'INMIND_HUB_CHUNK_SIZE',
    'lfs_upload_batch_size': 'INMIND_HUB_LFS_UPLOAD_BATCH_SIZE',
    'lfs_download_batch_size': 'INMIND_HUB_LFS_DOWNLOAD_BATCH_SIZE',
    'lfs_threshold': 'INMIND_HUB_LFS_THRESHOLD',
    'lfs_user_agent': 'INMIND_HUB_LFS_USER_AGENT',
    'raw_user_agent': 'INMIND_HUB_RAW_USER_AGENT',
    'lfs_follow_redirects': 'INMIND_HUB_LFS_FOLLOW_REDIRECTS',
    'max_redirect_hops': 'INMIND_HUB_MAX_REDIRECT_HOPS',
    'http_log': 'INMIND_HUB_HTTP_LOG',
    'verify_remote': 'INMIND_HUB_VERIFY_REMOTE',
    'reuse_identical_commit': 'INMIND_HUB_REUSE_IDENTICAL_COMMIT',
    'hf_checkpointed_upload_optimization': 'INMIND_HUB_HF_CHECKPOINTED_UPLOAD_OPTIMIZATION',
    'cache_dir': 'INMIND_HUB_CACHE_DIR',
    'cache_lfs_dir': 'INMIND_HUB_CACHE_LFS_DIR',
    'cache_size_threshold': 'INMIND_HUB_CACHE_SIZE_THRESHOLD',
    'hosts': 'INMIND_HUB_HOSTS',
    'single_file_download_mode': 'INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE',
}

_MIN_VALUES = {
    'max_workers': 1,
    'connect_timeout': 0.001,
    'read_timeout': 0.001,
    'download_lock_timeout': 0.001,
    'download_replace_retry_timeout': 0.0,
    'max_retries': 0,
    'backoff_base': 0.0,
    'backoff_cap': 0.001,
    'chunk_size': 1,
    'lfs_upload_batch_size': 1,
    'lfs_download_batch_size': 1,
    'lfs_threshold': 0,
    'max_redirect_hops': 1,
    'cache_size_threshold': 0,
}
# 上界校验（C18）：重定向跳数防配置笔误造成无限跟随
_MAX_VALUES = {
    'max_redirect_hops': 10,
}
# 不允许空白的字符串字段（UA 为空会让网关路由异常，且 httpx 会退化成默认 UA）
_NONEMPTY_FIELDS = {'lfs_user_agent', 'raw_user_agent'}


@dataclass(frozen=True)
class HubConfig:
    """传输配置。字段为 None 表示"未显式指定"，resolve() 时按优先级填充。

    优先级（D7 修订）：显式参数 > 对应 INMIND_HUB_* 环境变量 > 默认值，
    凭证字段（base_url / token）同样适用，默认值为 None。
    lfs_patterns 为 None 时使用内置模板；给出元组时在内置模板后追加（D9）。
    """

    base_url: str | None = None
    token: str | None = None

    max_workers: int | None = None
    connect_timeout: float | None = None
    read_timeout: float | None = None
    download_lock_timeout: float | None = None  # 只限制等待同目录锁的时间，不限制下载时长
    download_replace_retry_timeout: float | None = None  # 最终 os.replace 的总重试预算（秒）；0 关闭
    max_retries: int | None = None
    backoff_base: float | None = None
    backoff_cap: float | None = None
    chunk_size: int | None = None
    lfs_upload_batch_size: int | None = None
    lfs_download_batch_size: int | None = None
    lfs_threshold: int | None = None
    lfs_user_agent: str | None = None
    raw_user_agent: str | None = None  # raw 下载请求 UA（网关分流，S3 同款）
    lfs_follow_redirects: bool | None = None  # C18：None=默认跟随
    max_redirect_hops: int | None = None  # C18：None=默认 5 跳
    http_log: bool | None = None  # 内建脱敏 HTTP 日志 filter，None=默认关闭
    verify_remote: bool | RemoteVerifyLevel | None = None  # None=默认 OFF；True 兼容映射 METADATA
    reuse_identical_commit: bool | None = None  # 最终树与目标 HEAD 相同时复用已有提交，None=默认关闭
    # 借鉴 Hugging Face 流的可选优化：内置提交器按批上传并提交到目标分支；默认关闭，自定义提交器回退原路径。
    hf_checkpointed_upload_optimization: bool | None = None
    cache_dir: str | Path | None = None  # 共享缓存根：普通大文件目录；也是 LFS 目录兼容回退
    cache_lfs_dir: str | Path | None = None  # 可选显式 LFS 缓存目录；None 时回退 cache_dir
    cache_size_threshold: int | None = None  # 普通文件缓存阈值（严格大于），None 解析为默认 1 MiB
    hosts: Mapping[str, str] | None = None  # 域名 -> 内网 IP；命中后不查询、不回退系统 DNS

    lfs_patterns: tuple[str, ...] | None = None
    single_file_download_mode: SingleFileDownloadMode | None = None  # None=默认 RESUMABLE

    @property
    def effective_lfs_patterns(self) -> tuple[str, ...]:
        if self.lfs_patterns is None:
            return DEFAULT_LFS_PATTERNS
        return DEFAULT_LFS_PATTERNS + tuple(self.lfs_patterns)

    def resolve(self, env: Mapping[str, str] | None = None) -> HubConfig:
        """按 显式参数 > 环境变量 > 默认值 填充全部字段，并做范围校验。

        环境变量为空白字符串时视为未设置；数值字段做下界校验。
        """
        env = os.environ if env is None else env
        updates: dict[str, object] = {}
        cache_threshold_explicit = False
        for f in fields(self):
            name = f.name
            if name == 'lfs_patterns':
                continue
            value = getattr(self, name)
            if value is None:
                raw = env.get(_ENV_VARS[name])
                if raw is not None and raw.strip():
                    value = _parse_env(_ENV_VARS[name], raw, name)
            if name == 'cache_size_threshold' and value is not None and value != DEFAULT_CACHE_SIZE_THRESHOLD:
                cache_threshold_explicit = True
            if value is None:
                value = _DEFAULTS.get(name)
            if name == 'verify_remote':
                value = _normalize_remote_verify(value)
            elif name == 'single_file_download_mode':
                value = _normalize_single_file_download_mode(value)
            if value is not None and (name in _MIN_VALUES or name in _NONEMPTY_FIELDS):
                _validate(name, value)
            if name == 'hosts':
                value = parse_hosts(value)
            updates[name] = value
        if cache_threshold_explicit and not updates.get('cache_dir'):
            raise ValueError('显式设置 cache_size_threshold 时必须同时配置 cache_dir')
        # updates 的键取自 dataclass fields、值经 _parse_env/_DEFAULTS 按字段类型产出，
        # mypy 无法对 **kwargs 做逐字段类型校验，此处以 ignore 声明该不变量。
        return replace(self, **updates)  # type: ignore[arg-type]


def _parse_env(var: str, raw: str, name: str) -> object:
    text = raw.strip()
    try:
        if name == 'verify_remote':
            lowered = text.lower()
            if lowered in ('1', 'true', 'yes', 'on'):
                return RemoteVerifyLevel.METADATA
            if lowered in ('0', 'false', 'no'):
                return RemoteVerifyLevel.OFF
            try:
                return RemoteVerifyLevel(lowered)
            except ValueError:
                raise ValueError(f'{var} 的值无效: {raw!r}') from None
        if name == 'single_file_download_mode':
            try:
                return SingleFileDownloadMode(text.lower())
            except ValueError:
                raise ValueError(f'{var} 的值无效: {raw!r}') from None
        if name in _INT_FIELDS:
            return int(text)
        if name in _FLOAT_FIELDS:
            return float(text)
        if name in _BOOL_FIELDS:
            # 与常见运维习惯对齐的宽松布尔写法；其余一律报错而不是猜。
            lowered = text.lower()
            if lowered in ('1', 'true', 'yes', 'on'):
                return True
            if lowered in ('0', 'false', 'no', 'off'):
                return False
            raise ValueError(f'{var} 的值无效: {raw!r}')
        return text
    except ValueError:
        raise ValueError(f'{var} 的值无效: {raw!r}') from None


def _normalize_remote_verify(value: object) -> RemoteVerifyLevel:
    if isinstance(value, RemoteVerifyLevel):
        return value
    if type(value) is bool:
        return RemoteVerifyLevel.METADATA if value else RemoteVerifyLevel.OFF
    raise ValueError('verify_remote 必须是布尔值或 RemoteVerifyLevel')


def _normalize_single_file_download_mode(value: object) -> SingleFileDownloadMode:
    if isinstance(value, SingleFileDownloadMode):
        return value
    raise ValueError('single_file_download_mode 必须是 SingleFileDownloadMode')


def _validate(name: str, value: object) -> None:
    # dataclass 注解不做运行时类型校验；在配置边界拒绝 bool、字符串和非有限浮点数。
    if name in _INT_FIELDS and type(value) is not int:
        raise ValueError(f'{name} 必须是整数，当前值: {value!r}')
    if name in _FLOAT_FIELDS and (
        isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
    ):
        raise ValueError(f'{name} 必须是有限数值，当前值: {value!r}')
    # 数值上下界（仅 _MIN_VALUES 登记的字段）
    if name in _MIN_VALUES:
        minimum = _MIN_VALUES[name]
        if isinstance(value, (int, float)) and value < minimum:
            raise ValueError(f'{name} 不能小于 {minimum}，当前值: {value!r}')
        maximum = _MAX_VALUES.get(name)
        if maximum is not None and isinstance(value, (int, float)) and value > maximum:
            raise ValueError(f'{name} 不能大于 {maximum}，当前值: {value!r}')
    # 非空白字符串（UA 类字段；空串会让网关路由异常）
    if name in _NONEMPTY_FIELDS and not str(value).strip():
        raise ValueError(f'{name} 不能为空')
