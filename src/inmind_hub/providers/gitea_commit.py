"""Gitea 上传提交后端：仓库快照与 candidate_commit 核对。"""

from __future__ import annotations

from urllib.parse import quote

import httpx

from ..committer.base import RepoSnapshot
from ..config import HubConfig
from ..errors import (
    DatasetRepositoryNotFound,
    GiteaAuthenticationError,
    GiteaDefaultBranchUnavailable,
    GiteaError,
    GiteaInvalidResponse,
    GiteaPermissionDenied,
)
from ..http import create_async_client, create_sync_client
from ..paths import valid_commit


def _raise_for_status(resp: httpx.Response) -> None:
    """REST 状态码 → 固定文案异常（错误码语义平移 Label Studio gitea_client）。"""
    if resp.status_code == 401:
        raise GiteaAuthenticationError
    if resp.status_code == 403:
        raise GiteaPermissionDenied
    if resp.status_code == 404:
        raise DatasetRepositoryNotFound
    if resp.status_code >= 400:
        raise GiteaError


class GiteaCommitBackend:
    """Gitea 上传提交后端：同步读取仓库快照，异步核对提交结果。

    同时实现 RepoApi 与 CommitProbe；下载元数据仍由 GiteaProvider 负责。
    每次请求自建客户端，无需 close 生命周期，随方法调用即用即弃。

    仓库快照只读取仓库信息与分支头，不 fetch 任何 git 对象；提交结果
    HEAD 探测失败返回 None（无法确认），禁止编排层把它当作未落地重试。
    """

    def __init__(self, config: HubConfig) -> None:
        if not config.base_url:
            raise ValueError('config.base_url 不能为空（需先 resolve()）')
        if config.connect_timeout is None or config.read_timeout is None:
            raise ValueError('config 需先 resolve() 再创建 RepoApi')
        self._config = config
        self._base = config.base_url.rstrip('/')
        self._token = config.token

    def snapshot(self, repo: str, branch: str) -> RepoSnapshot:
        info = self._get_json(f'/api/v1/repos/{quote(repo, safe="/")}')
        try:
            default_branch = info.get('default_branch') or 'main'
            empty = bool(info.get('empty', False))
        except AttributeError:
            raise GiteaInvalidResponse from None
        if not isinstance(default_branch, str):
            raise GiteaInvalidResponse
        if empty:
            # 空仓库允许首个无父根提交；默认分支名仅作为仓库元数据保留。
            return RepoSnapshot(default_branch=default_branch, base_commit=None, target_exists=False, target_head=None)
        base_commit = self._branch_head(repo, default_branch, missing_ok=False)
        assert base_commit is not None  # missing_ok=False 时缺失即抛错
        target_head = self._branch_head(repo, branch, missing_ok=True)
        return RepoSnapshot(
            default_branch=default_branch,
            base_commit=base_commit,
            target_exists=target_head is not None,
            target_head=target_head,
        )

    # ---- REST 小工具 ----

    def _request(self, method: str, path: str) -> httpx.Response:
        headers = {'Authorization': f'token {self._token}'} if self._token else {}
        with create_sync_client(self._config) as client:
            # 完整 URL = base + 路径；REST 地址固定，path 由调用方拼装
            return client.request(method, f'{self._base}{path}', headers=headers)

    def _get_json(self, path: str) -> dict:
        resp = self._request('GET', path)
        _raise_for_status(resp)
        try:
            data = resp.json()
        except ValueError:
            raise GiteaInvalidResponse from None
        if not isinstance(data, dict):
            raise GiteaInvalidResponse
        return data

    def _branch_head(self, repo: str, branch: str, *, missing_ok: bool) -> str | None:
        quoted_repo = quote(repo, safe='/')
        resp = self._request('GET', f'/api/v1/repos/{quoted_repo}/branches/{quote(branch, safe="")}')
        if resp.status_code == 404:
            # missing_ok：目标分支不存在是正常业务路径（新建分支）；
            # 默认分支不存在则说明仓库处于异常/空状态
            if missing_ok:
                return None
            raise GiteaDefaultBranchUnavailable
        _raise_for_status(resp)
        try:
            head = resp.json()['commit']['id']
        except (KeyError, TypeError, ValueError):
            raise GiteaInvalidResponse from None
        if not valid_commit(head):
            raise GiteaInvalidResponse
        return head

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool | None:
        quoted = quote(repo, safe='/')
        headers = {'Authorization': f'token {self._token}'} if self._token else {}
        try:
            async with create_async_client(self._config) as client:
                response = await client.get(
                    f'{self._base}/api/v1/repos/{quoted}/branches/{quote(branch, safe="")}',
                    headers=headers,
                )
        except httpx.HTTPError:
            # 网络失败与“确定是其他 HEAD”必须区分，防止重复提交。
            return None
        try:
            if response.status_code != 200:
                # 404 也可能隐藏权限问题；所有非 200 都无法安全确认。
                return None
            data = response.json()
        except ValueError:
            return None
        finally:
            await response.aclose()
        head = data.get('commit', {}).get('id') if isinstance(data, dict) else None
        if not isinstance(head, str) or not valid_commit(head):
            return None
        return head == sha

    async def commit_parent(self, repo: str, sha: str) -> str | None:
        quoted = quote(repo, safe='/')
        headers = {'Authorization': f'token {self._token}'} if self._token else {}
        try:
            async with create_async_client(self._config) as client:
                response = await client.get(
                    f'{self._base}/api/v1/repos/{quoted}/git/commits/{quote(sha, safe="")}',
                    headers=headers,
                )
        except httpx.HTTPError:
            return None
        try:
            if response.status_code != 200:
                return None
            data = response.json()
        except ValueError:
            return None
        finally:
            await response.aclose()
        parents = data.get('parents') if isinstance(data, dict) else None
        if isinstance(parents, list) and parents and isinstance(parents[0], dict):
            parent = parents[0].get('sha')
            if isinstance(parent, str) and valid_commit(parent):
                return parent
        return None
