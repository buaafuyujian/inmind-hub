"""LFS Batch 协议客户端：按 pointer 申请一个对象的下载 action。

对应官方 git-lfs 的 ``objects/batch`` 端点（Gitea 挂在
``{base}/{owner}/{repo}.git/info/lfs/objects/batch``，注意不在 /api/v1 下）。

凭证策略（与 Label Studio 一致，细节见 request_download_action）：

- Batch 请求本身始终携带 Gitea Token（对象存取授权由服务端在响应里给出）；
- action.href 明确提供的 Authorization 优先；
- 仅当 href 与 Gitea 同源、响应未标记 ``authenticated``、且 action 没给
  Authorization 时，才回退 ``token`` 头；
- 跨源 href 绝不自动携带 Gitea Token——签名 URL 或 action headers 自负其责。
"""

from __future__ import annotations

import httpx

from ..errors import GiteaLfsBatchError, GiteaLfsInvalidResponse, GiteaLfsObjectError
from ..http import raise_for_unexpected_status
from ..lfs import LfsPointer
from ..retry import RetryPolicy, with_retry
from .rules import action_headers, http_url, origin


class LfsBatchRequester:
    """封装 batch 端点的请求/响应校验；串行小批次使错误归属与回滚更直接。"""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base: str | None = None,
        repo_quoted: str | None = None,
        token: str | None,
        lfs_user_agent: str,
        url: str | None = None,
        auth_headers: dict[str, str] | None = None,
        retry: RetryPolicy | None = None,
    ) -> None:
        self._client = client
        if url is None and (base is None or repo_quoted is None):
            raise ValueError('必须提供 LFS Batch url 或 base/repo_quoted')
        self._url = url if url is not None else f'{base}/{repo_quoted}.git/info/lfs/objects/batch'
        self._provided_auth_headers = auth_headers
        self._token = token
        self._lfs_ua = lfs_user_agent
        self._retry = retry or RetryPolicy()

    async def request_download_action(self, pointer: LfsPointer, *, path: str) -> tuple[str, dict[str, str]]:
        policy = self._retry
        return await with_retry(
            lambda: self._request_download_action_once(pointer, path=path),
            max_retries=policy.max_retries,
            base=policy.base,
            cap=policy.cap,
        )

    async def _request_download_action_once(self, pointer: LfsPointer, *, path: str) -> tuple[str, dict[str, str]]:
        """申请单个对象的下载地址，返回 ``(href, 请求头)``。

        返回的请求头已按凭证策略收尾（含 Accept-Encoding: identity 与
        LFS User-Agent），可直接交给 transfer.stream_file_to_disk 使用。
        """
        body = {'operation': 'download', 'transfers': ['basic'], 'objects': [pointer]}
        headers = {
            'Accept': 'application/vnd.git-lfs+json',
            'Content-Type': 'application/vnd.git-lfs+json',
            'User-Agent': self._lfs_ua,
            **self._auth_headers(),
        }
        response: httpx.Response | None = None
        try:
            response = await self._client.post(self._url, headers=headers, json=body)
            if response.status_code != 200:
                raise_for_unexpected_status(
                    response,
                    GiteaLfsBatchError,
                    message='Git LFS 对象查询失败',
                    path=path,
                )
            try:
                payload = response.json()
            except ValueError:
                raise GiteaLfsInvalidResponse('Git LFS 对象响应无效', path=path) from None
        except httpx.HTTPError:
            raise GiteaLfsBatchError('Git LFS 对象查询失败', path=path) from None
        finally:
            if response is not None:
                await response.aclose()
            self._client.cookies.clear()
        return self._parse_action(payload, pointer, path)

    def _auth_headers(self) -> dict[str, str]:
        if self._provided_auth_headers is not None:
            return dict(self._provided_auth_headers)
        return {'Authorization': f'token {self._token}'} if self._token else {}

    def _parse_action(self, payload: object, pointer: LfsPointer, path: str) -> tuple[str, dict[str, str]]:
        """校验 batch 响应结构并提取 download action；所有字段不信任、必校验。"""
        if (
            not isinstance(payload, dict)
            or payload.get('transfer', 'basic') != 'basic'
            or payload.get('hash_algo', 'sha256') != 'sha256'
            or not isinstance(payload.get('objects'), list)
            or len(payload['objects']) != 1
        ):
            raise GiteaLfsInvalidResponse('Git LFS 对象响应无效', path=path)
        obj = payload['objects'][0]
        if (
            not isinstance(obj, dict)
            or obj.get('oid') != pointer['oid']
            or type(obj.get('size')) is not int
            or obj['size'] != pointer['size']
        ):
            raise GiteaLfsInvalidResponse('Git LFS 对象信息与指针不一致', path=path)
        # Batch 即使返回 HTTP 200，也可能在单个对象上返回 error，不能只检查 HTTP 状态。
        if 'error' in obj:
            raise GiteaLfsObjectError('Git LFS 对象不存在或不可下载', path=path)
        actions = obj.get('actions')
        action = actions.get('download') if isinstance(actions, dict) else None
        if not isinstance(action, dict):
            raise GiteaLfsInvalidResponse('Git LFS 响应缺少下载动作', path=path)
        href = http_url(action.get('href'), path)
        out = action_headers(action.get('header', {}), path)
        # action 明确提供的 Authorization 优先；只有同源且需要凭证时才回退到后端 Batch 凭证。
        # 外部 href 绝不自动携带 Gitea Token，签名 URL 或 action headers 自己负责对象授权。
        if origin(href) == origin(self._url) and not obj.get('authenticated', False) and 'authorization' not in out:
            fallback = self._auth_headers()
            for key, value in fallback.items():
                out.setdefault(key.lower(), value)
        out['accept-encoding'] = 'identity'
        # 官方 Git LFS 在发送请求时设置自身 User-Agent，action 中同名字段也不能覆盖它。
        out['user-agent'] = self._lfs_ua
        return href, out
