"""Gitea 上传提交后端：仓库快照与 candidate_commit 核对。"""

from __future__ import annotations

from urllib.parse import quote

import httpx

from ..._http_rules import is_html_media_type
from ...committer.base import RemoteTreeEntry, RepoSnapshot
from ...config import HubConfig
from ...errors import (
    DefaultBranchUnavailable,
    InvalidProviderResponse,
    RepositoryAuthenticationError,
    RepositoryError,
    RepositoryNotFound,
    RepositoryPermissionDenied,
)
from ...http import create_async_client, create_sync_client
from ...paths import valid_commit, valid_relative_path


def _raise_for_status(resp: httpx.Response) -> None:
    """REST 状态码 → 固定文案异常（错误码语义平移 Label Studio gitea_client）。"""
    if resp.status_code == 401:
        raise RepositoryAuthenticationError
    if resp.status_code == 403:
        raise RepositoryPermissionDenied
    if resp.status_code == 404:
        raise RepositoryNotFound
    if resp.status_code >= 400:
        raise RepositoryError


class GiteaCommitBackend:
    """Gitea 上传提交后端：同步读取仓库快照，异步核对提交结果。

    同时实现 RepoApi、MergeRepoApi 与 CommitProbe；overlay 只读 tree/raw 也在这里适配，
    下载元数据仍由 GiteaProvider 负责。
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
            raise InvalidProviderResponse from None
        if not isinstance(default_branch, str):
            raise InvalidProviderResponse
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

    def remote_tree(self, repo: str, commit: str) -> tuple[RemoteTreeEntry, ...]:
        """读取 overlay 所需的完整远端叶子树；截断时拒绝冒险继续。"""
        if not valid_commit(commit):
            raise InvalidProviderResponse()
        quoted_repo = quote(repo, safe='/')
        payload = self._get_json(
            f'/api/v1/repos/{quoted_repo}/git/trees/{quote(commit, safe="")}',
            params={'recursive': 'true'},
        )
        if not isinstance(payload.get('tree'), list) or payload.get('truncated') is not False:
            raise InvalidProviderResponse('overlay 需要完整且未截断的远端文件树')
        entries: list[RemoteTreeEntry] = []
        seen: set[str] = set()
        for row in payload['tree']:
            if not isinstance(row, dict):
                raise InvalidProviderResponse()
            kind = row.get('type')
            if kind == 'tree':
                continue
            path = row.get('path')
            sha = row.get('sha')
            raw_mode = row.get('mode')
            if not isinstance(path, str) or not isinstance(sha, str):
                raise InvalidProviderResponse()
            if not valid_relative_path(path) or path in seen or not valid_commit(sha):
                raise InvalidProviderResponse()
            if any(part == '.git' for part in path.split('/')) or not isinstance(raw_mode, str):
                raise InvalidProviderResponse()
            try:
                mode = int(raw_mode, 8)
            except ValueError:
                raise InvalidProviderResponse() from None
            allowed = (kind == 'blob' and mode in (0o100644, 0o100755, 0o120000)) or (
                kind == 'commit' and mode == 0o160000
            )
            if not allowed:
                raise InvalidProviderResponse()
            seen.add(path)
            entries.append(RemoteTreeEntry(path=path, mode=mode, sha=sha.lower()))
        return tuple(entries)

    def remote_file(self, repo: str, commit: str, path: str) -> bytes | None:
        """读取根 .gitattributes 等小型文本；限制大小，避免 overlay 意外拉大响应。"""
        if not valid_commit(commit) or not valid_relative_path(path):
            raise InvalidProviderResponse()
        response = self._request(
            'GET',
            f'/api/v1/repos/{quote(repo, safe="/")}/raw/{quote(path, safe="/")}',
            params={'ref': commit},
        )
        if response.status_code == 404:
            return None
        _raise_for_status(response)
        if is_html_media_type(response.headers.get('Content-Type', '')):
            # 网关或登录页的 200 HTML 不能被当作 .gitattributes 写入提交。
            raise InvalidProviderResponse('远端文本响应格式无效')
        if len(response.content) > 1024 * 1024:
            raise InvalidProviderResponse('用于 overlay 的远端文本超过 1 MiB')
        return response.content

    # ---- REST 小工具 ----

    def _auth_headers(self) -> dict[str, str]:
        return {'Authorization': f'token {self._token}'} if self._token else {}

    def _request(self, method: str, path: str, *, params: dict | None = None) -> httpx.Response:
        with create_sync_client(self._config) as client:
            # 完整 URL = base + 路径；REST 地址固定，path 由调用方拼装
            return client.request(method, f'{self._base}{path}', headers=self._auth_headers(), params=params)

    def _get_json(self, path: str, *, params: dict | None = None) -> dict:
        resp = self._request('GET', path, params=params)
        _raise_for_status(resp)
        try:
            data = resp.json()
        except ValueError:
            raise InvalidProviderResponse from None
        if not isinstance(data, dict):
            raise InvalidProviderResponse
        return data

    def _branch_head(self, repo: str, branch: str, *, missing_ok: bool) -> str | None:
        quoted_repo = quote(repo, safe='/')
        resp = self._request('GET', f'/api/v1/repos/{quoted_repo}/branches/{quote(branch, safe="")}')
        if resp.status_code == 404:
            # missing_ok：目标分支不存在是正常业务路径（新建分支）；
            # 默认分支不存在则说明仓库处于异常/空状态
            if missing_ok:
                return None
            raise DefaultBranchUnavailable
        _raise_for_status(resp)
        try:
            head = resp.json()['commit']['id']
        except (KeyError, TypeError, ValueError):
            raise InvalidProviderResponse from None
        if not valid_commit(head):
            raise InvalidProviderResponse
        return head

    async def _probe_json(self, path: str) -> object | None:
        """单次异步 GET；网络、非 200 或 JSON 失败均返回 None，不重试也不猜测。"""
        try:
            async with create_async_client(self._config) as client:
                response = await client.get(f'{self._base}{path}', headers=self._auth_headers())
        except httpx.HTTPError:
            # 网络失败与确定结果必须区分，防止重复提交。
            return None
        try:
            if response.status_code != 200:
                # 404 也可能隐藏权限问题；所有非 200 都无法安全确认。
                return None
            return response.json()
        except ValueError:
            return None
        finally:
            await response.aclose()

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool | None:
        quoted = quote(repo, safe='/')
        data = await self._probe_json(f'/api/v1/repos/{quoted}/branches/{quote(branch, safe="")}')
        head = data.get('commit', {}).get('id') if isinstance(data, dict) else None
        if not isinstance(head, str) or not valid_commit(head):
            return None
        return head == sha

    async def commit_parent(self, repo: str, sha: str) -> str | None:
        quoted = quote(repo, safe='/')
        data = await self._probe_json(f'/api/v1/repos/{quoted}/git/commits/{quote(sha, safe="")}')
        parents = data.get('parents') if isinstance(data, dict) else None
        if isinstance(parents, list) and parents and isinstance(parents[0], dict):
            parent = parents[0].get('sha')
            if isinstance(parent, str) and valid_commit(parent):
                return parent
        return None

    def commit_is_reachable(self, repo: str, branch: str, candidate: str) -> bool | None:
        """分页遍历目标分支可达提交；找到候选为 True，完整耗尽为 False，读取异常为 None。"""
        if not valid_commit(candidate):
            raise ValueError('candidate 必须是完整提交哈希')
        quoted_repo = quote(repo, safe='/')
        seen: set[str] = set()
        wanted = candidate.lower()
        page = 1
        while True:
            try:
                response = self._request(
                    'GET',
                    f'/api/v1/repos/{quoted_repo}/commits',
                    params={'sha': branch, 'limit': 50, 'page': page},
                )
                if response.status_code != 200:
                    return None
                rows = response.json()
            except (httpx.HTTPError, ValueError, TypeError, KeyError):
                return None
            if not isinstance(rows, list):
                return None
            if not rows:
                return False
            for row in rows:
                if not isinstance(row, dict):
                    return None
                sha = row.get('sha')
                if not isinstance(sha, str) or not valid_commit(sha):
                    return None
                normalized = sha.lower()
                if normalized == wanted:
                    return True
                if normalized in seen:
                    # 分页可能因服务端忽略 page 或历史移动而重复，不能据此断言遍历完整。
                    return None
                seen.add(normalized)
            page += 1
