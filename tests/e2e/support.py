"""真实 Gitea e2e 共用的 REST 观察与分支清理辅助。"""

from __future__ import annotations

from urllib.parse import quote

import httpx

from inmind_hub.config import HubConfig
from inmind_hub.http import DEFAULT_USER_AGENT


def authorized_headers(config: HubConfig) -> dict[str, str]:
    """e2e REST 认证与网关所需 UA；不得在失败输出中打印。"""
    # UA 必须带 git/ 前缀：InMind 网关按 UA 分流，httpx 默认 UA 会被路由到前端 SPA。
    return {'Authorization': f'token {config.token}', 'User-Agent': DEFAULT_USER_AGENT}


def rest_request(config: HubConfig, method: str, path: str, **kwargs: object) -> httpx.Response:
    """Gitea REST 直连，供 e2e 以服务端视角交叉验证。"""
    url = f'{config.base_url.rstrip("/")}{path}'
    with httpx.Client(timeout=30) as client:
        return client.request(method, url, headers=authorized_headers(config), **kwargs)


def branch_head(config: HubConfig, repo: str, branch: str) -> str:
    """REST 读取分支头提交 SHA。"""
    quoted = quote(repo, safe='/')
    resp = rest_request(config, 'GET', f'/api/v1/repos/{quoted}/branches/{quote(branch, safe="")}')
    resp.raise_for_status()
    return resp.json()['commit']['id']


def raw_file(config: HubConfig, repo: str, branch: str, path: str) -> httpx.Response:
    """REST raw 端点读取分支上的文件（404 由调用方按语义处理）。"""
    quoted = quote(repo, safe='/')
    return rest_request(
        config,
        'GET',
        f'/api/v1/repos/{quoted}/raw/{quote(path)}?ref={quote(branch, safe="")}',
    )


def delete_branch(config: HubConfig, repo: str, branch: str, *, missing_ok: bool = False) -> None:
    """删除测试分支；下载 e2e 允许首次推送前失败留下的 404，其余清理失败必须抛出。"""
    response = rest_request(
        config,
        'DELETE',
        f'/api/v1/repos/{quote(repo, safe="/")}/branches/{quote(branch, safe="")}',
    )
    if missing_ok and response.status_code in (200, 204, 404):
        return
    response.raise_for_status()
