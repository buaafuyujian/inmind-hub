"""GiteaProvider 契约测试：pytest-httpserver 模拟 Gitea REST。

覆盖 C06 验收：分支分页、空 path 根目录、目录/文件类型区分、
响应逐条校验、错误映射、raw URL 组装、凭证头发送。
"""

from __future__ import annotations

import re
from urllib.parse import quote

import pytest
from werkzeug import Request, Response

from inmind_hub.config import DEFAULT_RAW_USER_AGENT, HubConfig
from inmind_hub.errors import (
    DatasetRepositoryNotFound,
    GiteaAuthenticationError,
    GiteaFileNotFound,
    GiteaInvalidResponse,
    GiteaNotDirectory,
    GiteaPermissionDenied,
    InmindHubRetryExhausted,
)
from inmind_hub.providers import BranchInfo, FileEntry, GiteaProvider, RepoProvider

SHA = 'a' * 40
SHA256 = 'b' * 64
REPO = 'owner/repo'
API = '/api/v1/repos/owner/repo'


def make_config(httpserver, token='secret-token', **kwargs):
    return HubConfig(base_url=httpserver.url_for('/'), token=token, **kwargs).resolve(env={})


def branch_row(name, sha=SHA):
    return {'name': name, 'commit': {'id': sha, 'message': 'x'}}


# ---------------------------------------------------------------------------
# list_branches
# ---------------------------------------------------------------------------


async def test_get_branch_uses_single_branch_endpoint(httpserver):
    httpserver.expect_request(f'{API}/branches/feature/data').respond_with_json(branch_row('feature/data'))
    async with GiteaProvider(make_config(httpserver)) as provider:
        assert await provider.get_branch(REPO, 'feature/data') == BranchInfo(name='feature/data', commit=SHA)


async def test_get_branch_rejects_mismatched_response(httpserver):
    httpserver.expect_request(f'{API}/branches/main').respond_with_json(branch_row('other'))
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.get_branch(REPO, 'main')


async def test_list_branches_single_page(httpserver):
    httpserver.expect_request(f'{API}/branches', query_string={'page': '1', 'limit': '50'}).respond_with_json(
        [branch_row('main'), branch_row('dev', SHA256)]
    )
    # 短页不代表结束（服务端可能截断 limit），必须以空页终止分页。
    httpserver.expect_request(f'{API}/branches', query_string={'page': '2', 'limit': '50'}).respond_with_json([])
    async with GiteaProvider(make_config(httpserver)) as provider:
        assert await provider.list_branches(REPO) == [
            BranchInfo(name='main', commit=SHA),
            BranchInfo(name='dev', commit=SHA256),
        ]


async def test_list_branches_paginates_until_empty_page(httpserver):
    page1 = [branch_row(f'b{i:02d}') for i in range(50)]
    page2 = [branch_row('tail-1'), branch_row('tail-2')]
    httpserver.expect_request(f'{API}/branches', query_string={'page': '1', 'limit': '50'}).respond_with_json(page1)
    httpserver.expect_request(f'{API}/branches', query_string={'page': '2', 'limit': '50'}).respond_with_json(page2)
    httpserver.expect_request(f'{API}/branches', query_string={'page': '3', 'limit': '50'}).respond_with_json([])
    async with GiteaProvider(make_config(httpserver)) as provider:
        branches = await provider.list_branches(REPO)
    assert len(branches) == 52
    assert branches[-1] == BranchInfo(name='tail-2', commit=SHA)


