"""Gitea REST 适配器（/api/v1）：分支分页、单目录 Contents 查询、raw URL 组装。

平移 Label Studio gitea_client 的校验与安全约束，并落实 C05 实测结论：
- 凭证只用 ``Authorization: token`` 头（Gitea 1.24.3 公开/私有仓库全链路可用）；
  token 为 None 时匿名访问（公开仓库），请求不携带 Authorization 头。
- 客户端来自 http.py 工厂：trust_env=False（不读 .netrc/代理环境变量）、
  follow_redirects=False（禁止跟随重定向）。
- 网络异常不外抛原始请求/响应（可能携带凭证或外部内容）。
- 404 不区分"不存在"与"无权访问"（Gitea 可能用 404 隐藏无权访问的资源）。
- 响应逐条校验：不信任服务端返回的路径边界与类型标注。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

from ...config import DEFAULT_RAW_USER_AGENT, HubConfig
from ...errors import (
    BranchNotFound,
    InvalidProviderResponse,
    RepositoryError,
    RepositoryFileNotFound,
    RepositoryNotDirectory,
    RepositoryNotFound,
)
from ...http import create_async_client, raise_for_unexpected_status
from ...paths import valid_branch_name, valid_commit, valid_relative_path
from ...retry import RetryPolicy, with_retry
from ..base import BranchInfo, FileEntry

_BRANCH_PAGE_LIMIT = 50


def _parse_branch(row: object) -> BranchInfo:
    """提取分支名称与提交版本，不暴露提交消息等无关字段。"""
    if not isinstance(row, dict) or not valid_relative_path(row.get('name')):
        raise InvalidProviderResponse()
    commit = row.get('commit')
    if not isinstance(commit, dict) or not valid_commit(commit.get('id')):
        raise InvalidProviderResponse()
    return BranchInfo(name=row['name'], commit=commit['id'])


def _parse_blob_sha(row: dict[str, Any]) -> str:
    """读取完整 Git blob 哈希；提交与 blob 使用相同的 SHA-1/SHA-256 文本格式。"""
    sha = row.get('sha')
    if not isinstance(sha, str) or not valid_commit(sha):
        raise InvalidProviderResponse()
    return sha.lower()


class GiteaProvider:
    """Gitea 宿主适配器；字节下载由 downloader 独立负责，此处只查元数据。"""

    def __init__(self, config: HubConfig):
        if not config.base_url:
            raise ValueError('config.base_url 不能为空（需先 resolve()）')
        self._config = config
        self._base = config.base_url.rstrip('/')
        self._token = config.token
        # raw 下载经 InMind 网关按 UA 分流（S3 同款）：伪装 git 客户端。
        # or 兜底防御未 resolve 的 config（Provider 约定先 resolve，双保险）。
        self._raw_ua = config.raw_user_agent or DEFAULT_RAW_USER_AGENT
        self._retry = RetryPolicy.from_config(config)
        self._client = create_async_client(config)

    async def __aenter__(self) -> GiteaProvider:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        return {'Authorization': f'token {self._token}'} if self._token else {}

    def _repo_path(self, repo: str) -> str:
        """校验并编码 owner/repo；此方法不发起仓库信息请求。"""
        if not valid_relative_path(repo) or len(repo.split('/')) != 2:
            raise InvalidProviderResponse()
        return quote(repo, safe='/')

    async def _get_json(
        self,
        path: str,
        *,
        params: dict | None = None,
        not_found: type[RepositoryError] = RepositoryNotFound,
    ) -> object:
        policy = self._retry
        return await with_retry(
            lambda: self._get_json_once(path, params=params, not_found=not_found),
            max_retries=policy.max_retries,
            base=policy.base,
            cap=policy.cap,
        )

    async def _get_json_once(
        self,
        path: str,
        *,
        params: dict | None = None,
        not_found: type[RepositoryError] = RepositoryNotFound,
    ) -> object:
        """请求固定服务下的仓库 API；调用方指定该查询的 404 业务错误。"""
        try:
            response = await self._client.get(
                f'{self._base}/api/v1/repos/{path}',
                headers=self._headers(),
                params=params,
            )
        except httpx.HTTPError:
            # 原始异常可能携带请求头或外部响应，禁止传递或记录。
            raise RepositoryError() from None
        try:
            if response.status_code != 200:
                raise_for_unexpected_status(response, RepositoryError, not_found=not_found)
            try:
                return response.json()
            except ValueError:
                raise InvalidProviderResponse() from None
        finally:
            await response.aclose()

    def lfs_batch_url(self, repo: str) -> str:
        return f'{self._base}/{quote(repo, safe="/")}.git/info/lfs/objects/batch'

    def lfs_auth_headers(self) -> dict[str, str]:
        return self._headers()

    def git_transport(self, repo: str) -> tuple[Any, str]:
        from ...git_transport import create_git_transport

        return create_git_transport(self._config, repo)

    async def get_branch(self, repo: str, branch: str) -> BranchInfo:
        """通过单分支端点固定 HEAD，避免为一次下载读取所有分页。"""
        if not valid_branch_name(branch):
            raise ValueError('分支名不合法')
        payload = await self._get_json(
            f'{self._repo_path(repo)}/branches/{quote(branch, safe="")}',
            not_found=BranchNotFound,
        )
        info = _parse_branch(payload)
        if info.name != branch:
            raise InvalidProviderResponse()
        return info

    async def get_default_branch(self, repo: str) -> BranchInfo:
        """从仓库元数据读取默认分支，再固定该分支当前完整提交。"""
        payload = await self._get_json(self._repo_path(repo))
        default_branch = payload.get('default_branch') if isinstance(payload, dict) else None
        if not isinstance(default_branch, str) or not valid_branch_name(default_branch):
            raise InvalidProviderResponse()
        return await self.get_branch(repo, default_branch)

    async def get_commit(self, repo: str, commit: str) -> str:
        """按完整提交查询；服务端明确 404 映射 CommitNotFound，其他故障保持未知/仓库错误。"""
        from ...errors import CommitNotFound

        if not valid_commit(commit):
            raise ValueError('commit 必须是完整提交哈希')
        try:
            payload = await self._get_json(
                f'{self._repo_path(repo)}/git/commits/{quote(commit, safe="")}',
                not_found=CommitNotFound,
            )
        except CommitNotFound:
            raise CommitNotFound(path=commit) from None
        resolved = payload.get('sha') if isinstance(payload, dict) else None
        if not isinstance(resolved, str) or not valid_commit(resolved) or resolved.lower() != commit.lower():
            raise InvalidProviderResponse()
        return resolved.lower()

    async def list_branches(self, repo: str) -> list[BranchInfo]:
        """读取全部分支分页，返回供调用方选择并固定目录版本的 name、commit。"""
        repo_path = self._repo_path(repo)
        results: list[BranchInfo] = []
        seen: set[str] = set()
        page = 1
        while True:
            rows = await self._get_json(
                f'{repo_path}/branches',
                params={'page': page, 'limit': _BRANCH_PAGE_LIMIT},
            )
            if not isinstance(rows, list):
                raise InvalidProviderResponse()
            if not rows:
                return results
            for row in rows:
                info = _parse_branch(row)
                # 重复条目也可能意味着上游忽略 page，及时终止以免无限翻页。
                if info.name in seen:
                    raise InvalidProviderResponse()
                seen.add(info.name)
                results.append(info)
            # 服务端可能将 limit 限制得更小，因此不能用短页判断结束。
            page += 1

    async def list_files(self, repo: str, ref: str, path: str = '') -> list[FileEntry]:
        """按提交版本读取单个目录；path 为空表示根目录，结果不包含后代目录中的文件。"""
        if not valid_commit(ref) or (path != '' and not valid_relative_path(path)):
            raise InvalidProviderResponse()
        repository_path = self._repo_path(repo)
        # 保留目录层级的 /，编码中文、空格、# 等字符；ref 始终使用固定提交版本。
        suffix = f'/{quote(path, safe="/")}' if path else ''
        rows = await self._get_json(
            f'{repository_path}/contents{suffix}',
            params={'ref': ref},
            not_found=RepositoryFileNotFound,
        )
        # 文件/链接返回对象，拒绝并丢弃其中内容，不透传给调用方。
        if isinstance(rows, dict) and rows.get('type') in ('file', 'symlink', 'submodule'):
            raise RepositoryNotDirectory(path=path)
        if not isinstance(rows, list):
            raise InvalidProviderResponse()
        seen: set[str] = set()
        entries: list[FileEntry] = []
        for row in rows:
            if not isinstance(row, dict) or not valid_relative_path(row.get('path')):
                raise InvalidProviderResponse()
            filename = row['path']
            parent, _, name = filename.rpartition('/')
            # 服务端校验目录边界：parent 必须恰好等于当前目录，
            # 拒绝越界条目、深层后代和重复路径。
            if parent != path or row.get('name') != name or filename in seen:
                raise InvalidProviderResponse()
            seen.add(filename)
            kind = row.get('type')
            if kind == 'dir':
                # 目录不计算递归大小或文件数，避免列表查询再次触发全量扫描。
                entries.append(FileEntry(name=name, path=filename, is_directory=True))
            elif kind == 'file':
                size = row.get('size')
                # Python 的 bool 是 int 子类，这里使用精确类型检查排除布尔值。
                if type(size) is not int or size < 0:
                    raise InvalidProviderResponse()
                entries.append(
                    FileEntry(
                        name=name,
                        path=filename,
                        is_directory=False,
                        size=size,
                        git_sha=_parse_blob_sha(row),
                    )
                )
            elif kind not in ('symlink', 'submodule'):
                raise InvalidProviderResponse()
        # 固定为目录优先、同类按名称排序，避免调用方依赖 Gitea 的原始返回顺序。
        return sorted(entries, key=lambda entry: (not entry.is_directory, entry.name))

    async def list_files_recursive(self, repo: str, ref: str) -> list[FileEntry] | None:
        """返回扁平 commit 文件树；服务端截断时返回 None 以回退逐目录遍历。"""
        if not valid_commit(ref):
            raise InvalidProviderResponse()
        repository_path = self._repo_path(repo)
        payload = await self._get_json(
            f'{repository_path}/git/trees/{quote(ref, safe="")}',
            params={'recursive': 'true'},
            not_found=RepositoryFileNotFound,
        )
        if not isinstance(payload, dict):
            raise InvalidProviderResponse()
        if payload.get('truncated') is True:
            return None
        if payload.get('truncated') is not False:
            raise InvalidProviderResponse()
        rows = payload.get('tree')
        if rows is None and type(payload.get('total_count')) is int and payload['total_count'] == 0:
            # Gitea 对空树编码为 tree: null、total_count: 0，而非空 JSON 数组。
            return []
        if not isinstance(rows, list):
            raise InvalidProviderResponse()
        entries: list[FileEntry] = []
        seen: set[str] = set()
        directories: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or not valid_relative_path(row.get('path')):
                raise InvalidProviderResponse()
            filename = row['path']
            if filename in seen:
                raise InvalidProviderResponse()
            seen.add(filename)
            parts = filename.split('/')
            directories.update('/'.join(parts[:index]) for index in range(1, len(parts)))
            kind = row.get('type')
            if kind == 'tree':
                directories.add(filename)
                continue
            if kind == 'commit':
                continue
            if kind != 'blob' or row.get('mode') not in ('100644', '100755', '120000'):
                raise InvalidProviderResponse()
            if row['mode'] == '120000':
                continue
            size = row.get('size')
            if type(size) is not int or size < 0:
                raise InvalidProviderResponse()
            entries.append(
                FileEntry(
                    name=filename.rsplit('/', 1)[-1],
                    path=filename,
                    is_directory=False,
                    size=size,
                    git_sha=_parse_blob_sha(row),
                )
            )

        def order(entry: FileEntry) -> tuple[tuple[int, str], ...]:
            parts = entry.path.split('/')
            return tuple(
                (0 if '/'.join(parts[:index]) in directories else 1, part) for index, part in enumerate(parts, start=1)
            )

        return sorted(entries, key=order)

    def file_download_url(self, repo: str, commit: str, path: str) -> tuple[str, dict[str, str]]:
        """组装 raw 下载地址与请求头。

        地址恒在配置的 base_url 之下；调用方（downloader）对跨源地址不发送这些头。
        请求头携带 raw_user_agent（默认 git/2.40.0 前缀）：InMind 网关按 UA
        分流，非 git 客户端 UA 可能被路由到错误后端（与 LFS 的 S3 同款约束）。
        """
        repository_path = self._repo_path(repo)
        if not valid_commit(commit) or not valid_relative_path(path):
            raise InvalidProviderResponse()
        quoted = quote(path, safe='/')
        url = f'{self._base}/api/v1/repos/{repository_path}/raw/{quoted}?ref={commit}'
        return url, {**self._headers(), 'User-Agent': self._raw_ua}
