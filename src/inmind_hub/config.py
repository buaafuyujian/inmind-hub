"""HubConfig：显式参数 > INMIND_HUB_* 环境变量 > 默认值（D7 修订）。

凭证字段（base_url / token）支持环境变量默认值，显式参数优先覆盖；
注意：环境变量对同机其他进程可见，生产环境建议显式传参。
内置 LFS pattern 模板沿用 Label Studio 已确认的 HF ∪ ModelScope 并集清单（D9），
支持追加自定义 pattern；匹配语义为 gitattributes 子集（路径模式不按后缀简化）。
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace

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
DEFAULT_LFS_BATCH_SIZE = 50  # LFS Batch 协议单批对象数

_DEFAULTS: dict[str, object] = {
    'max_workers': DEFAULT_MAX_WORKERS,
    'connect_timeout': 10.0,
    'read_timeout': 60.0,
    'max_retries': 5,
    'backoff_base': 0.5,
    'backoff_cap': 8.0,
    'chunk_size': DEFAULT_CHUNK_SIZE,
    'lfs_batch_size': DEFAULT_LFS_BATCH_SIZE,
    'lfs_threshold': DEFAULT_LFS_THRESHOLD,
    'lfs_user_agent': DEFAULT_LFS_USER_AGENT,
    'raw_user_agent': DEFAULT_RAW_USER_AGENT,
    # C18：LFS 实体下载重定向行为配置化（上传 PUT 禁跳是 S1 安全不变量，不开关）
    'lfs_follow_redirects': True,
    'max_redirect_hops': 5,
    # 内建脱敏 HTTP 日志 filter（filters.py）：默认关闭，开启后走 logging DEBUG 级
    'http_log': False,
}

_INT_FIELDS = {'max_workers', 'max_retries', 'chunk_size', 'lfs_batch_size', 'lfs_threshold',
               'max_redirect_hops'}
_FLOAT_FIELDS = {'connect_timeout', 'read_timeout', 'backoff_base', 'backoff_cap'}
_BOOL_FIELDS = {'lfs_follow_redirects', 'http_log'}

# 凭证字段也有环境变量默认值（D7 修订）：显式参数 > env > None，空白 env 视为未设置
_ENV_VARS: dict[str, str] = {
    'base_url': 'INMIND_HUB_BASE_URL',
    'token': 'INMIND_HUB_TOKEN',
    'max_workers': 'INMIND_HUB_MAX_WORKERS',
    'connect_timeout': 'INMIND_HUB_CONNECT_TIMEOUT',
    'read_timeout': 'INMIND_HUB_READ_TIMEOUT',
    'max_retries': 'INMIND_HUB_MAX_RETRIES',
    'backoff_base': 'INMIND_HUB_BACKOFF_BASE',
    'backoff_cap': 'INMIND_HUB_BACKOFF_CAP',
    'chunk_size': 'INMIND_HUB_CHUNK_SIZE',
    'lfs_batch_size': 'INMIND_HUB_LFS_BATCH_SIZE',
    'lfs_threshold': 'INMIND_HUB_LFS_THRESHOLD',
    'lfs_user_agent': 'INMIND_HUB_LFS_USER_AGENT',
    'raw_user_agent': 'INMIND_HUB_RAW_USER_AGENT',
    'lfs_follow_redirects': 'INMIND_HUB_LFS_FOLLOW_REDIRECTS',
    'max_redirect_hops': 'INMIND_HUB_MAX_REDIRECT_HOPS',
    'http_log': 'INMIND_HUB_HTTP_LOG',
}

_MIN_VALUES = {
    'max_workers': 1,
    'connect_timeout': 0.001,
    'read_timeout': 0.001,
    'max_retries': 0,
    'backoff_base': 0.0,
    'backoff_cap': 0.001,
    'chunk_size': 1,
    'lfs_batch_size': 1,
    'lfs_threshold': 0,
    'max_redirect_hops': 1,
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
    max_retries: int | None = None
    backoff_base: float | None = None
    backoff_cap: float | None = None
    chunk_size: int | None = None
    lfs_batch_size: int | None = None
    lfs_threshold: int | None = None
    lfs_user_agent: str | None = None
    raw_user_agent: str | None = None  # raw 下载请求 UA（网关分流，S3 同款）
    lfs_follow_redirects: bool | None = None  # C18：None=默认跟随
    max_redirect_hops: int | None = None  # C18：None=默认 5 跳
    http_log: bool | None = None  # 内建脱敏 HTTP 日志 filter，None=默认关闭

    lfs_patterns: tuple[str, ...] | None = None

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
        for f in fields(self):
            name = f.name
            if name == 'lfs_patterns':
                continue
            value = getattr(self, name)
            if value is None:
                raw = env.get(_ENV_VARS[name])
                if raw is not None and raw.strip():
                    value = _parse_env(_ENV_VARS[name], raw, name)
            if value is None:
                value = _DEFAULTS.get(name)
            if value is not None and (name in _MIN_VALUES or name in _NONEMPTY_FIELDS):
                _validate(name, value)
            updates[name] = value
        # updates 的键取自 dataclass fields、值经 _parse_env/_DEFAULTS 按字段类型产出，
        # mypy 无法对 **kwargs 做逐字段类型校验，此处以 ignore 声明该不变量。
        return replace(self, **updates)  # type: ignore[arg-type]


def _parse_env(var: str, raw: str, name: str) -> object:
    text = raw.strip()
    try:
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


def _validate(name: str, value: object) -> None:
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


# ---------------------------------------------------------------------------
# LFS pattern 匹配（gitattributes 子集，大小写敏感）
#
# 语义（与 .gitattributes/.gitignore 一致的部分）：
# - 不含 '/' 的 pattern 匹配任意深度的文件名（basename 匹配）；
# - 含 '/' 或以 '/' 开头的 pattern 按仓库相对路径整串匹配（'/' 开头锚定根目录）；
# - '*' 不跨目录，'**' 跨目录，'?' 匹配单个非 '/' 字符；
# - '\x' 转义 glob 元字符（用于阈值兜底生成的字面量路径）；
# - 整体被双引号包裹的 pattern 先按 C 风格引号解析再匹配（git 对含
#   空白/'#'/'"' 的 pattern 的规定写法，阈值兜底字面模式同款）；
# - 不支持 '!' 否定；字符类仅支持 [abc] / [!abc] / [a-z]。
# ---------------------------------------------------------------------------


def _unquote_c_style(pattern: str) -> str:
    """剥掉整体包裹的 C 风格双引号（git 对含空白/'#'/'"' 的 pattern 的规定写法）。

    git 解析 .gitattributes 行时先对带引号的 pattern 做 C 风格反转义再匹配，
    这里对齐同一语义：json.loads 覆盖生成侧（json.dumps）产出的全部转义
    形式；解析失败或结果不是字符串则原样返回（引号按字面字符处理，确定性）。
    """
    if len(pattern) >= 2 and pattern[0] == '"' and pattern[-1] == '"':
        try:
            value = json.loads(pattern)
        except ValueError:
            return pattern
        if isinstance(value, str):
            return value
    return pattern


def _pattern_to_regex(pattern: str) -> tuple[re.Pattern[str], bool]:
    """返回 (编译后的正则, 是否按 basename 匹配)。"""
    pattern = _unquote_c_style(pattern)
    anchored = pattern.startswith('/')
    body = pattern[1:] if anchored else pattern
    basename_mode = not anchored and '/' not in body

    out: list[str] = []
    i = 0
    n = len(body)
    while i < n:
        c = body[i]
        if c == '\\' and i + 1 < n:
            out.append(re.escape(body[i + 1]))
            i += 2
            continue
        if c == '*':
            if body[i:i + 2] == '**':
                i += 2
                if body[i:i + 1] == '/':
                    i += 1
                    out.append('(?:.*/)?')  # '**/' 允许匹配零层目录
                else:
                    out.append('.*')
            else:
                out.append('.*' if basename_mode else '[^/]*')
                i += 1
            continue
        if c == '?':
            out.append('.' if basename_mode else '[^/]')
            i += 1
            continue
        if c == '[':
            end = body.find(']', i + 1)
            if end > i + 1:
                cls = body[i + 1:end]
                if cls.startswith('!'):
                    cls = '^' + cls[1:]
                out.append('[' + cls + ']')
                i = end + 1
                continue
        out.append(re.escape(c))
        i += 1

    return re.compile(''.join(out)), basename_mode


def _strip_prefix(path: str) -> str:
    normalized = path.replace('\\', '/')
    if normalized.startswith('./'):
        normalized = normalized[2:]
    return normalized


_COMPILED_CACHE: dict[str, tuple[re.Pattern[str], bool]] = {}


def _compiled(pattern: str) -> tuple[re.Pattern[str], bool]:
    hit = _COMPILED_CACHE.get(pattern)
    if hit is None:
        hit = _pattern_to_regex(pattern)
        _COMPILED_CACHE[pattern] = hit
    return hit


def matches_pattern(path: str, pattern: str) -> bool:
    """单条 gitattributes 子集语义匹配，大小写敏感。path 为仓库相对路径。"""
    normalized = _strip_prefix(path)
    regex, basename_mode = _compiled(pattern)
    target = normalized.rsplit('/', 1)[-1] if basename_mode else normalized
    return regex.fullmatch(target) is not None


def is_lfs_path(path: str, patterns: tuple[str, ...]) -> bool:
    """path 是否命中任一 LFS pattern（判定仅依据路径，与文件大小阈值无关）。"""
    return any(matches_pattern(path, p) for p in patterns)


def literal_lfs_pattern(path: str) -> str:
    """为阈值兜底命中的文件生成根锚定字面 LFS pattern（Label Studio 同款）。

    生成规则（保证自家匹配器与真实 git 解释一致）：
    - '/' 前缀锚定仓库根，避免 basename 语义误伤其他目录的同名文件；
    - glob 元字符（\\ * ? [ ]）逐个反斜杠转义，保证"字面匹配该路径"；
    - 整体用 C 风格双引号包裹（json.dumps 兼容子集）：空白会把 git 的
      pattern 行在属性串处截断，引号包裹是 git 规定的安全写法。
    """
    escaped = re.sub(r'([\\*?\[\]])', r'\\\1', path)
    return json.dumps('/' + escaped, ensure_ascii=False)
