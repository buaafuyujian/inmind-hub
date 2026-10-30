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
from urllib.parse import quote

import httpx
import pytest

from inmind_hub.config import HubConfig
from inmind_hub.http import DEFAULT_USER_AGENT
from inmind_hub.sync import download as sync_download
from inmind_hub.sync import upload as sync_upload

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


def _headers(config: HubConfig) -> dict:
    # UA 必须带 git/ 前缀：InMind 网关按 UA 分流，httpx 默认 UA 会被路由到前端 SPA
    return {'Authorization': f'token {config.token}', 'User-Agent': DEFAULT_USER_AGENT}


def _rest(config: HubConfig, method: str, path: str, **kwargs: object) -> httpx.Response:
    """Gitea REST 直连（与提交器 e2e 同一 token 头约定）。"""
    url = f'{config.base_url.rstrip("/")}{path}'
    with httpx.Client(timeout=30) as client:
        return client.request(method, url, headers=_headers(config), **kwargs)


def _branch_head(config: HubConfig, repo: str, branch: str) -> str:
    """REST 读取分支头提交 SHA（服务端视角的交叉验证基准）。"""
    quoted = quote(repo, safe='/')
    resp = _rest(config, 'GET', f'/api/v1/repos/{quoted}/branches/{quote(branch, safe="")}')
    resp.raise_for_status()
    return resp.json()['commit']['id']


def _raw_file(config: HubConfig, repo: str, branch: str, path: str) -> httpx.Response:
    """REST raw 端点读取分支上的文件（404 由调用方按语义处理）。"""
    quoted = quote(repo, safe='/')
    return _rest(
        config,
        'GET',
        f'/api/v1/repos/{quoted}/raw/{quote(path)}?ref={quote(branch, safe="")}',
    )


@pytest.fixture()
def temp_branch(config: HubConfig, repo: str):
    """专用测试分支 upload-e2e/{uuid8}：测试结束即删，不留残留。"""
    branch = f'upload-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    quoted = quote(repo, safe='/')
    _rest(config, 'DELETE', f'/api/v1/repos/{quoted}/branches/{quote(branch, safe="")}').raise_for_status()


@pytest.fixture()
def temp_lfs_branch(config: HubConfig, lfs_repo: str):
    """LFS 仓库上的专用测试分支（独立 fixture：仓库不同，删除目标也不同）。"""
    branch = f'upload-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    quoted = quote(lfs_repo, safe='/')
    _rest(config, 'DELETE', f'/api/v1/repos/{quoted}/branches/{quote(branch, safe="")}').raise_for_status()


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
        mode='replace',
    )

    assert outcome.branch_created is True
    assert outcome.uploaded == 0 and outcome.bytes_sent == 0  # 无 LFS 实体
    # 服务端视角：分支头必须等于 SDK 返回的新提交
    assert _branch_head(config, repo, temp_branch) == outcome.commit_sha
    # 文件内容逐项交叉验证（raw 端点走服务端读路径，与推送路径独立）
    assert _raw_file(config, repo, temp_branch, 'README.md').content == b'# upload e2e\n'
    assert _raw_file(config, repo, temp_branch, 'data/records.jsonl').content == b'{"a": 1}\n{"a": 2}\n'

    # 二次上传：完整替换文件树，父提交为第一次提交
    second = sync_upload(
        config,
        repo,
        temp_branch,
        {'README.md': readme},
        message=f'{MESSAGE} (overwrite)',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='replace',
    )
    assert second.branch_created is False
    assert second.base_commit == outcome.commit_sha
    assert _branch_head(config, repo, temp_branch) == second.commit_sha
    assert _raw_file(config, repo, temp_branch, 'README.md').status_code == 200
    assert _raw_file(config, repo, temp_branch, 'data/records.jsonl').status_code == 404

    downloaded = sync_download(config, repo, temp_branch, tmp_path / 'downloaded-small')
    by_path = {item.path: item for item in downloaded}
    assert by_path['README.md'].local == tmp_path / 'downloaded-small' / 'README.md'
    assert by_path['README.md'].local.read_bytes() == readme.read_bytes()
    assert 'data/records.jsonl' not in by_path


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
        mode='replace',
    )

    assert outcome.uploaded == 1
    assert outcome.skipped == 0
    assert outcome.bytes_sent == len(content)
    assert _branch_head(config, lfs_repo, temp_lfs_branch) == outcome.commit_sha

    # 分支上的文件必须是 LFS pointer 文本（而不是实体原文）
    pointer = (f'version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(content)}\n').encode()
    assert _raw_file(config, lfs_repo, temp_lfs_branch, 'images/sample.png').content == pointer

    # 实体真实落地：LFS verify 端点（git-lfs 规范路由，非 /api/v1）对
    # {oid, size} 返回 200；对象不存在时 Gitea 返回 404。
    headers = _headers(config)
    headers['Content-Type'] = 'application/vnd.git-lfs+json'
    # Gitea 1.24 的 LFS 媒体类型校验要求 Accept 同媒型，缺一即 415
    # （实测探明；SDK 传输层不需要是因为 Gitea 上传不返回 verify action）。
    headers['Accept'] = 'application/vnd.git-lfs+json'
    url = f'{config.base_url.rstrip("/")}/{lfs_repo}/info/lfs/verify'
    with httpx.Client(timeout=30) as client:
        resp = client.post(url, headers=headers, json={'oid': oid, 'size': len(content)})
    assert resp.status_code == 200, f'LFS 实体未落地: {resp.status_code} {resp.text}'

    downloaded = sync_download(config, lfs_repo, temp_lfs_branch, tmp_path / 'downloaded-lfs')
    by_path = {item.path: item for item in downloaded}
    local_image = by_path['images/sample.png'].local
    assert local_image == tmp_path / 'downloaded-lfs' / 'images' / 'sample.png'
    assert local_image.read_bytes() == content
