"""上传全链路真实 Gitea e2e 测试（C15）：非 LFS 发布 + LFS 实体链路。

非破坏性约定（与 test_committer_e2e.py 同款）：

- 成功路径的写入全部落在专用分支 ``upload-e2e/{uuid8}``，fixture 在
  测试结束后用 REST 删除该分支，仓库回到测试前状态；
- 成功路径的上传分支不是默认分支；默认分支提交语义由 committer e2e
  在确认未受保护后单独验证并恢复。

用例 1（fyjuser/fyj-test）：小文件全链路 —— 扫描 → 建树 → 提交 → REST
交叉验证分支头与文件内容；二次上传验证整体覆盖语义（旧文件消失）。

用例 2（fyjuser/fyj-test-label-lfs）：LFS 实体链路 —— .png 实体经 batch
+ PUT 直传对象存储，分支上留下 pointer 文本；REST raw 读回 pointer
逐项校验，再经 LFS verify 端点确认实体真实落地。

环境（缺失则整个模块 skip，不产生任何网络访问）::

    INMIND_HUB_BASE_URL   Gitea 地址
    INMIND_HUB_TOKEN      访问令牌

可选::

    INMIND_HUB_E2E_REPO      非 LFS 测试仓库（默认 fyjuser/fyj-test）
    INMIND_HUB_E2E_LFS_REPO  LFS 测试仓库（默认 fyjuser/fyj-test-label-lfs）
"""

from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import replace
from urllib.parse import quote

import httpx
import pytest

from inmind_hub.config import HubConfig
from inmind_hub.sync import download as sync_download
from inmind_hub.sync import upload as sync_upload
from tests.e2e.support import authorized_headers, branch_head, delete_branch, raw_file, rest_request

pytestmark = pytest.mark.e2e

REPO_ENV = 'INMIND_HUB_E2E_REPO'
LFS_REPO_ENV = 'INMIND_HUB_E2E_LFS_REPO'
AUTHOR = ('inmind-hub e2e', 'e2e@inmind-hub.local')
MESSAGE = 'upload e2e (C15)'

pytest.skip(
    '需要真实 Gitea 环境：设置 INMIND_HUB_BASE_URL 与 INMIND_HUB_TOKEN',
    allow_module_level=True,
) if not (os.environ.get('INMIND_HUB_BASE_URL') and os.environ.get('INMIND_HUB_TOKEN')) else None


# ---------------------------------------------------------------------------
# fixture 与 REST 辅助
# ---------------------------------------------------------------------------


@pytest.fixture(scope='module')
def config() -> HubConfig:
    """已 resolve 的 HubConfig（编排层要求超时与 base_url 已就绪）。"""
    return HubConfig(
        base_url=os.environ['INMIND_HUB_BASE_URL'],
        token=os.environ['INMIND_HUB_TOKEN'],
    ).resolve()


@pytest.fixture(scope='module')
def repo() -> str:
    """非 LFS 全链路测试仓库。"""
    return os.environ.get(REPO_ENV, 'fyjuser/fyj-test')


@pytest.fixture(scope='module')
def lfs_repo() -> str:
    """LFS 实体链路测试仓库。"""
    return os.environ.get(LFS_REPO_ENV, 'fyjuser/fyj-test-label-lfs')


@pytest.fixture()
def temp_branch(config: HubConfig, repo: str):
    """专用测试分支 upload-e2e/{uuid8}：测试结束即删，不留残留。"""
    branch = f'upload-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, repo, branch)


@pytest.fixture()
def temp_lfs_branch(config: HubConfig, lfs_repo: str):
    """LFS 仓库上的专用测试分支（独立 fixture：仓库不同，删除目标也不同）。"""
    branch = f'upload-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, lfs_repo, branch)


def _assert_lfs_object_stored(config: HubConfig, repo: str, oid: str, size: int) -> None:
    """经服务端 verify 端点确认对象真实落地；只报告状态码，不输出响应正文或地址。"""
    headers = authorized_headers(config)
    headers['Content-Type'] = 'application/vnd.git-lfs+json'
    # Gitea 1.24 的 LFS 媒体类型校验要求 Accept 同媒型，缺一即 415。
    headers['Accept'] = 'application/vnd.git-lfs+json'
    url = f'{config.base_url.rstrip("/")}/{repo}/info/lfs/verify'
    with httpx.Client(timeout=30) as client:
        response = client.post(url, headers=headers, json={'oid': oid, 'size': size})
    assert response.status_code == 200, f'LFS 实体未落地，verify HTTP {response.status_code}'


