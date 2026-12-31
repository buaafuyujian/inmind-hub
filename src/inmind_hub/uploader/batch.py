"""LFS Batch 协议客户端（上传方向）：按对象列表申请一批上传 action。

与下载侧 ``downloader/batch.py`` 对位。对应官方 git-lfs 的 ``objects/batch``
端点（Gitea 挂在 ``{base}/{owner}/{repo}.git/info/lfs/objects/batch``，
注意不在 /api/v1 下）。方向性差异：

- 下载一次只申请一个对象；上传一次申请一批（默认 50），减少往返；
- 响应必须逐对象核对、整批拒绝（见 ``_parse_batch``）：响应与服务端真实
  状态可能脱节，放行部分对象会让缺失对象被静默漏传——调用方拿到
  UploadResult 以为全部就绪，实际仓库里根本没有该实体；
- actions 原样交还编排层：upload 动作缺失（空 actions）是"服务端已有该
  对象"的正常路径，不是错误，由 core 决定跳过。

凭证策略：Batch 请求本身始终携带 Gitea Token；对象存储的授权由服务端在
响应的 action 里给出（action 头或签名 URL，见 rules.decide_action）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import httpx

from .._http_rules import media_type
from ..errors import LfsUploadError, PublishTimeout
from ..http import raise_for_unexpected_status
from ..lfs import LfsActionMap
from ..retry import RetryPolicy, with_retry

if TYPE_CHECKING:
    from .core import UploadArtifact  # 仅类型标注，避免运行时循环导入

# Batch 响应的合法 JSON 媒体类型（Gitea 正确响应固定为 git-lfs 类型）。
_BATCH_JSON_TYPES = frozenset({'application/json', 'application/vnd.git-lfs+json'})


class LfsBatchRequester:
    """封装 batch 端点的请求/整批校验；串行小批次使错误归属与重试更直接。"""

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
        branch: str,
        retry: RetryPolicy | None = None,
    ) -> None:
        self._client = client
        if url is None and (base is None or repo_quoted is None):
            raise ValueError('必须提供 LFS Batch url 或 base/repo_quoted')
        self._url = url if url is not None else f'{base}/{repo_quoted}.git/info/lfs/objects/batch'
        self._provided_auth_headers = auth_headers
        self._token = token
        self._lfs_ua = lfs_user_agent
        self._branch = branch
        self._retry = retry or RetryPolicy()

    async def request_upload_actions(self, group: list[UploadArtifact]) -> list[tuple[UploadArtifact, LfsActionMap]]:
        policy = self._retry
        try:
            return await with_retry(
                lambda: self._request_upload_actions_once(group),
                max_retries=policy.max_retries,
                base=policy.base,
                cap=policy.cap,
            )
        except LfsUploadError as exc:
            exc._protocol_fatal = True
            raise

    async def _request_upload_actions_once(
        self, group: list[UploadArtifact]
    ) -> list[tuple[UploadArtifact, LfsActionMap]]:
        """申请一批对象的上传 action；返回 [(artifact, actions)]，响应全字段校验。"""
        body = {
            'operation': 'upload',
            'transfers': ['basic'],
            'ref': {'name': f'refs/heads/{self._branch}'},
            'objects': [{'oid': item.sha256, 'size': item.size} for item in group],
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
            # S4：非 200 与非 JSON 媒体类型分别处理，保留真实 HTTP 状态码。
            if response.status_code != 200:
                raise_for_unexpected_status(response, LfsUploadError, message='Git LFS 对象申请失败')
            if media_type(response.headers.get('Content-Type', '')) not in _BATCH_JSON_TYPES:
                raise LfsUploadError('Git LFS 对象申请失败', retryable=False)
            try:
                payload = response.json()
            except ValueError:
                raise LfsUploadError('Git LFS 对象申请响应无效', retryable=False) from None
        except httpx.TimeoutException:
            # S5：超时映射统一异常，"尚未发布分支"提示调用方可以安全重试。
            raise PublishTimeout('Git LFS 对象申请超时，尚未发布分支') from None
        except httpx.HTTPError:
            # S5：原始异常可能携带凭证，统一映射且不携带原文。
            raise LfsUploadError('Git LFS 对象申请失败') from None
        finally:
            if response is not None:
                await response.aclose()
            self._client.cookies.clear()  # S2：Batch 的 Cookie 不带给后续 action
        expected = {item.sha256: item for item in group}
        try:
            return _parse_batch(payload, expected)
        except LfsUploadError as exc:
            exc.retryable = False
            raise

    def _auth_headers(self) -> dict[str, str]:
        """Gitea 自身端点（Batch）的凭证头；token 为空则匿名访问公开仓库。"""
        if self._provided_auth_headers is not None:
            return dict(self._provided_auth_headers)
        return {'Authorization': f'token {self._token}'} if self._token else {}


def _parse_batch(payload: object, expected: dict[str, UploadArtifact]) -> list[tuple[UploadArtifact, LfsActionMap]]:
    """逐对象核对 Batch 响应；任何不一致都整批拒绝（LS test_invalid_batch_prevents_put）。

    单个字段都不信任、必校验类型再取值；服务端在对象上返回 error 时
    message 不外泄（S5）。空 actions 是"服务端已有该对象"的 LS 语义，
    不是错误，原样交给编排层跳过。
    """
    if (
        not isinstance(payload, dict)
        or payload.get('transfer', 'basic') != 'basic'
        or not isinstance(payload.get('objects'), list)
    ):
        raise LfsUploadError('Git LFS 对象申请响应无效')
    seen: set[str] = set()
    actions: list[tuple[UploadArtifact, LfsActionMap]] = []
    for row in payload['objects']:
        if not isinstance(row, dict) or not isinstance(row.get('oid'), str):
            raise LfsUploadError('Git LFS 对象申请响应无效')
        oid = row['oid']
        if (
            oid not in expected
            or oid in seen  # 重复对象会让 size 核对失去意义，拒绝
            or 'error' in row
            or type(row.get('size')) is not int
            or row['size'] != expected[oid].size  # size 不符说明申请被篡改
            or not isinstance(row.get('actions', {}), dict)
        ):
            raise LfsUploadError('Git LFS 对象申请响应无效')
        seen.add(oid)
        raw_actions = row.get('actions', {})
        # 仅收窄字典键形状，href/header 仍由 decide_action 逐字段校验。
        actions.append((expected[oid], cast(LfsActionMap, raw_actions)))
    if seen != set(expected):
        raise LfsUploadError('Git LFS 对象申请不完整')
    return actions
