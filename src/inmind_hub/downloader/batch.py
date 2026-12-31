"""LFS Batch 协议客户端：按 pointer 列表申请下载 action。

对应官方 git-lfs 的 ``objects/batch`` 端点（Gitea 挂在
``{base}/{owner}/{repo}.git/info/lfs/objects/batch``，注意不在 /api/v1 下）。
``request_download_action`` 保留单对象调用口径；下载编排按配置批次调用
``request_download_actions``，一次申请多个不同 OID，响应按 OID 关联且整批严格校验。

凭证策略（与 Label Studio 一致，细节见 request_download_action）：

- Batch 请求本身始终携带 Gitea Token（对象存取授权由服务端在响应里给出）；
- action.href 明确提供的 Authorization 优先；
- 仅当 href 与 Gitea 同源、响应未标记 ``authenticated``、且 action 没给
  Authorization 时，才回退 ``token`` 头；
- 跨源 href 绝不自动携带 Gitea Token——签名 URL 或 action headers 自负其责。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import httpx

from ..errors import LfsBatchError, LfsInvalidResponse, LfsObjectError
from ..http import raise_for_unexpected_status
from ..lfs import LfsPointer
from ..retry import RetryPolicy, with_retry
from .rules import action_headers, http_url, origin

DownloadAction = tuple[str, dict[str, str]]
DownloadActions = dict[str, DownloadAction]
DownloadActionsReport = tuple[DownloadActions, dict[str, LfsObjectError]]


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
        actions = await self.request_download_actions([pointer], paths={pointer['oid']: path})
        return actions[pointer['oid']]

    async def request_download_actions(
        self, pointers: Sequence[LfsPointer], *, paths: Mapping[str, str]
    ) -> DownloadActions:
        """一次申请一批不同 OID 的下载 action；临时错误只重试这一个共享请求。"""
        actions, failed = await self.request_download_actions_report(pointers, paths=paths)
        if failed:
            raise next(failed[pointer['oid']] for pointer in pointers if pointer['oid'] in failed)
        return actions

    async def request_download_actions_report(
        self, pointers: Sequence[LfsPointer], *, paths: Mapping[str, str]
    ) -> DownloadActionsReport:
        """容错入口：结构/传输错误仍抛出，对象级 error 按 OID 返回供调用方归属。"""
        if not pointers:
            return {}, {}
        expected: dict[str, LfsPointer] = {}
        for pointer in pointers:
            oid = pointer['oid']
            if oid in expected:
                raise ValueError('下载 Batch 请求包含重复 OID')
            expected[oid] = pointer
        policy = self._retry
        return await with_retry(
            lambda: self._request_download_actions_once(pointers, expected, paths),
            max_retries=policy.max_retries,
            base=policy.base,
            cap=policy.cap,
        )

    async def _request_download_actions_once(
        self, pointers: Sequence[LfsPointer], expected: Mapping[str, LfsPointer], paths: Mapping[str, str]
    ) -> DownloadActionsReport:
        """申请一批对象的下载地址，返回 ``{oid: (href, 请求头)}``。

        返回的请求头已按凭证策略收尾（含 Accept-Encoding: identity 与
        LFS User-Agent），可直接交给 transfer.stream_file_to_disk。
        """
        body = {
            'operation': 'download',
            'transfers': ['basic'],
            'objects': [{'oid': pointer['oid'], 'size': pointer['size']} for pointer in pointers],
        }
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
                    LfsBatchError,
                    message='Git LFS 对象查询失败',
                    path=paths[pointers[0]['oid']],
                )
            try:
                payload = response.json()
            except ValueError:
                raise LfsInvalidResponse('Git LFS 对象响应无效', path=paths[pointers[0]['oid']]) from None
        except httpx.HTTPError:
            raise LfsBatchError('Git LFS 对象查询失败') from None
        finally:
            if response is not None:
                await response.aclose()
            self._client.cookies.clear()
        return self._parse_actions(payload, expected, paths)

    def _auth_headers(self) -> dict[str, str]:
        if self._provided_auth_headers is not None:
            return dict(self._provided_auth_headers)
        return {'Authorization': f'token {self._token}'} if self._token else {}

    def _parse_actions(
        self, payload: object, expected: Mapping[str, LfsPointer], paths: Mapping[str, str]
    ) -> DownloadActionsReport:
        """整批校验响应并把 download action 按 OID 关联；所有字段不信任、必校验。"""
        first_path = paths[next(iter(expected))]
        if (
            not isinstance(payload, dict)
            or payload.get('transfer', 'basic') != 'basic'
            or payload.get('hash_algo', 'sha256') != 'sha256'
            or not isinstance(payload.get('objects'), list)
            or len(payload['objects']) != len(expected)
        ):
            raise LfsInvalidResponse('Git LFS 对象响应无效', path=first_path)
        actions_by_oid: DownloadActions = {}
        failed: dict[str, LfsObjectError] = {}
        seen: set[str] = set()
        for obj in payload['objects']:
            if not isinstance(obj, dict) or not isinstance(obj.get('oid'), str):
                raise LfsInvalidResponse('Git LFS 对象响应无效', path=first_path)
            oid = obj['oid']
            if oid not in expected or oid in seen:
                raise LfsInvalidResponse('Git LFS 对象响应无效', path=first_path)
            seen.add(oid)
            path = paths[oid]
            pointer_size = expected[oid]['size']
            if type(obj.get('size')) is not int or obj['size'] != pointer_size:
                raise LfsInvalidResponse('Git LFS 对象信息与指针不一致', path=path)
            # Batch 即使返回 HTTP 200，也可能在部分对象上返回 error；先完成整批结构核对。
            if 'error' in obj:
                failed[oid] = LfsObjectError('Git LFS 对象不存在或不可下载', path=path)
                continue
            actions = obj.get('actions')
            action = actions.get('download') if isinstance(actions, dict) else None
            if not isinstance(action, dict):
                raise LfsInvalidResponse('Git LFS 响应缺少下载动作', path=path)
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
            actions_by_oid[oid] = (href, out)
        return actions_by_oid, failed