def _commit_parents(config: HubConfig, repo: str, sha: str) -> list[str]:
    """经服务端提交接口读取父提交 SHA；只返回标识，不输出响应正文。"""
    response = rest_request(config, 'GET', f'/api/v1/repos/{quote(repo, safe="/")}/git/commits/{quote(sha, safe="")}')
    response.raise_for_status()
    return [item['sha'] for item in response.json()['parents']]


def _reachable_commits(config: HubConfig, repo: str, branch: str) -> list[str]:
    """从目标分支头沿真实提交历史读取 SHAs，用于确认旧版本已不可达。"""
    response = rest_request(
        config,
        'GET',
        f'/api/v1/repos/{quote(repo, safe="/")}/commits',
        params={'sha': branch, 'limit': 50, 'page': 1},
    )
    response.raise_for_status()
    return [item['sha'] for item in response.json()]


# ---------------------------------------------------------------------------
# 用例 1：非 LFS 小文件全链路（fyjuser/fyj-test）
# ---------------------------------------------------------------------------


def test_upload_small_files_full_chain(config, repo, temp_branch, tmp_path):
    """扫描 → 建树 → 提交 → REST 交叉验证；二次上传 = 整体覆盖。"""
    readme = tmp_path / 'README.md'
    readme.write_bytes(b'# upload e2e\n')
    records = tmp_path / 'records.jsonl'
    records.write_bytes(b'{"a": 1}\n{"a": 2}\n')

    files = {'README.md': readme, 'data/records.jsonl': records}
    outcome = sync_upload(
        config,
        repo,
        temp_branch,
        files,
        message=MESSAGE,
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
    )

    assert outcome.branch_created is True
    assert outcome.uploaded == 0 and outcome.bytes_sent == 0  # 无 LFS 实体
    # 服务端视角：分支头必须等于 SDK 返回的新提交
    assert branch_head(config, repo, temp_branch) == outcome.commit_sha
    # 文件内容逐项交叉验证（raw 端点走服务端读路径，与推送路径独立）
    assert raw_file(config, repo, temp_branch, 'README.md').content == b'# upload e2e\n'
    assert raw_file(config, repo, temp_branch, 'data/records.jsonl').content == b'{"a": 1}\n{"a": 2}\n'

    # 二次上传：完整替换文件树，父提交为第一次提交
    second = sync_upload(
        config,
        repo,
        temp_branch,
        {'README.md': readme},
        message=f'{MESSAGE} (overwrite)',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
    )
    assert second.branch_created is False
    assert second.base_commit == outcome.commit_sha
    assert branch_head(config, repo, temp_branch) == second.commit_sha
    assert raw_file(config, repo, temp_branch, 'README.md').status_code == 200
    assert raw_file(config, repo, temp_branch, 'data/records.jsonl').status_code == 404

    downloaded = sync_download(config, repo, temp_branch, tmp_path / 'downloaded-small')
    by_path = {item.path: item for item in downloaded}
    assert by_path['README.md'].local == tmp_path / 'downloaded-small' / 'README.md'
    assert by_path['README.md'].local.read_bytes() == readme.read_bytes()
    assert 'data/records.jsonl' not in by_path


