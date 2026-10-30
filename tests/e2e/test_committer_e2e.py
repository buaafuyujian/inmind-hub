"""提交器真实 Gitea e2e 测试（C14）。

非破坏性约定（设计评审确认，docs/dev/commit-plan.md C14）：

- 成功路径的写入全部落在专用分支 ``committer-e2e/{uuid8}``，fixture 在
  测试结束后用 REST 删除该分支，仓库回到测试前状态；
- 保护分支用例复用既有 ``spike/protected``：提交器的覆盖语义是非快进
  更新，预期被服务端拒绝（C13 spike 实测 ref_status="pre-receive hook
  declined"），不会留下写入；若服务端配置变更导致推送意外成功，
  测试会立即把分支头推送回原值再 fail，绝不留下脏数据；
- 默认分支用例先检查保护状态，未受保护时验证父提交并在 finally 中恢复原 HEAD。

环境（缺失则整个模块 skip，不产生任何网络访问）::

    INMIND_HUB_BASE_URL   Gitea 地址，如 http://172.19.69.113:3001
    INMIND_HUB_TOKEN      访问令牌

可选::

    INMIND_HUB_E2E_REPO   测试仓库（默认 fyjuser/fyj-test）
"""

from __future__ import annotations

import os
import uuid
from urllib.parse import quote

import httpx
import pytest
from dulwich.client import get_transport_and_path

from inmind_hub.committer import (
    CommitRequest,
    DulwichCommitter,
    GitattributesPolicy,
    TreeFile,
)
from inmind_hub.config import DEFAULT_LFS_PATTERNS, HubConfig
from inmind_hub.errors import GiteaPushRejected
from inmind_hub.http import DEFAULT_USER_AGENT

pytestmark = pytest.mark.e2e

REPO_ENV = 'INMIND_HUB_E2E_REPO'
PROTECTED_BRANCH = 'spike/protected'

pytest.skip(
    '需要真实 Gitea 环境：设置 INMIND_HUB_BASE_URL 与 INMIND_HUB_TOKEN',
    allow_module_level=True,
) if not (os.environ.get('INMIND_HUB_BASE_URL') and os.environ.get('INMIND_HUB_TOKEN')) else None


# ---------------------------------------------------------------------------
# fixture 与 REST 辅助
# ---------------------------------------------------------------------------


@pytest.fixture(scope='module')
def config() -> HubConfig:
    """已 resolve 的 HubConfig（提交器要求 base_url 与超时已就绪）。"""
    return HubConfig(
        base_url=os.environ['INMIND_HUB_BASE_URL'],
        token=os.environ['INMIND_HUB_TOKEN'],
    ).resolve()


@pytest.fixture(scope='module')
def repo() -> str:
    """测试仓库（默认 fyjuser/fyj-test，可用环境变量覆盖）。"""
    return os.environ.get(REPO_ENV, 'fyjuser/fyj-test')


def _headers(config: HubConfig) -> dict:
    # UA 必须带 git/ 前缀：InMind 网关按 UA 分流，httpx 默认 UA 会被路由到前端 SPA
    return {'Authorization': f'token {config.token}', 'User-Agent': DEFAULT_USER_AGENT}


def _rest(config: HubConfig, method: str, path: str) -> httpx.Response:
    """Gitea REST 直连（与 _RestRepoApi 相同的 token 头约定）。"""
    url = f'{config.base_url.rstrip("/")}{path}'
    with httpx.Client(timeout=30) as client:
        return client.request(method, url, headers=_headers(config))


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
    """专用测试分支 committer-e2e/{uuid8}：测试结束即删，不留残留。"""
    branch = f'committer-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    quoted = quote(repo, safe='/')
    _rest(config, 'DELETE', f'/api/v1/repos/{quoted}/branches/{quote(branch, safe="")}').raise_for_status()


def _request(repo: str, branch: str, files: tuple[TreeFile, ...], message: str = 'e2e commit') -> CommitRequest:
    """组装一次提交请求；policy 固定 AUTO，与上传链路的默认路径一致。"""
    return CommitRequest(
        repo=repo,
        branch=branch,
        files=files,
        message=message,
        author_name='inmind-hub e2e',
        author_email='e2e@inmind-hub.local',
        policy=GitattributesPolicy.AUTO,
    )


def _force_reset_branch(config: HubConfig, repo: str, branch: str, head_sha: str) -> None:
    """把分支强制指回 head_sha（对象已在服务端，发空 pack 即可）。

    仅用于 e2e 的防御性回滚：正常路径下保护分支的推送会被服务端拒绝，
    只有保护规则被意外放宽时才需要把分支头推回原值。
    """
    url = f'{config.base_url.rstrip("/")}/{repo}'
    client, path = get_transport_and_path(url, username='inmind-hub', password=config.token or '')
    ref = f'refs/heads/{branch}'.encode()

    def update_refs(refs: dict) -> dict:
        # old 由客户端从服务端通告自动填入；new 指向服务端已有的旧对象
        return {ref: head_sha.encode()}

    def generate_pack_data(have, want, ofs_delta=True, progress=None):
        # 没有新对象：ref 更新不携带任何对象数据
        return 0, iter(())

    client.send_pack(path.encode(), update_refs, generate_pack_data)


