"""逐跳安全规则：URL 与请求头校验（纯函数，无副作用）。

这里集中所有"信任边界"判断：凡是从服务端响应里取出来的 URL 和请求头
（LFS Batch 返回的 href、action.header、重定向 Location），在进入传输层
之前必须先经过本模块校验。规则与 Label Studio downloader.py 保持一致。

设计要点：
- 全部为纯函数，便于契约测试直接覆盖，也避免校验逻辑散落在传输循环里。
- 校验失败统一抛 ``LfsInvalidResponse``，异常只带仓库相对路径，
  不带原始 URL（可能含签名查询串）或原始头值。
"""

from __future__ import annotations

from .._http_rules import HEADER_NAME_RE as HEADER_NAME_RE
from .._http_rules import is_safe_http_url, normalized_action_headers
from .._http_rules import origin as origin
from ..errors import LfsInvalidResponse

# LFS 实体下载允许跟随的重定向状态码（与官方 git-lfs basic transfer 一致）。
REDIRECT_STATUSES = (301, 302, 303, 307, 308)
# 重定向链最多允许的总跳数；第 5 跳仍返回 3xx 即视为无限循环/恶意链。
MAX_REDIRECT_HOPS = 5

# action 头不允许覆盖逐跳连接语义，也不能借 SDK 向外转发 Cookie。
FORBIDDEN_ACTION_HEADERS = frozenset({'host', 'cookie', 'proxy-authorization', 'connection', 'transfer-encoding'})


def http_url(value: object, path: str) -> str:
    """校验服务端给出的下载地址，通过则原样返回。

    允许 LFS 返回跨主机对象存储地址（MinIO/OSS 预签名 URL 等），但只允许
    无内嵌用户名密码的 HTTP(S)：内嵌凭证会诱导 httpx 生成 Authorization
    头，把用户看不到的凭据发往第三方主机。
    """
    if not is_safe_http_url(value):
        raise LfsInvalidResponse('Git LFS 下载地址无效', path=path)
    return value


def action_headers(raw_headers: object, path: str) -> dict[str, str]:
    """校验 LFS Batch action.header，返回小写键的请求头字典。

    - 键必须是合法 HTTP 头名，值不得含控制字符（防止响应拆分）；
    - FORBIDDEN_ACTION_HEADERS 中的语义级头一律拒绝（SDK 自己管理连接与 Cookie）；
    - HTTP 头大小写不敏感，以 lowercase 存储，避免与默认头重复发送。
    """
    out = normalized_action_headers(raw_headers, FORBIDDEN_ACTION_HEADERS)
    if out is None:
        raise LfsInvalidResponse('Git LFS 下载请求头无效', path=path)
    return out
