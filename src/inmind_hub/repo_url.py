"""从 Git HTTP(S) 仓库 URL 安全提取 SDK 配置与仓库名。"""

from __future__ import annotations

from urllib.parse import unquote, urlsplit

from .config import HubConfig
from .paths import valid_relative_path


def parse_repo_url(url: str, token: str | None = None) -> tuple[HubConfig, str]:
    """把仓库 URL 解析为 ``(HubConfig, 'owner/repo')``。

    URL 最后两个路径段作为 owner 和 repo，之前的路径保留在 base_url 中；
    repo 末尾的 .git 可选。URL userinfo 中的 password 作为 token，username 被忽略。
    显式 token 参数优先于 URL 内嵌凭证。原始 URL 不会保存在返回值或错误信息中。
    """
    if not isinstance(url, str) or not url or url != url.strip():
        raise ValueError('仓库 URL 必须是非空且首尾无空白的字符串')
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ValueError('仓库 URL 格式无效') from None
    if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname:
        raise ValueError('仓库 URL 仅支持包含主机名的 http/https 地址')
    if parsed.query or parsed.fragment:
        raise ValueError('仓库 URL 不能包含 query 或 fragment')
    if parsed.password is not None and not parsed.username:
        raise ValueError('仓库 URL 的认证信息缺少用户名')

    path = parsed.path.strip('/')
    parts = path.split('/') if path else []
    if len(parts) < 2 or any(not part or part in ('.', '..') for part in parts):
        raise ValueError('仓库 URL 路径必须包含 owner 和 repo')

    owner = unquote(parts[-2])
    name = unquote(parts[-1])
    if name.endswith('.git'):
        name = name[:-4]
    repo = f'{owner}/{name}'
    if not valid_relative_path(repo) or len(repo.split('/')) != 2:
        raise ValueError('仓库 URL 中的 owner 或 repo 无效')

    host = parsed.hostname
    if ':' in host:
        host = f'[{host}]'
    netloc = f'{host}:{port}' if port is not None else host
    base_path = '/'.join(parts[:-2])
    base_url = f'{parsed.scheme.lower()}://{netloc}'
    if base_path:
        base_url = f'{base_url}/{base_path}'

    embedded_token = unquote(parsed.password) if parsed.password is not None else None
    return HubConfig(base_url=base_url, token=token if token is not None else embedded_token), repo