def test_orphan_replaces_existing_branch_history_on_real_repo(config, repo, temp_branch, tmp_path):
    """已有分支多提交历史 → orphan 发布无父新根；相同树也不复用旧提交，旧版本不再可达。"""
    readme = tmp_path / 'README.md'
    old_file = tmp_path / 'old.txt'
    readme.write_bytes(b'# first\n')
    old_file.write_bytes(b'old only\n')
    first = sync_upload(
        config,
        repo,
        temp_branch,
        {'README.md': readme, 'old.txt': old_file},
        message=f'{MESSAGE} orphan baseline',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
    )
    readme.write_bytes(b'# current tree\n')
    second = sync_upload(
        config,
        repo,
        temp_branch,
        {'README.md': readme},
        message=f'{MESSAGE} before orphan',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
    )
    assert first.branch_created is True
    assert second.base_commit == first.commit_sha
    assert _commit_parents(config, repo, second.commit_sha) == [first.commit_sha]
    assert len(_reachable_commits(config, repo, temp_branch)) == 2

    # 即使打开同树复用，orphan 也必须创建新的无父提交；最终文件树与第二版相同。
    orphan_config = replace(config, reuse_identical_commit=True)
    orphan = sync_upload(
        orphan_config,
        repo,
        temp_branch,
        {'README.md': readme},
        message=f'{MESSAGE} orphan one',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='orphan',
    )
    assert orphan.branch_created is False
    assert orphan.base_commit is None
    assert orphan.commit_sha not in {first.commit_sha, second.commit_sha}
    assert branch_head(config, repo, temp_branch) == orphan.commit_sha
    assert _commit_parents(config, repo, orphan.commit_sha) == []
    assert _reachable_commits(config, repo, temp_branch) == [orphan.commit_sha]
    assert raw_file(config, repo, temp_branch, 'README.md').content == b'# current tree\n'
    assert raw_file(config, repo, temp_branch, 'old.txt').status_code == 404

    again = sync_upload(
        orphan_config,
        repo,
        temp_branch,
        {'README.md': readme},
        message=f'{MESSAGE} orphan two',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='orphan',
    )
    assert again.base_commit is None
    assert again.commit_sha != orphan.commit_sha
    assert branch_head(config, repo, temp_branch) == again.commit_sha
    assert _commit_parents(config, repo, again.commit_sha) == []
    assert _reachable_commits(config, repo, temp_branch) == [again.commit_sha]

    downloaded = sync_download(config, repo, temp_branch, tmp_path / 'downloaded-orphan')
    by_path = {item.path: item for item in downloaded}
    assert set(by_path) == {'README.md', '.gitattributes'}
    assert by_path['README.md'].local.read_bytes() == b'# current tree\n'


# ---------------------------------------------------------------------------
# 用例 2：LFS 实体链路（fyjuser/fyj-test-label-lfs）
# ---------------------------------------------------------------------------


def test_upload_lfs_entity_full_chain(config, lfs_repo, temp_lfs_branch, tmp_path):
    """.png 实体直传对象存储；分支上留 pointer；verify 端点确认实体落地。"""
    # 内容掺入随机因子：LFS 对象在服务端跨分支存活（删分支不删对象），
    # 固定内容会让重复运行的 batch 去重命中"服务端已有"，用例间相互独立。
    content = bytes(range(256)) * 8 + uuid.uuid4().hex.encode()
    image = tmp_path / 'sample.png'
    image.write_bytes(content)
    oid = hashlib.sha256(content).hexdigest()

    files = {'images/sample.png': image}
    outcome = sync_upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        files,
        message=MESSAGE,
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
    )

    assert outcome.uploaded == 1
    assert outcome.skipped == 0
    assert outcome.bytes_sent == len(content)
    assert branch_head(config, lfs_repo, temp_lfs_branch) == outcome.commit_sha

    # 分支上的文件必须是 LFS pointer 文本（而不是实体原文）
    pointer = (f'version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(content)}\n').encode()
    assert raw_file(config, lfs_repo, temp_lfs_branch, 'images/sample.png').content == pointer

    # 实体真实落地：LFS verify 端点（git-lfs 规范路由，非 /api/v1）对
    # {oid, size} 返回 200；对象不存在时 Gitea 返回 404。
    _assert_lfs_object_stored(config, lfs_repo, oid, len(content))

    downloaded = sync_download(config, lfs_repo, temp_lfs_branch, tmp_path / 'downloaded-lfs')
    by_path = {item.path: item for item in downloaded}
    local_image = by_path['images/sample.png'].local
    assert local_image == tmp_path / 'downloaded-lfs' / 'images' / 'sample.png'
    assert local_image.read_bytes() == content


