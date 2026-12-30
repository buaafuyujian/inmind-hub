"""上传构树前的 Git 属性覆盖规划（仅 AUTO，纯 Python）。

管理器只回答并修复一个问题：本次实际写成 LFS pointer 或普通 blob 的文件，
在最终提交树中生效的 ``filter/diff/merge/text`` 是否与实际存储形态一致。
pointer 必须同时具有合法指针形状与编排层本次判定的 LFS 路径身份。

边界：

- 只修改最终树里已经存在的 ``.gitattributes``，不创建新的目录级属性文件；
- 不读工作区外文件，不调用系统 Git，只复用顶层 gitattributes 的路径匹配与
  字面规则转义；
- 无法可靠解释的旧规则按“可能生效”处理，只触发末尾精确覆盖，不参与删除；
- 只整理被编辑文件中能明确识别为同一目标文件的直接受管属性 token。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..errors import GitCommitFailed
from ..gitattributes import is_lfs_path, literal_lfs_pattern, matches_pattern
from ..lfs import LfsInvalidPointer, parse_pointer
from .base import CommitRequest, GitattributesPolicy, RemoteTreeEntry

TreeEntry = tuple[str, bytes | Path, int]
AttributeValue = bool | bytes | None

_MANAGED = (b'filter', b'diff', b'merge', b'text')
_MANAGED_SET = frozenset(_MANAGED)
_POINTER_ATTRS = b'filter=lfs diff=lfs merge=lfs -text'
_PLAIN_ATTRS = b'-filter -diff -merge -text'
_REGULAR_MODES = frozenset((0o100644, 0o100755))

_C_ESCAPES = {
    ord('a'): 7,
    ord('b'): 8,
    ord('t'): 9,
    ord('n'): 10,
    ord('v'): 11,
    ord('f'): 12,
    ord('r'): 13,
    ord('"'): 34,
    ord('\\'): 92,
}


@dataclass(frozen=True)
class _AttributeToken:
    raw: bytes
    name: bytes
    value: AttributeValue


@dataclass(frozen=True)
class _Line:
    raw: bytes
    ending: bytes
    pattern_token: bytes
    attr_tokens: tuple[bytes, ...]
    parsed_tokens: tuple[_AttributeToken | None, ...]

    @property
    def is_macro(self) -> bool:
        return self.pattern_token.startswith(b'[attr]') and len(self.pattern_token) > len(b'[attr]')

    @property
    def is_malformed(self) -> bool:
        return any(token is None for token in self.parsed_tokens)

    @property
    def valid_tokens(self) -> tuple[_AttributeToken, ...]:
        return tuple(token for token in self.parsed_tokens if token is not None)


@dataclass(frozen=True)
class _EffectiveAttributes:
    values: dict[bytes, AttributeValue]
    uncertain: bool


def _is_attribute_file(path: str) -> bool:
    return path == '.gitattributes' or path.endswith('/.gitattributes')


def _is_pointer_blob(content: bytes | Path) -> bool:
    """识别 pointer 形状；调用方还须核对路径是否命中本次 LFS pattern。"""
    if not isinstance(content, bytes):
        return False
    try:
        return parse_pointer(content) is not None
    except LfsInvalidPointer:
        return False


def _split_lines(content: bytes) -> list[tuple[bytes, bytes]]:
    """按 LF 切行并保留原始字节；空内容没有行。"""
    lines: list[tuple[bytes, bytes]] = []
    start = 0
    while start < len(content):
        newline = content.find(b'\n', start)
        if newline < 0:
            lines.append((content[start:], b''))
            break
        raw = content[start : newline + 1]
        if raw.endswith(b'\r\n'):
            lines.append((raw, b'\r\n'))
        else:
            lines.append((raw, b'\n'))
        start = newline + 1
    return lines


def _split_line_tokens(body: bytes) -> tuple[bytes, ...] | None:
    """按 Git 属性行取出 pattern 与属性 token；只处理引号/反斜杠边界。"""
    tokens: list[bytes] = []
    index = 0
    size = len(body)
    while index < size:
        while index < size and body[index] in b' \t':
            index += 1
        if index >= size:
            break
        start = index
        if body[index] == ord('"'):
            index += 1
            closed = False
            while index < size:
                byte = body[index]
                if byte == ord('\\'):
                    index += 2
                    continue
                index += 1
                if byte == ord('"'):
                    closed = True
                    break
            if not closed or index > size or (index < size and body[index] not in b' \t'):
                return None
        else:
            while index < size and body[index] not in b' \t':
                if body[index] == ord('\\') and index + 1 < size:
                    index += 2
                else:
                    index += 1
        tokens.append(body[start:index])
    return tuple(tokens)


def _parse_attribute_token(token: bytes) -> _AttributeToken | None:
    if not token:
        return None
    prefix = token[0]
    if prefix in (ord('-'), ord('!')):
        if len(token) == 1 or b'=' in token:
            return None
        return _AttributeToken(token, token[1:], False if prefix == ord('-') else None)
    name, separator, value = token.partition(b'=')
    if not name:
        return None
    return _AttributeToken(token, name, value if separator else True)


def _parse_line(raw_with_ending: bytes) -> _Line | None:
    if raw_with_ending.endswith(b'\r\n'):
        body, ending = raw_with_ending[:-2], b'\r\n'
    elif raw_with_ending.endswith(b'\n'):
        body, ending = raw_with_ending[:-1], b'\n'
    else:
        body, ending = raw_with_ending, b''
    body = body.strip(b' \t')
    if not body or body.startswith(b'#'):
        return None
    tokens = _split_line_tokens(body)
    if not tokens:
        return None
    return _Line(
        raw=raw_with_ending,
        ending=ending,
        pattern_token=tokens[0],
        attr_tokens=tokens[1:],
        parsed_tokens=tuple(_parse_attribute_token(token) for token in tokens[1:]),
    )


def _c_unquote(token: bytes) -> str | None:
    """解码 Git 双引号路径（含八进制字节转义）。"""
    if len(token) < 2 or token[0] != ord('"') or token[-1] != ord('"'):
        return None
    inner = token[1:-1]
    decoded = bytearray()
    index = 0
    while index < len(inner):
        byte = inner[index]
        if byte != ord('\\'):
            decoded.append(byte)
            index += 1
            continue
        index += 1
        if index >= len(inner):
            return None
        escaped = inner[index]
        if escaped in b'01234567':
            end = index + 1
            while end < len(inner) and end < index + 3 and inner[end] in b'01234567':
                end += 1
            decoded.append(int(inner[index:end], 8))
            index = end
            continue
        mapped = _C_ESCAPES.get(escaped)
        if mapped is None:
            return None
        decoded.append(mapped)
        index += 1
    try:
        return decoded.decode('utf-8')
    except UnicodeDecodeError:
        return None


def _decode_pattern(token: bytes) -> str | None:
    try:
        text = token.decode('utf-8')
    except UnicodeDecodeError:
        return None
    if not text.startswith('"'):
        return text
    # A 自己生成的规则是 JSON 字符串；先按其解码，失败再按 Git C 引号处理。
    try:
        value = json.loads(text)
    except ValueError:
        return _c_unquote(token)
    return value if isinstance(value, str) else None


def _match_pattern(pattern: str | None, relative_path: str) -> bool | None:
    if pattern is None:
        return None
    normalized = _normalize_unusual_double_stars(pattern)
    try:
        return matches_pattern(relative_path, normalized)
    except re.error:
        return None


def _normalize_unusual_double_stars(pattern: str) -> str:
    """Git 只把完整路径分量 ``**`` 当跨目录通配；其余连续星号等价普通 ``*``。"""
    normalized: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == '\\':
            normalized.append(pattern[index : index + 2])
            index += 2
            continue
        if char != '*':
            normalized.append(char)
            index += 1
            continue
        start = index
        while index < len(pattern) and pattern[index] == '*':
            index += 1
        run = pattern[start:index]
        before_boundary = start == 0 or pattern[start - 1] == '/'
        after_boundary = index == len(pattern) or pattern[index] == '/'
        whole_pattern = start == 0 and index == len(pattern)
        special = len(run) == 2 and before_boundary and after_boundary and not whole_pattern
        normalized.append(run if special else '*')
    return ''.join(normalized)


def _builtin_macros() -> dict[bytes, tuple[_AttributeToken, ...]]:
    return {
        b'binary': (
            _AttributeToken(b'-diff', b'diff', False),
            _AttributeToken(b'-merge', b'merge', False),
            _AttributeToken(b'-text', b'text', False),
        )
    }


def _collect_macros(root_content: bytes) -> dict[bytes, tuple[_AttributeToken, ...]]:
    """自定义宏只从顶层根文件读取；无效定义忽略，内置 binary 仍可用。"""
    macros = _builtin_macros()
    for raw, _ending in _split_lines(root_content):
        line = _parse_line(raw)
        if line is None or not line.is_macro:
            continue
        name = line.pattern_token[len(b'[attr]') :]
        if line.is_malformed or any(token.value is None for token in line.valid_tokens):
            continue
        macros[name] = line.valid_tokens
    return macros


def _apply_tokens(
    effective: dict[bytes, AttributeValue],
    tokens: Iterable[_AttributeToken],
    macros: dict[bytes, tuple[_AttributeToken, ...]],
    seen: frozenset[bytes] = frozenset(),
) -> None:
    for token in tokens:
        if token.name in _MANAGED_SET:
            if token.value is None:
                effective.pop(token.name, None)
            else:
                effective[token.name] = token.value
        elif token.value is True and token.name in macros and token.name not in seen:
            _apply_tokens(effective, macros[token.name], macros, seen | {token.name})


def _touches_managed(
    line: _Line,
    macros: dict[bytes, tuple[_AttributeToken, ...]],
    seen: frozenset[bytes] = frozenset(),
) -> bool:
    if line.is_malformed:
        return True
    for token in line.valid_tokens:
        if token.name in _MANAGED_SET:
            return True
        if token.value is True and token.name in macros and token.name not in seen:
            if _tokens_touch_managed(macros[token.name], macros, seen | {token.name}):
                return True
    return False


def _tokens_touch_managed(
    tokens: Iterable[_AttributeToken],
    macros: dict[bytes, tuple[_AttributeToken, ...]],
    seen: frozenset[bytes] = frozenset(),
) -> bool:
    for token in tokens:
        if token.name in _MANAGED_SET:
            return True
        if token.value is True and token.name in macros and token.name not in seen:
            if _tokens_touch_managed(macros[token.name], macros, seen | {token.name}):
                return True
    return False


def _evaluate(
    target_path: str,
    sources: Sequence[tuple[str, bytes]],
    macros: dict[bytes, tuple[_AttributeToken, ...]],
) -> _EffectiveAttributes:
    """按根到最深目录的顺序计算四项最终值；不确定规则按可能生效处理。"""
    effective: dict[bytes, AttributeValue] = {}
    uncertain = False
    for directory, content in sources:
        relative = target_path[len(directory) + 1 :] if directory else target_path
        for raw, _ending in _split_lines(content):
            line = _parse_line(raw)
            if line is None or line.is_macro:
                continue
            matched = _match_pattern(_decode_pattern(line.pattern_token), relative)
            if matched is False:
                continue
            touches = _touches_managed(line, macros)
            if matched is None:
                uncertain = uncertain or touches
                continue
            _apply_tokens(effective, line.valid_tokens, macros)
            uncertain = uncertain or (line.is_malformed and touches)
    return _EffectiveAttributes(effective, uncertain)


def _pointer_is_declared(effective: _EffectiveAttributes) -> bool:
    if effective.uncertain:
        return False
    values = effective.values
    return (
        values.get(b'filter') == b'lfs'
        and values.get(b'diff') == b'lfs'
        and values.get(b'merge') == b'lfs'
        and values.get(b'text') is False
    )


def _plain_is_affected(effective: _EffectiveAttributes) -> bool:
    if effective.uncertain:
        return True
    values = effective.values
    # 无声明无需覆盖，四项全部显式 unset 已是规范终态；只写部分 unset 仍需补齐。
    return bool(values) and not _plain_is_fully_unset(effective)


def _plain_is_fully_unset(effective: _EffectiveAttributes) -> bool:
    return (
        not effective.uncertain
        and len(effective.values) == len(_MANAGED)
        and all(value is False for value in effective.values.values())
    )


def _literal_pattern_value(pattern: str) -> str | None:
    """只接受恰好匹配一个相对路径的字面模式；含未转义通配符则返回 None。"""
    literal: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == '\\':
            if index + 1 >= len(pattern):
                return None
            literal.append(pattern[index + 1])
            index += 2
            continue
        if char in '*?[]':
            return None
        literal.append(char)
        index += 1
    return ''.join(literal)


def _is_exact_target(pattern: str | None, relative_path: str) -> bool:
    if pattern is None:
        return False
    anchored = pattern.startswith('/')
    literal = _literal_pattern_value(pattern[1:] if anchored else pattern)
    if literal is None:
        return False
    if anchored:
        return literal == relative_path
    return '/' in relative_path and literal == relative_path


def _strip_exact_managed_rules(content: bytes, relative_paths: Collection[str]) -> bytes:
    """删除同文件精确规则里的直接受管 token；仅剩受管项时整行移除。"""
    kept_lines: list[bytes] = []
    for raw, ending in _split_lines(content):
        line = _parse_line(raw)
        pattern = _decode_pattern(line.pattern_token) if line is not None else None
        if (
            line is None
            or line.is_macro
            or not any(_is_exact_target(pattern, relative_path) for relative_path in relative_paths)
        ):
            kept_lines.append(raw)
            continue
        remaining: list[bytes] = []
        removed = False
        for raw_token, token in zip(line.attr_tokens, line.parsed_tokens, strict=True):
            if token is not None and token.name in _MANAGED_SET:
                removed = True
                continue
            remaining.append(raw_token)
        if not removed:
            kept_lines.append(raw)
        elif remaining:
            kept_lines.append(line.pattern_token + b' ' + b' '.join(remaining) + ending)
    return b''.join(kept_lines)


def _append_rules(content: bytes, rules: Sequence[tuple[str, bool]]) -> bytes:
    if not rules:
        return content
    rendered = [
        literal_lfs_pattern(relative_path).encode('utf-8') + b' ' + (_POINTER_ATTRS if pointer else _PLAIN_ATTRS)
        for relative_path, pointer in rules
    ]
    if content and not content.endswith(b'\n'):
        content += b'\n'
    return content + b''.join(rule + b'\n' for rule in rendered)


def _ancestor_attribute_paths(target_path: str) -> list[str]:
    directories = ['']
    parts = target_path.split('/')[:-1]
    for index in range(1, len(parts) + 1):
        directories.append('/'.join(parts[:index]))
    return [f'{directory}/.gitattributes' if directory else '.gitattributes' for directory in directories]


def _relative_to_directory(target_path: str, attribute_path: str) -> str:
    directory = attribute_path.rpartition('/')[0]
    return target_path[len(directory) + 1 :] if directory else target_path


def _read_content(content: bytes | Path) -> bytes:
    return content.read_bytes() if isinstance(content, Path) else content


def apply_auto_gitattributes(
    request: CommitRequest,
    files: Sequence[TreeEntry],
    *,
    lfs_patterns: tuple[str, ...],
    base_entries: Sequence[RemoteTreeEntry] = (),
    read_base_file: Callable[[str], bytes | None] | None = None,
) -> tuple[TreeEntry, ...]:
    """仅对 AUTO 校正本次非属性 payload 的最终四项属性，返回新构树清单。

    ``files`` 必须已包含 AUTO 生成的最终根 ``.gitattributes``；``base_entries``
    仅传入 overlay 保留的基础树叶子。``read_base_file`` 只读取其中已经存在的
    属性文件，用于保留旧行并判定继承值。``lfs_patterns`` 是编排层本次判定
    LFS 所用的有效 pattern（内置/自定义 + 阈值字面模式）；只有合法 pointer
    bytes 且路径确属该集合才按 pointer 处理，普通 bytes 不按内容嗅探。
    """
    if request.policy is not GitattributesPolicy.AUTO:
        return tuple(files)
    final_entries: dict[str, tuple[bytes | Path, int]] = {path: (content, mode) for path, content, mode in files}
    root_entry = final_entries.get('.gitattributes')
    if root_entry is None:
        return tuple(files)
    root_content = _read_content(root_entry[0])
    macros = _collect_macros(root_content)
    base_modes = {
        entry.path: entry.mode
        for entry in base_entries
        if _is_attribute_file(entry.path) and entry.mode in _REGULAR_MODES
    }
    final_attributes: dict[str, bytes] = {
        '.gitattributes': root_content,
        **{
            path: _read_content(content)
            for path, (content, _mode) in final_entries.items()
            if path != '.gitattributes' and _is_attribute_file(path)
        },
    }
    remote_cache: dict[str, bytes] = {}
    edits: dict[str, list[tuple[str, bool, bool]]] = {}

    def original_attribute(path: str) -> bytes:
        if path in final_attributes:
            return final_attributes[path]
        if path in base_modes:
            if path in remote_cache:
                return remote_cache[path]
            if read_base_file is None:
                raise GitCommitFailed
            content = read_base_file(path)
            if content is None:
                raise GitCommitFailed
            remote_cache[path] = content
            return content
        return b''

    payloads = sorted(
        (path, _is_pointer_blob(content) and is_lfs_path(path, lfs_patterns))
        for path, content, _mode in files
        if not _is_attribute_file(path)
    )
    for target_path, pointer in payloads:
        chain = _ancestor_attribute_paths(target_path)
        existing = [
            path for path in chain if path == '.gitattributes' or path in final_attributes or path in base_modes
        ]
        selected = existing[-1]
        relative = _relative_to_directory(target_path, selected)
        original_selected = original_attribute(selected)
        cleaned = _strip_exact_managed_rules(original_selected, (relative,))
        cleaned_changed = cleaned != original_selected
        sources = [
            (
                path.rpartition('/')[0],
                cleaned if path == selected else original_attribute(path),
            )
            for path in existing
        ]
        effective = _evaluate(target_path, sources, macros)
        if pointer:
            needs_rule = not _pointer_is_declared(effective)
        else:
            needs_rule = _plain_is_affected(effective) or (cleaned_changed and not _plain_is_fully_unset(effective))
        edits.setdefault(selected, []).append((relative, pointer, needs_rule))

    # 每个目标的旧规则整理与新规则只在该目标评估时生效；最后按属性文件一次
    # 合并并连接，避免同一目录大量文件反复重写持续增长的属性内容。
    updates: dict[str, bytes] = {}
    for path, changes in edits.items():
        original = original_attribute(path)
        cleaned = _strip_exact_managed_rules(original, {relative for relative, _pointer, _needs in changes})
        rules = [(relative, pointer) for relative, pointer, need in changes if need]
        updated = _append_rules(cleaned, rules)
        if updated != original:
            updates[path] = updated
    result: list[TreeEntry] = []
    seen: set[str] = set()
    for path, content, mode in files:
        if path in updates and updates[path] != original_attribute(path):
            result.append((path, updates[path], mode))
        else:
            result.append((path, content, mode))
        seen.add(path)
    for path in sorted(updates):
        if path not in seen and updates[path] != original_attribute(path):
            result.append((path, updates[path], base_modes[path]))
    return tuple(result)
