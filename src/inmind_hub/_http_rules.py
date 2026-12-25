"""HTTP 底层语法与安全原语：不包含下载/上传方向策略或业务异常。"""

from __future__ import annotations

import re
from typing import TypeGuard
from urllib.parse import urlsplit

# RFC 9110 token；服务端 action.header 的键必须整体匹配。
HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


def origin(url: str) -> tuple[str, str | None, int]:
    """返回 (scheme, hostname, port)；端口缺省值按 scheme 补齐，供同源比较。"""
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)


def is_safe_http_url(value: object) -> TypeGuard[str]:
    """是否为无内嵌凭证、无 fragment、无控制字符的 http(s) URL。"""
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        valid = (
            not any(ord(char) <= 32 or ord(char) == 127 for char in value)
            and '\\' not in value
            and parsed.scheme in ('http', 'https')
            and parsed.hostname
            and not parsed.username
            and not parsed.password
            and not parsed.fragment
        )
        # 提前拒绝非法端口，避免后续请求异常携带原始签名 URL。
        _ = parsed.port
    except (ValueError, TypeError):
        valid = False
    return bool(valid)


def normalized_action_headers(raw_headers: object, forbidden_headers: frozenset[str]) -> dict[str, str] | None:
    """校验服务端动作头并按小写键返回；结构或字段非法时返回 None。"""
    if not isinstance(raw_headers, dict):
        return None
    out: dict[str, str] = {}
    for key, value in raw_headers.items():
        if (
            not isinstance(key, str)
            or HEADER_NAME_RE.fullmatch(key) is None
            or not isinstance(value, str)
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or key.lower() in forbidden_headers
        ):
            return None
        out[key.lower()] = value
    return out


def media_type(content_type: str | None) -> str:
    """提取小写媒体类型（不含参数）；缺失时返回空串。"""
    return (content_type or '').split(';', 1)[0].strip().lower()


def is_html_media_type(content_type: str | None) -> bool:
    """保持既有宽松判定：媒体类型包含 text/html 即视为 HTML 错误页。"""
    return 'text/html' in media_type(content_type)