def test_upload_lfs_reconciles_stored_object_after_response_lost(
    config, lfs_repo, temp_lfs_branch, tmp_path, monkeypatch
):
    """真实 Gitea 已保存实体但响应丢失：重询后零重发，仍完成提交和实体落地。"""
    content = bytes(range(256)) * 8 + uuid.uuid4().hex.encode()
    image = tmp_path / 'recovered.png'
    image.write_bytes(content)
    oid = hashlib.sha256(content).hexdigest()
    real_handle = httpx.AsyncHTTPTransport.handle_async_request
    lfs_puts = 0
    dropped = 0

    async def drop_first_stored_response(transport, request):
        nonlocal dropped, lfs_puts
        response = await real_handle(transport, request)
        if request.method == 'PUT' and '/info/lfs/objects/' in request.url.path:
            lfs_puts += 1
            if dropped == 0 and response.is_success:
                dropped += 1
                await response.aclose()
                # 内层传输已经拿到真实 Gitea 的成功响应，此时实体已保存；只让 SDK 丢失响应。
                raise httpx.ReadTimeout('injected response loss after storage', request=request)
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', drop_first_stored_response)
    outcome = sync_upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        {'images/recovered.png': image},
        message=f'{MESSAGE} recover lost response',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
    )

    assert dropped == 1
    assert lfs_puts == 1
    assert outcome.uploaded == 1
    assert outcome.skipped == 0
    assert outcome.bytes_sent == len(content)
    assert branch_head(config, lfs_repo, temp_lfs_branch) == outcome.commit_sha
    pointer = (f'version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(content)}\n').encode()
    assert raw_file(config, lfs_repo, temp_lfs_branch, 'images/recovered.png').content == pointer
    _assert_lfs_object_stored(config, lfs_repo, oid, len(content))
    downloaded = sync_download(config, lfs_repo, temp_lfs_branch, tmp_path / 'downloaded-recovered-lfs')
    by_path = {item.path: item for item in downloaded}
    assert by_path['images/recovered.png'].local.read_bytes() == content


def test_orphan_lfs_full_chain_on_real_repo(config, lfs_repo, temp_lfs_branch, tmp_path):
    """orphan 同样支持 LFS：旧的普通/LFS 文件不再出现在新根，新实体真实上传并可下载。"""
    old_content = bytes(range(256)) * 6 + uuid.uuid4().hex.encode()
    old_image = tmp_path / 'old.png'
    old_image.write_bytes(old_content)
    baseline = sync_upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        {'images/old.png': old_image},
        message=f'{MESSAGE} lfs before orphan',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
    )
    assert baseline.branch_created is True

    new_content = bytes(range(256)) * 7 + uuid.uuid4().hex.encode()
    new_image = tmp_path / 'new.png'
    new_image.write_bytes(new_content)
    new_oid = hashlib.sha256(new_content).hexdigest()
    orphan = sync_upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        {'images/new.png': new_image},
        message=f'{MESSAGE} lfs orphan',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='orphan',
    )
    assert orphan.branch_created is False
    assert orphan.base_commit is None
    assert orphan.uploaded == 1 and orphan.skipped == 0 and orphan.bytes_sent == len(new_content)
    assert orphan.commit_sha != baseline.commit_sha
    assert branch_head(config, lfs_repo, temp_lfs_branch) == orphan.commit_sha
    assert _commit_parents(config, lfs_repo, orphan.commit_sha) == []
    assert _reachable_commits(config, lfs_repo, temp_lfs_branch) == [orphan.commit_sha]
    assert raw_file(config, lfs_repo, temp_lfs_branch, 'images/old.png').status_code == 404
    pointer = (f'version https://git-lfs.github.com/spec/v1\noid sha256:{new_oid}\nsize {len(new_content)}\n').encode()
    assert raw_file(config, lfs_repo, temp_lfs_branch, 'images/new.png').content == pointer
    _assert_lfs_object_stored(config, lfs_repo, new_oid, len(new_content))

    downloaded = sync_download(config, lfs_repo, temp_lfs_branch, tmp_path / 'downloaded-orphan-lfs')
    by_path = {item.path: item for item in downloaded}
    assert set(by_path) == {'images/new.png', '.gitattributes'}
    assert by_path['images/new.png'].local.read_bytes() == new_content