# ---------------------------------------------------------------------------
# 用例 1：新建分支 + AUTO .gitattributes，REST 交叉验证
# ---------------------------------------------------------------------------


def test_create_branch_and_verify_via_rest(config, repo, temp_branch):
    """提交到不存在的分支 → created=True，服务端逐项验证内容与提交。"""
    files = (
        TreeFile('data/a.json', b'{"x": 1}\n'),
        TreeFile('README.md', b'# e2e\n'),
    )
    outcome = DulwichCommitter(config).commit(_request(repo, temp_branch, files))

    assert outcome.created is True
    assert outcome.base_commit is None
    # 服务端视角：分支头必须等于 SDK 返回的新提交
    assert _branch_head(config, repo, temp_branch) == outcome.commit_sha
    # 文件内容逐项交叉验证（raw 端点走服务端读路径，与推送路径独立）
    assert _raw_file(config, repo, temp_branch, 'data/a.json').content == b'{"x": 1}\n'
    assert _raw_file(config, repo, temp_branch, 'README.md').content == b'# e2e\n'
    # AUTO 策略：根 .gitattributes 由 SDK 生成，至少包含内置 LFS pattern 之一
    gitattributes = _raw_file(config, repo, temp_branch, '.gitattributes').content
    assert any(pattern.encode() in gitattributes for pattern in DEFAULT_LFS_PATTERNS)


# ---------------------------------------------------------------------------
# 用例 2：同分支二次提交 = 整体覆盖（不保留旧文件）
# ---------------------------------------------------------------------------


def test_second_commit_overwrites_branch(config, repo, temp_branch):
    """已存在分支 → created=False；旧文件消失，分支头指向新提交。"""
    committer = DulwichCommitter(config)
    first = committer.commit(_request(repo, temp_branch, (TreeFile('old.txt', b'old\n'),)))
    assert first.created is True

    second = committer.commit(_request(repo, temp_branch, (TreeFile('new.txt', b'new\n'),), message='overwrite'))
    assert second.created is False
    # 已存在分支延续目标分支历史：第二次提交的父提交是第一次提交。
    assert second.base_commit == first.commit_sha
    assert _branch_head(config, repo, temp_branch) == second.commit_sha
    assert _raw_file(config, repo, temp_branch, 'new.txt').content == b'new\n'
    # 整体覆盖语义：旧文件必须消失
    assert _raw_file(config, repo, temp_branch, 'old.txt').status_code == 404


# ---------------------------------------------------------------------------
# 用例 3：默认分支保留父提交（确认未受保护，结束时恢复原 HEAD）
# ---------------------------------------------------------------------------


def test_default_branch_commit_and_restore(config, repo):
    resp = _rest(config, 'GET', f'/api/v1/repos/{quote(repo, safe="/")}')
    resp.raise_for_status()
    default_branch = resp.json()['default_branch']
    branch_info = _rest(
        config, 'GET', f'/api/v1/repos/{quote(repo, safe="/")}/branches/{quote(default_branch, safe="")}'
    )
    branch_info.raise_for_status()
    if branch_info.json().get('protected', False):
        pytest.skip('默认分支受保护，不在真实环境执行写入/恢复测试')

    original_head = _branch_head(config, repo, default_branch)
    try:
        outcome = DulwichCommitter(config).commit(
            _request(
                repo,
                default_branch,
                (TreeFile('default-branch-e2e.txt', b'temporary\n'),),
                message='e2e default branch',
            )
        )
        assert outcome.created is False
        assert outcome.base_commit == original_head
        assert _branch_head(config, repo, default_branch) == outcome.commit_sha
        commit_resp = _rest(config, 'GET', f'/api/v1/repos/{quote(repo, safe="/")}/git/commits/{outcome.commit_sha}')
        commit_resp.raise_for_status()
        assert commit_resp.json()['parents'][0]['sha'] == original_head
    finally:
        if _branch_head(config, repo, default_branch) != original_head:
            _force_reset_branch(config, repo, default_branch, original_head)
        assert _branch_head(config, repo, default_branch) == original_head


# ---------------------------------------------------------------------------
# 用例 4：保护分支拒绝（预期 GiteaPushRejected，服务端不留写入）
# ---------------------------------------------------------------------------


def test_protected_branch_push_rejected(config, repo):
    """保护分支写入 → spike/protected 应被服务端拒绝。

    C13 spike 实测映射：ref_status="pre-receive hook declined"，
    SDK 层归类为 GiteaPushRejected。若未来保护规则被放宽导致推送
    意外成功，这里会立即把分支头推回原值再 fail，绝不留下脏数据。
    """
    original_head = _branch_head(config, repo, PROTECTED_BRANCH)
    try:
        DulwichCommitter(config).commit(_request(repo, PROTECTED_BRANCH, (TreeFile('blocked.txt', b'x\n'),)))
    except GiteaPushRejected:
        return  # 预期路径：服务端拒绝了分支写入

    # —— 意外路径：服务端接受了推送 ——
    try:
        _force_reset_branch(config, repo, PROTECTED_BRANCH, original_head)
    except Exception as restore_err:  # noqa: BLE001
        pytest.fail(f'保护分支未被拒绝且回滚失败，请人工检查 {PROTECTED_BRANCH} 分支头: {restore_err}')
    pytest.fail('服务端接受了受保护分支的写入，保护规则可能已被修改')
