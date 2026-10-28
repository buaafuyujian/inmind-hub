"""gitattributes 子集匹配与 LFS 字面模式生成。"""

from __future__ import annotations

import json
import re
from functools import lru_cache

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
            if body[i : i + 2] == '**':
                i += 2
                if body[i : i + 1] == '/':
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
                cls = body[i + 1 : end]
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


# pattern 可由调用方自定义注入（lfs_patterns），无界 dict 缓存会在长驻进程里
# 无限累积；lru_cache 有界且线程安全，语义与手写缓存一致。
@lru_cache(maxsize=256)
def _compiled(pattern: str) -> tuple[re.Pattern[str], bool]:
    return _pattern_to_regex(pattern)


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
