"""上传安全规则与动作决策：输入校验、URL/请求头校验、凭证策略（纯函数，无副作用）。

与下载侧 ``downloader/rules.py`` 对位：这里集中所有"信任边界"判断——凡是从
服务端响应里取出来的内容（Batch 返回的 action.href / action.header），在进入
传输层之前必须先经过本模块。

设计要点：
- 全部为纯函数：决策可独立推演、可契约测试，校验逻辑不散落在传输循环里；
- 校验失败按传输方向区分异常：上传动作抛 ``GiteaLfsUploadError``，校验动作
  （verify）抛 ``GiteaLfsVerifyError``，与 LS 一致；
- 凭证策略（S2）的落点是 ``decide_action``：把服务端给的 action 变成一份
  ``ActionPlan``，发送侧只拿 url + headers 使用，不再触碰原始 action 字典，
  也就没机会绕过校验另加敏感头。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import NoReturn
from urllib.parse import urlsplit

from ..errors import GiteaLfsUploadError, GiteaLfsVerifyError

# HTTP 请求头名规则（RFC 9110 token）；action.header 的键必须整体匹配，
# 否则构造请求时可能产生歧义或被中间件改写。
HEADER_NAME_RE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")

# S3：action 头不允许覆盖逐跳连接语义，也不能让服务端伪造 body 长度或换 UA。
FORBIDDEN_ACTION_HEADERS = frozenset(
    {'host', 'content-length', 'transfer-encoding', 'connection'}
)

# git check-ref-format 的分支规则（SDK 不依赖 git 可执行文件）：
# 拒绝空/前导减号/refs/ 前缀/双点/控制字符/空白/通配符，以及以斜杠、点或 .lock 结尾；
# 路径段不能以点开头，单独的 @ 也不可作为分支名。
_BRANCH_FORBIDDEN_CHARS = re.compile(r'[\x00-\x20\x7f~^:?*\[\\]')


@dataclass(frozen=True)
class ActionPlan:
    """一次 PUT/verify 的全部决策结果（凭证策略 S2 与请求头规则 S3 的产物）。"""

    url: str
    headers: dict[str, str]


# ---------------------------------------------------------------------------
# 同源判断
# ---------------------------------------------------------------------------


def origin(url: str) -> tuple[str, str | None, int]:
    """返回 (scheme, hostname, port)；端口缺省值按 scheme 补齐，供同源比较。"""
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)


# ---------------------------------------------------------------------------
# 调用方输入校验
# ---------------------------------------------------------------------------


def valid_branch_name(branch: object) -> bool:
    """校验分支名（对齐 git check-ref-format，不依赖 git 可执行文件）。"""
    return (
        isinstance(branch, str)
        and bool(branch)
        and branch != '@'
        and not branch.startswith(('-', 'refs/'))
        and not branch.endswith(('/', '.'))
        and all(part and not part.startswith('.') and not part.endswith('.lock') for part in branch.split('/'))
        and '..' not in branch
        and '//' not in branch
        and '@{' not in branch
        and _BRANCH_FORBIDDEN_CHARS.search(branch) is None
    )


# ---------------------------------------------------------------------------
# 服务端响应校验（信任边界）
# ---------------------------------------------------------------------------


def _raise_direction(message: str, path: str | None, *, verify: bool) -> NoReturn:
    """按传输方向选择异常类：校验失败（verify 阶段）与上传失败分属两类。"""
    cls = GiteaLfsVerifyError if verify else GiteaLfsUploadError
    raise cls(message, path=path)


def upload_url(value: object, path: str, *, verify: bool) -> str:
    """校验服务端给出的 action 地址，通过则原样返回。

    只允许无内嵌凭证的 HTTP(S)：href 里若带 user:pass@，httpx 会据此生成
    Authorization 头，把用户看不到的凭据发往该主机（无论同源还是跨源）。
    """
    if not isinstance(value, str):
        _raise_direction('Git LFS 上传地址无效', path, verify=verify)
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
        # 提前拒绝非法端口，避免请求异常携带原始签名 URL。
        _ = parsed.port
    except (ValueError, TypeError):
        valid = False
    if not valid:
        _raise_direction('Git LFS 上传地址无效', path, verify=verify)
    return value


def action_headers(raw: object, path: str, *, verify: bool) -> dict[str, str]:
    """校验 action.header，返回小写键字典；剥离 user-agent（S3，SDK 统一设置）。

    三条规则逐条对应 LS lfs_client.py 注释：
    - 键名必须是合法 HTTP token（服务端不能注入非法头名拼接请求）；
    - 值不允许控制字符（防 CRLF 注入把凭证折到下一个请求里）；
    - FORBIDDEN_ACTION_HEADERS 中的语义级头一律拒绝（SDK 自己管理连接与
      实体长度，服务端伪造 content-length 会截断或撑爆实体）。
    """
    if not isinstance(raw, dict):
        _raise_direction('Git LFS 上传请求头无效', path, verify=verify)
    out: dict[str, str] = {}
    for key, value in raw.items():
        if (
            not isinstance(key, str)
            or HEADER_NAME_RE.fullmatch(key) is None
            or not isinstance(value, str)
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
            or key.lower() in FORBIDDEN_ACTION_HEADERS
        ):
            _raise_direction('Git LFS 上传请求头无效', path, verify=verify)
        out[key.lower()] = value
    out.pop('user-agent', None)  # S3：无论服务端给什么 UA 都丢弃
    return out


# ---------------------------------------------------------------------------
# 动作决策：action 字典 -> ActionPlan（凭证策略 S2 的落点）
# ---------------------------------------------------------------------------


def decide_action(
    action: object,
    path: str,
    *,
    verify: bool,
    token: str | None,
    base_origin: tuple[str, str | None, int],
    lfs_user_agent: str,
) -> ActionPlan:
    """把服务端给的 action 变成一次可执行请求。

    决策顺序固定：结构 → URL → 请求头 → 凭证 → UA/Content-Type。
    凭证决策（S2 核心）：action 自带 Authorization 就用它；否则仅当 href
    与 Gitea 同源才回退 token 头；跨源对象存储一律匿名——签名 URL 场景下
    Gitea Token 泄漏给对象存储是越权，绝不允许。
    """
    if not isinstance(action, dict):
        _raise_direction('Git LFS 上传动作无效', path, verify=verify)
    url = upload_url(action.get('href'), path, verify=verify)
    headers = action_headers(action.get('header', {}), path, verify=verify)
    headers['user-agent'] = lfs_user_agent  # S3：网关按 git-lfs/ 前缀路由
    if token and origin(url) == base_origin and 'authorization' not in headers:
        # 同源且 action 未指定凭证：Gitea 自己的端点，回退 token 头。
        headers['authorization'] = f'token {token}'
    headers['content-type'] = (
        'application/vnd.git-lfs+json' if verify else 'application/octet-stream'
    )
    return ActionPlan(url=url, headers=headers)
