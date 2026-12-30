"""AUTO 属性校正的真实 Gitea/Git LFS e2e。

只写随机临时分支并删除本次分支；普通仓库不落 LFS 实体，LFS 仓库会留下
内容寻址的测试对象（与既有上传 e2e 相同，删分支不回收对象）。凭证只来自
测试进程环境，克隆子进程通过环境配置使用临时认证，不写入 URL、文件或日志。
"""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from inmind_hub.committer import CommitRequest, DulwichCommitter, GitattributesPolicy, TreeFile
from inmind_hub.config import HubConfig
from inmind_hub.lfs import build_pointer
from inmind_hub.sync import upload as sync_upload
from tests.e2e.support import branch_head, delete_branch, raw_file

pytestmark = pytest.mark.e2e

REPO_ENV = 'INMIND_HUB_E2E_REPO'
LFS_REPO_ENV = 'INMIND_HUB_E2E_LFS_REPO'
AUTHOR = ('inmind-hub e2e', 'e2e@inmind-hub.local')

pytest.skip(
    '需要真实 Gitea 环境：设置 INMIND_HUB_BASE_URL 与 INMIND_HUB_TOKEN',
    allow_module_level=True,
) if not (os.environ.get('INMIND_HUB_BASE_URL') and os.environ.get('INMIND_HUB_TOKEN')) else None


class _RedactedHubConfig(HubConfig):
    """测试失败时也不让 pytest 的 fixture 展示真实 token。"""

    def __repr__(self) -> str:
        return f'HubConfig(base_url={self.base_url!r}, token=<redacted>)'


@pytest.fixture(scope='module')
def config() -> HubConfig:
    return _RedactedHubConfig(
        base_url=os.environ['INMIND_HUB_BASE_URL'],
        token=os.environ['INMIND_HUB_TOKEN'],
        connect_timeout=10.0,
        read_timeout=60.0,
    ).resolve()


@pytest.fixture(scope='module')
def repo() -> str:
    return os.environ.get(REPO_ENV, 'fyjuser/fyj-test')


@pytest.fixture(scope='module')
def lfs_repo() -> str:
    return os.environ.get(LFS_REPO_ENV, 'fyjuser/fyj-test-label-lfs')


@pytest.fixture()
def temp_branch(config: HubConfig, repo: str):
    branch = f'gitattributes-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, repo, branch, missing_ok=True)


@pytest.fixture()
def temp_lfs_branch(config: HubConfig, lfs_repo: str):
    branch = f'gitattributes-e2e/{uuid.uuid4().hex[:8]}'
    yield branch
    delete_branch(config, lfs_repo, branch, missing_ok=True)


def _git_env(config: HubConfig) -> dict[str, str]:
    """隔离真实 Git 配置，用环境注入 HTTP 认证与内置 LFS filter。"""
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    encoded = base64.b64encode(f'inmind-hub:{config.token or ""}'.encode()).decode('ascii')
    # 认证只匹配仓库基地址；不能作为全局 header 转发给外部对象存储的签名 URL。
    auth_key = f'http.{config.base_url.rstrip("/")}/.extraHeader'
    settings = (
        (auth_key, f'Authorization: Basic {encoded}'),
        ('filter.lfs.clean', 'git-lfs clean -- %f'),
        ('filter.lfs.smudge', 'git-lfs smudge -- %f'),
        ('filter.lfs.process', 'git-lfs filter-process'),
        ('filter.lfs.required', 'true'),
    )
    env.update(
        {
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_TERMINAL_PROMPT': '0',
            'GIT_CONFIG_COUNT': str(len(settings)),
            'LC_ALL': 'C',
        }
    )
    for index, (key, value) in enumerate(settings):
        env[f'GIT_CONFIG_KEY_{index}'] = key
        env[f'GIT_CONFIG_VALUE_{index}'] = value
    return env