async def test_list_branches_duplicate_name_rejected(httpserver):
    # 上游忽略 page 参数时，翻页会重复返回同一批分支；必须及时终止而不是无限翻页。
    httpserver.expect_request(f'{API}/branches', query_string={'page': '1', 'limit': '50'}).respond_with_json(
        [branch_row('main')]
    )
    httpserver.expect_request(f'{API}/branches', query_string={'page': '2', 'limit': '50'}).respond_with_json(
        [branch_row('main')]
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_branches(REPO)


async def test_list_branches_non_list_response_rejected(httpserver):
    httpserver.expect_request(f'{API}/branches').respond_with_json({'name': 'main'})
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_branches(REPO)


async def test_list_branches_bad_row_rejected(httpserver):
    # 缺少 commit.id 的行不可信。
    httpserver.expect_request(f'{API}/branches').respond_with_json([{'name': 'main'}])
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_branches(REPO)


async def test_list_branches_short_sha_rejected(httpserver):
    httpserver.expect_request(f'{API}/branches').respond_with_json([branch_row('main', sha='abc123')])
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_branches(REPO)


# ---------------------------------------------------------------------------
# list_files
# ---------------------------------------------------------------------------


async def test_list_files_root_empty_path(httpserver):
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json(
        [
            {'name': 'images', 'path': 'images', 'type': 'dir'},
            {'name': 'a.txt', 'path': 'a.txt', 'type': 'file', 'size': 3, 'sha': SHA},
        ]
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        entries = await provider.list_files(REPO, SHA, '')
    # 目录优先，同类按名称排序。
    assert entries == [
        FileEntry(name='images', path='images', is_directory=True),
        FileEntry(name='a.txt', path='a.txt', is_directory=False, size=3, git_sha=SHA),
    ]


async def test_list_files_subdirectory_quoted(httpserver):
    subdir = '数据/图 1'
    seen: dict[str, str] = {}

    def handler(request: Request) -> Response:
        # 断言在服务端线程外的测试主体中进行。
        seen['path'] = request.path
        payload = [
            {'name': '样 本#1.png', 'path': f'{subdir}/样 本#1.png', 'type': 'file', 'size': 7, 'sha': SHA.upper()}
        ]
        import json

        return Response(
            response=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            content_type='application/json; charset=utf-8',
        )

    # httpx 会把 percent-encoded 的 UTF-8 序列规范化回原始字符，服务端（werkzeug）
    # 再整体解码一次，因此这里用正则匹配并对解码后的路径做断言。
    httpserver.expect_request(re.compile(rf'{API}/contents/'), query_string={'ref': SHA}).respond_with_handler(handler)
    async with GiteaProvider(make_config(httpserver)) as provider:
        entries = await provider.list_files(REPO, SHA, subdir)
    # 请求路径解码后必须等于子目录（目录层级保留 /）。
    assert seen['path'] == f'{API}/contents/{subdir}'
    assert entries == [
        FileEntry(name='样 本#1.png', path=f'{subdir}/样 本#1.png', is_directory=False, size=7, git_sha=SHA)
    ]


async def test_list_files_skips_symlink_and_submodule(httpserver):
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json(
        [
            {'name': 'link', 'path': 'link', 'type': 'symlink'},
            {'name': 'sub', 'path': 'sub', 'type': 'submodule'},
            {'name': 'real.txt', 'path': 'real.txt', 'type': 'file', 'size': 1, 'sha': SHA},
        ]
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        entries = await provider.list_files(REPO, SHA)
    assert entries == [FileEntry(name='real.txt', path='real.txt', is_directory=False, size=1, git_sha=SHA)]


async def test_list_files_unknown_type_rejected(httpserver):
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json(
        [{'name': 'x', 'path': 'x', 'type': 'gitlink'}]
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_files(REPO, SHA)


async def test_list_files_no_extension_filtering(httpserver):
    # C06 契约：SDK 不过滤扩展名，SUPPORTED_EXTENSIONS 由调用方注入。
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json(
        [
            {'name': 'note.txt', 'path': 'note.txt', 'type': 'file', 'size': 5, 'sha': SHA},
            {'name': 'model.bin', 'path': 'model.bin', 'type': 'file', 'size': 9, 'sha': SHA256},
        ]
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        entries = await provider.list_files(REPO, SHA)
    assert [entry.name for entry in entries] == ['model.bin', 'note.txt']


async def test_list_files_path_is_file_raises_not_directory(httpserver):
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json(
        {'name': 'a.txt', 'path': 'a.txt', 'type': 'file', 'size': 3, 'sha': SHA}
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaNotDirectory):
            await provider.list_files(REPO, SHA)


async def test_list_files_404_maps_to_file_not_found(httpserver):
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json(
        {'message': 'Not Found'}, status=404
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaFileNotFound):
            await provider.list_files(REPO, SHA)


async def test_repo_level_404_maps_to_repository_not_found(httpserver):
    httpserver.expect_request(f'{API}/branches', query_string={'page': '1', 'limit': '50'}).respond_with_json(
        {'message': 'Not Found'}, status=404
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(DatasetRepositoryNotFound):
            await provider.list_branches(REPO)


async def test_list_files_boundary_violation_rejected(httpserver):
    # 服务端返回的后代路径不属于当前目录，拒绝越界条目。
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json(
        [{'name': 'deep.txt', 'path': 'sub/deep.txt', 'type': 'file', 'size': 1, 'sha': SHA}]
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_files(REPO, SHA)


async def test_list_files_duplicate_path_rejected(httpserver):
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json(
        [
            {'name': 'a.txt', 'path': 'a.txt', 'type': 'file', 'size': 1, 'sha': SHA},
            {'name': 'a.txt', 'path': 'a.txt', 'type': 'file', 'size': 1, 'sha': SHA},
        ]
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_files(REPO, SHA)


async def test_list_files_bool_size_rejected(httpserver):
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json(
        [{'name': 'a.txt', 'path': 'a.txt', 'type': 'file', 'size': True, 'sha': SHA}]
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_files(REPO, SHA)


@pytest.mark.parametrize('blob_sha', [None, 'not-a-sha'])
async def test_list_files_invalid_blob_sha_rejected(httpserver, blob_sha):
    row = {'name': 'a.txt', 'path': 'a.txt', 'type': 'file', 'size': 1}
    if blob_sha is not None:
        row['sha'] = blob_sha
    httpserver.expect_request(f'{API}/contents', query_string={'ref': SHA}).respond_with_json([row])
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_files(REPO, SHA)


async def test_list_files_invalid_ref_rejected_locally(httpserver):
    # 非法提交哈希在发起请求前被拒绝。
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_files(REPO, 'main')


async def test_list_files_invalid_path_rejected_locally(httpserver):
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_files(REPO, SHA, '../escape')


async def test_invalid_repo_rejected_locally(httpserver):
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_branches('not-a-repo')
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_branches('a/b/c')


# ---------------------------------------------------------------------------
# 错误映射
# ---------------------------------------------------------------------------


async def test_401_maps_to_authentication_error(httpserver):
    httpserver.expect_request(f'{API}/branches').respond_with_json({}, status=401)
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaAuthenticationError):
            await provider.list_branches(REPO)


async def test_403_maps_to_permission_denied(httpserver):
    httpserver.expect_request(f'{API}/branches').respond_with_json({}, status=403)
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaPermissionDenied):
            await provider.list_branches(REPO)


async def test_500_maps_to_gitea_error(httpserver):
    httpserver.expect_request(f'{API}/branches').respond_with_json({}, status=500)
    async with GiteaProvider(make_config(httpserver, max_retries=0)) as provider:
        with pytest.raises(InmindHubRetryExhausted) as info:
            await provider.list_branches(REPO)
    assert info.value.status_code == 500


# ---------------------------------------------------------------------------
# 凭证头
# ---------------------------------------------------------------------------


async def test_token_sent_as_authorization_header(httpserver):
    seen: dict[str, str | None] = {}

    def handler(request: Request) -> Response:
        seen['auth'] = request.headers.get('Authorization')
        return Response(response='[]', content_type='application/json')

    httpserver.expect_request(f'{API}/branches').respond_with_handler(handler)
    async with GiteaProvider(make_config(httpserver, token='tk-123')) as provider:
        await provider.list_branches(REPO)
    assert seen['auth'] == 'token tk-123'


async def test_anonymous_request_omits_authorization_header(httpserver):
    seen: dict[str, str | None] = {}

    def handler(request: Request) -> Response:
        seen['auth'] = request.headers.get('Authorization')
        return Response(response='[]', content_type='application/json')

    httpserver.expect_request(f'{API}/branches').respond_with_handler(handler)
    async with GiteaProvider(make_config(httpserver, token=None)) as provider:
        await provider.list_branches(REPO)
    assert seen['auth'] is None


# ---------------------------------------------------------------------------
# file_download_url
# ---------------------------------------------------------------------------


def test_file_download_url_assembly(httpserver):
    provider = GiteaProvider(make_config(httpserver, token='tk-9'))
    url, headers = provider.file_download_url(REPO, SHA, '数据/样 本#1.bin')
    expected_path = f'{API}/raw/{quote("数据/样 本#1.bin", safe="/")}?ref={SHA}'
    assert url == httpserver.url_for(expected_path)
    # raw 下载头：凭证 + raw_user_agent（网关按 UA 分流，默认 git/ 前缀）。
    assert headers == {'Authorization': 'token tk-9', 'User-Agent': DEFAULT_RAW_USER_AGENT}
    # 地址恒在配置的 base_url 之下（同源），凭证发送策略由 downloader 决定。


def test_file_download_url_anonymous(httpserver):
    provider = GiteaProvider(make_config(httpserver, token=None))
    _, headers = provider.file_download_url(REPO, SHA, 'a.txt')
    # 匿名访问不携带凭证，但 UA 始终携带（网关分流与是否认证无关）。
    assert headers == {'User-Agent': DEFAULT_RAW_USER_AGENT}


def test_file_download_url_custom_user_agent(httpserver):
    # raw_user_agent 配置化：网关策略变化时无需改代码。
    provider = GiteaProvider(make_config(httpserver, raw_user_agent='git/9.9.9 (custom)'))
    _, headers = provider.file_download_url(REPO, SHA, 'a.txt')
    assert headers['User-Agent'] == 'git/9.9.9 (custom)'


def test_file_download_url_validates_arguments(httpserver):
    provider = GiteaProvider(make_config(httpserver))
    with pytest.raises(GiteaInvalidResponse):
        provider.file_download_url(REPO, 'main', 'a.txt')
    with pytest.raises(GiteaInvalidResponse):
        provider.file_download_url(REPO, SHA, '../escape')
    with pytest.raises(GiteaInvalidResponse):
        provider.file_download_url('bad-repo', SHA, 'a.txt')


def test_provider_satisfies_protocol(httpserver):
    provider = GiteaProvider(make_config(httpserver))
    assert isinstance(provider, RepoProvider)


async def test_list_files_recursive_filters_special_entries_and_orders(httpserver):
    httpserver.expect_request(f'{API}/git/trees/{SHA}', query_string={'recursive': 'true'}).respond_with_json(
        {
            'sha': SHA,
            'tree': [
                {'path': 'root.txt', 'mode': '100644', 'type': 'blob', 'size': 4, 'sha': SHA},
                {'path': 'data', 'mode': '040000', 'type': 'tree'},
                {'path': 'data/a.bin', 'mode': '100644', 'type': 'blob', 'size': 8, 'sha': SHA256},
                {'path': 'data/link', 'mode': '120000', 'type': 'blob', 'size': 1},
                {'path': 'vendor', 'mode': '160000', 'type': 'commit'},
            ],
            'truncated': False,
        }
    )
    async with GiteaProvider(make_config(httpserver, max_retries=0)) as provider:
        entries = await provider.list_files_recursive(REPO, SHA)
    assert entries == [
        FileEntry(name='a.bin', path='data/a.bin', is_directory=False, size=8, git_sha=SHA256),
        FileEntry(name='root.txt', path='root.txt', is_directory=False, size=4, git_sha=SHA),
    ]


async def test_list_files_recursive_missing_blob_sha_rejected(httpserver):
    httpserver.expect_request(f'{API}/git/trees/{SHA}', query_string={'recursive': 'true'}).respond_with_json(
        {
            'sha': SHA,
            'tree': [{'path': 'root.txt', 'mode': '100644', 'type': 'blob', 'size': 4}],
            'truncated': False,
        }
    )
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_files_recursive(REPO, SHA)


async def test_list_files_recursive_truncated_requests_fallback(httpserver):
    httpserver.expect_request(f'{API}/git/trees/{SHA}', query_string={'recursive': 'true'}).respond_with_json(
        {'sha': SHA, 'tree': [], 'truncated': True}
    )
    async with GiteaProvider(make_config(httpserver, max_retries=0)) as provider:
        assert await provider.list_files_recursive(REPO, SHA) is None


async def test_list_files_recursive_accepts_gitea_empty_tree_null(httpserver):
    httpserver.expect_request(f'{API}/git/trees/{SHA}', query_string={'recursive': 'true'}).respond_with_json(
        {'sha': SHA, 'tree': None, 'truncated': False, 'total_count': 0, 'page': 1}
    )
    async with GiteaProvider(make_config(httpserver, max_retries=0)) as provider:
        assert await provider.list_files_recursive(REPO, SHA) == []


@pytest.mark.parametrize(
    'payload',
    [
        {'sha': SHA, 'tree': None, 'truncated': False},
        {'sha': SHA, 'tree': None, 'truncated': False, 'total_count': 1},
        {'sha': SHA, 'tree': None, 'truncated': False, 'total_count': False},
    ],
)
async def test_list_files_recursive_rejects_unproven_null_tree(httpserver, payload):
    httpserver.expect_request(f'{API}/git/trees/{SHA}', query_string={'recursive': 'true'}).respond_with_json(payload)
    async with GiteaProvider(make_config(httpserver)) as provider:
        with pytest.raises(GiteaInvalidResponse):
            await provider.list_files_recursive(REPO, SHA)


async def test_metadata_transient_500_is_retried(httpserver):
    attempts = 0

    def handler(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return Response(response='{}', status=500, content_type='application/json')
        return Response(response='[]', content_type='application/json')

    httpserver.expect_request(f'{API}/branches').respond_with_handler(handler)
    config = make_config(httpserver, max_retries=1, backoff_base=0.001, backoff_cap=0.001)
    async with GiteaProvider(config) as provider:
        assert await provider.list_branches(REPO) == []
    assert attempts == 2