def _git(config: HubConfig, *args: str) -> bytes:
    """只返回成功子进程的输出；失败不携带 stderr/env，防止凭证外泄。"""
    env = _git_env(config)
    completed = subprocess.run(
        ['git', *args],
        env=env,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        pytest.fail(f'git {args[0]} failed with exit code {completed.returncode}')
    return completed.stdout


def _clone(config: HubConfig, repo: str, branch: str, destination: Path) -> None:
    remote = f'{config.base_url.rstrip("/")}/{repo}.git'
    _git(
        config,
        'clone',
        '--quiet',
        '--branch',
        branch,
        '--single-branch',
        '--no-tags',
        remote,
        str(destination),
    )


def test_merge_pointer_adds_nested_positive_rule_and_standard_git_lfs_checkout(
    config, lfs_repo, temp_lfs_branch, tmp_path
):
    old = b'*.bin -filter -diff -merge -text\n'
    source = tmp_path / 'source'
    (source / 'sub').mkdir(parents=True)
    (source / 'sub' / '.gitattributes').write_bytes(old)
    readme = source / 'README.md'
    readme.write_bytes(b'# gitattributes e2e\n')

    baseline = sync_upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        {'sub/.gitattributes': source / 'sub' / '.gitattributes', 'README.md': readme},
        message='gitattributes e2e: nested baseline',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='commit',
    )
    assert baseline.branch_created is True
    assert raw_file(config, lfs_repo, temp_lfs_branch, 'sub/.gitattributes').content == old

    content = bytes(range(256)) * 4 + uuid.uuid4().hex.encode()
    payload = source / 'sub' / 'big.bin'
    payload.write_bytes(content)
    merged = sync_upload(
        config,
        lfs_repo,
        temp_lfs_branch,
        {'sub/big.bin': payload},
        message='gitattributes e2e: pointer override',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='overlay',
    )

    expected_rule = b'"/big.bin" filter=lfs diff=lfs merge=lfs -text\n'
    oid = hashlib.sha256(content).hexdigest()
    assert merged.branch_created is False
    assert merged.base_commit == baseline.commit_sha
    assert merged.uploaded == 1
    assert branch_head(config, lfs_repo, temp_lfs_branch) == merged.commit_sha
    assert raw_file(config, lfs_repo, temp_lfs_branch, 'sub/.gitattributes').content == old + expected_rule
    assert raw_file(config, lfs_repo, temp_lfs_branch, 'sub/big.bin').content == build_pointer(oid, len(content))

    clone = tmp_path / 'clone'
    _clone(config, lfs_repo, temp_lfs_branch, clone)

    # 标准 Git LFS smudge 必须按远端属性取回真实实体，而不是留下 pointer 文本。
    assert (clone / 'sub' / 'big.bin').read_bytes() == content
    assert _git(config, '-C', str(clone), 'check-attr', 'filter', 'diff', 'merge', 'text', '--', 'sub/big.bin') == (
        b'sub/big.bin: filter: lfs\nsub/big.bin: diff: lfs\nsub/big.bin: merge: lfs\nsub/big.bin: text: unset\n'
    )
    assert _git(config, '-C', str(clone), 'check-attr', 'filter', '--', 'sub/other.bin') == (
        b'sub/other.bin: filter: unset\n'
    )


def test_merge_plain_overrides_custom_root_lfs_rule_for_standard_git(config, repo, temp_branch, tmp_path):
    old = b'*.custom filter=lfs diff=lfs merge=lfs -text\n'
    baseline = DulwichCommitter(config).commit(
        CommitRequest(
            repo=repo,
            branch=temp_branch,
            files=(TreeFile('.gitattributes', old),),
            message='gitattributes e2e: custom root baseline',
            author_name=AUTHOR[0],
            author_email=AUTHOR[1],
            policy=GitattributesPolicy.NONE,
        )
    )
    assert baseline.created is True
    assert raw_file(config, repo, temp_branch, '.gitattributes').content == old

    content = b'ordinary bytes ' + uuid.uuid4().hex.encode() + b'\n'
    source = tmp_path / 'small.custom'
    source.write_bytes(content)
    merged = sync_upload(
        config,
        repo,
        temp_branch,
        {'data/small.custom': source},
        message='gitattributes e2e: plain override',
        author_name=AUTHOR[0],
        author_email=AUTHOR[1],
        mode='overlay',
    )

    expected_rule = b'"/data/small.custom" -filter -diff -merge -text\n'
    root = raw_file(config, repo, temp_branch, '.gitattributes').content
    assert merged.branch_created is False
    assert merged.base_commit == baseline.commit_sha
    assert merged.uploaded == 0 and merged.bytes_sent == 0
    assert branch_head(config, repo, temp_branch) == merged.commit_sha
    assert root.startswith(old)
    assert root.endswith(expected_rule)
    assert root.count(b'"/data/small.custom"') == 1
    assert raw_file(config, repo, temp_branch, 'data/small.custom').content == content

    clone = tmp_path / 'clone'
    _clone(config, repo, temp_branch, clone)

    assert (clone / 'data' / 'small.custom').read_bytes() == content
    assert _git(
        config, '-C', str(clone), 'check-attr', 'filter', 'diff', 'merge', 'text', '--', 'data/small.custom'
    ) == (
        b'data/small.custom: filter: unset\n'
        b'data/small.custom: diff: unset\n'
        b'data/small.custom: merge: unset\n'
        b'data/small.custom: text: unset\n'
    )
    assert _git(config, '-C', str(clone), 'check-attr', 'filter', '--', 'data/other.custom') == (
        b'data/other.custom: filter: lfs\n'
    )

    # 克隆后的本地索引操作只发生在临时目录：普通文件再次 git add 仍是原始字节，
    # 不会被父目录旧 *.custom LFS 规则 clean 成 pointer。
    changed = b'modified ordinary bytes\n'
    (clone / 'data' / 'small.custom').write_bytes(changed)
    _git(config, '-C', str(clone), 'add', '--', 'data/small.custom')
    assert _git(config, '-C', str(clone), 'show', ':data/small.custom') == changed
