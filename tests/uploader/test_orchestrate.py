"""上传全链路编排（C15）契约测试：扫描/建树正确性 + candidate_commit 核对与整体重试。

注入 FakeCommitter / FakeProbe 完全离线验证提交阶段的决策路径：

- 结果未知但 candidate 已落地：按服务端事实返回，绝不重复提交；
- 结果未知且未落地 / 基础分支被改：烧重试预算整体重试（至多 3 次提交）；
- 确定性失败（推送拒绝等）：原样上抛，不烧预算；
- 建树：LFS 实体写 pointer、普通文件读原文、零字节即空文件、
  阈值强制 LFS 与内置 pattern 判定；
- 编程层预校验：坏路径 / 重复路径在任何网络动作之前失败。

全部 LFS 实体的传输用例经真实 HTTP 服务（batch + PUT）验证；
纯决策路径用非 LFS 小文件（零网络）。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from werkzeug import Request, Response

from inmind_hub.committer.base import CommitOutcome, CommitRequest
from inmind_hub.committer.dulwich_git import DulwichCommitter
from inmind_hub.config import HubConfig, is_lfs_path, literal_lfs_pattern
from inmind_hub.errors import (
    GiteaBaseBranchChanged,
    GiteaPushRejected,
    InmindExportResultUnknown,
    InmindExportTimeout,
)
from inmind_hub.lfs import build_pointer
from inmind_hub.uploader import UploadOutcome, upload_files
from inmind_hub.uploader.orchestrate import _COMMIT_ATTEMPTS
from inmind_hub.uploader.scanning import scan_file

REPO = 'owner/repo'
BRANCH = 'out'
TOKEN = 'fake-gitea-secret'
BATCH_URI = f'/{REPO}.git/info/lfs/objects/batch'
BATCH_RE = re.compile(BATCH_URI)
AUTHOR = ('inmind-hub test', 'test@inmind-hub.local')
CANDIDATE = 'c' * 40
BASE = 'b' * 40


def make_config(server_url: str, **kwargs: object) -> HubConfig:
    return HubConfig(base_url=server_url, token=TOKEN, **kwargs).resolve(env={})  # type: ignore[arg-type]


class FakeCommitter:
    """脚本化提交器：按序消费结果（CommitOutcome 或异常），记录全部请求。"""

    def __init__(self, outcomes: list[object]):
        self.outcomes = list(outcomes)
        self.requests: list[CommitRequest] = []

    def commit(self, request: CommitRequest) -> CommitOutcome:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome  # type: ignore[return-value]

    @property
    def calls(self) -> int:
        return len(self.requests)


class FakeDulwichCommitter(DulwichCommitter):
    """默认提交器类型的假实现：只记录请求，不初始化客户端或访问网络。"""

    def __init__(self):
        self.requests: list[CommitRequest] = []

    def commit(self, request: CommitRequest) -> CommitOutcome:
        self.requests.append(request)
        return CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True)


class FakeProbe:
    """脚本化核对器：head_equals / commit_parent 按构造值返回。"""

    def __init__(self, *, landed: bool | None, parent: str | None = None):
        self.landed = landed
        self.parent = parent
        self.head_checks: list[tuple[str, str, str]] = []

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool:
        self.head_checks.append((repo, branch, sha))
        return self.landed

    async def commit_parent(self, repo: str, sha: str) -> str | None:
        return self.parent


def write(tmp_path, name: str, content: bytes):
    local = tmp_path / name
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_bytes(content)
    return local


async def run_upload(config, files, *, committer, probe, **kwargs: object) -> UploadOutcome:
    return await upload_files(
        config,
        REPO,
        BRANCH,
        'publish dataset',
        AUTHOR[0],
        AUTHOR[1],
        files,
        committer=committer,
        probe=probe,
        **kwargs,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# 提交阶段：candidate_commit 核对与整体重试（零网络：非 LFS 小文件）
# ---------------------------------------------------------------------------


def test_non_lfs_scan_does_not_read_file(tmp_path, monkeypatch):
    local = write(tmp_path, 'note.txt', b'hello\n')

    def fail_open(*args, **kwargs):
        raise AssertionError('non-LFS scan must not read file content')

    monkeypatch.setattr(Path, 'open', fail_open)
    artifact = scan_file('note.txt', local, (), 1024)
    assert artifact.lfs is False
    assert artifact.size == 6
    assert artifact.sha256 == ''


async def test_overlay_mode_reaches_commit_request(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeDulwichCommitter()
    probe = FakeProbe(landed=True, parent=BASE)
    await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=probe,
        mode='overlay',
    )
    assert committer.requests[0].mode == 'overlay'


async def test_overlay_rejects_legacy_custom_committer(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeCommitter([])
    with pytest.raises(ValueError, match='未声明支持 overlay'):
        await run_upload(
            make_config(httpserver.url_for('/')),
            {'note.txt': local},
            committer=committer,
            probe=FakeProbe(landed=True),
            backend=object(),
            mode='overlay',
        )
    assert committer.calls == 0


class BackendWithoutTreeApi:
    """只有 LFS 构造所需端点，没有 overlay 的 remote_tree / remote_file。"""

    def lfs_batch_url(self, repo):
        return 'http://gitea.example/owner/repo.git/info/lfs/objects/batch'

    def lfs_auth_headers(self):
        return {}


class ModeAwareCommitter(FakeCommitter):
    """显式声明 overlay 能力的自定义提交器。"""

    def supports_mode(self, mode):
        return mode == 'overlay'


async def test_mode_aware_custom_committer_does_not_require_gitea_tree_api(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = ModeAwareCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=False)])
    await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=FakeProbe(landed=True),
        backend=BackendWithoutTreeApi(),
        mode='overlay',
    )
    assert committer.requests[0].mode == 'overlay'


async def test_overlay_rejects_unsupported_backend_before_transfer(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    with pytest.raises(ValueError, match='不支持 overlay'):
        await run_upload(
            make_config(httpserver.url_for('/')),
            {'note.txt': local},
            committer=FakeDulwichCommitter(),
            probe=FakeProbe(landed=True),
            backend=object(),
            mode='overlay',
        )


async def test_orphan_mode_reaches_commit_request(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeDulwichCommitter()
    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=FakeProbe(landed=False),
        mode='orphan',
    )
    assert committer.requests[0].mode == 'orphan'
    assert outcome.commit_sha == CANDIDATE


async def test_orphan_rejects_legacy_custom_committer(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeCommitter([])
    with pytest.raises(ValueError, match='未声明支持 orphan'):
        await run_upload(
            make_config(httpserver.url_for('/')),
            {'note.txt': local},
            committer=committer,
            probe=FakeProbe(landed=False),
            backend=object(),
            mode='orphan',
        )
    assert committer.calls == 0


class OrphanAwareCommitter(FakeCommitter):
    """显式声明 orphan 能力的自定义提交器。"""

    def supports_mode(self, mode):
        return mode == 'orphan'


async def test_orphan_aware_custom_committer_does_not_require_gitea_tree_api(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = OrphanAwareCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=None, created=False)])
    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=FakeProbe(landed=False),
        backend=BackendWithoutTreeApi(),
        mode='orphan',
    )
    assert committer.requests[0].mode == 'orphan'
    assert outcome.commit_sha == CANDIDATE
    assert outcome.base_commit is None


async def test_orphan_rejected_before_upload_when_checkpoint_optimization_enabled(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeDulwichCommitter()
    with pytest.raises(ValueError, match='orphan 不支持分批检查点上传'):
        await run_upload(
            make_config(httpserver.url_for('/'), hf_checkpointed_upload_optimization=True),
            {'note.txt': local},
            committer=committer,
            probe=FakeProbe(landed=False),
            mode='orphan',
        )
    assert committer.requests == []


async def test_partial_config_is_resolved_before_upload(httpserver, tmp_path):
    """直接调用上传编排时，部分显式配置也会先完整解析。"""
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True)])
    config = HubConfig(base_url=httpserver.url_for('/'), token=TOKEN, connect_timeout=5)

    outcome = await run_upload(
        config,
        {'note.txt': local},
        committer=committer,
        probe=FakeProbe(landed=False),
    )

    assert outcome.commit_sha == CANDIDATE
    assert committer.calls == 1


async def test_commits_once_and_maps_outcome(httpserver, tmp_path):
    """顺利路径：提交一次，UploadOutcome 完整映射提交器结果。"""
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True)])
    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=FakeProbe(landed=False),
    )
    assert outcome.commit_sha == CANDIDATE
    assert outcome.base_commit == BASE
    assert outcome.branch_created is True
    assert outcome.uploaded == 0 and outcome.skipped == 0 and outcome.bytes_sent == 0
    assert committer.calls == 1
    tree = {tf.path: tf.content for tf in committer.requests[0].files}
    assert tree['note.txt'] == b'hello\n'


async def test_default_dulwich_committer_defers_non_lfs_reads(httpserver, tmp_path):
    """Dulwich 及其子类收到原始路径，由写 blob 时按需读取普通文件。"""
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeDulwichCommitter()

    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=FakeProbe(landed=False),
    )

    assert outcome.commit_sha == CANDIDATE
    tree = {tf.path: tf.content for tf in committer.requests[0].files}
    assert isinstance(tree['note.txt'], Path)
    assert tree['note.txt'] == local


async def test_result_unknown_but_landed_returns_without_second_commit(httpserver, tmp_path):
    """应答丢失但 candidate 已落地：按服务端事实返回，绝不重复提交。"""
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeCommitter([InmindExportResultUnknown('push ack lost', candidate_commit=CANDIDATE)])
    probe = FakeProbe(landed=True, parent=BASE)
    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=probe,
    )
    assert committer.calls == 1  # 关键不变量：绝不重复提交
    assert probe.head_checks == [(REPO, BRANCH, CANDIDATE)]
    assert outcome.commit_sha == CANDIDATE
    assert outcome.base_commit == BASE
    assert outcome.branch_created is False  # 经恢复路径返回，创建与否不可回溯


async def test_orphan_result_unknown_landed_returns_without_parent(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = OrphanAwareCommitter([InmindExportResultUnknown('push ack lost', candidate_commit=CANDIDATE)])
    probe = FakeProbe(landed=True, parent=None)
    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=probe,
        mode='orphan',
    )
    assert committer.calls == 1
    assert probe.head_checks == [(REPO, BRANCH, CANDIDATE)]
    assert outcome.commit_sha == CANDIDATE
    assert outcome.base_commit is None
    assert outcome.branch_created is False


async def test_result_unknown_not_landed_retries_until_success(httpserver, tmp_path):
    """未落地：烧预算重试，下一次成功即返回。"""
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeCommitter(
        [
            InmindExportResultUnknown('ack lost 1', candidate_commit='1' * 40),
            InmindExportResultUnknown('ack lost 2', candidate_commit='2' * 40),
            CommitOutcome(commit_sha='3' * 40, base_commit=BASE, created=True),
        ]
    )
    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=FakeProbe(landed=False),
    )
    assert committer.calls == 3
    assert outcome.commit_sha == '3' * 40


async def test_result_unknown_all_attempts_exhausted(httpserver, tmp_path):
    """3 次均结果未知且均未落地：抛最后一次异常。"""
    local = write(tmp_path, 'note.txt', b'hello\n')
    last = InmindExportResultUnknown('ack lost 3', candidate_commit='9' * 40)
    committer = FakeCommitter(
        [
            InmindExportResultUnknown('ack lost 1', candidate_commit='1' * 40),
            InmindExportResultUnknown('ack lost 2', candidate_commit='2' * 40),
            last,
        ]
    )
    with pytest.raises(InmindExportResultUnknown) as info:
        await run_upload(
            make_config(httpserver.url_for('/')),
            {'note.txt': local},
            committer=committer,
            probe=FakeProbe(landed=False),
        )
    assert info.value is last
    assert committer.calls == _COMMIT_ATTEMPTS


async def test_result_unknown_probe_failure_does_not_retry(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    error = InmindExportResultUnknown('ack lost', candidate_commit=CANDIDATE)
    committer = FakeCommitter([error])
    with pytest.raises(InmindExportResultUnknown) as info:
        await run_upload(
            make_config(httpserver.url_for('/')),
            {'note.txt': local},
            committer=committer,
            probe=FakeProbe(landed=None),
        )
    assert info.value is error
    assert committer.calls == 1


async def test_push_timeout_landed_returns_without_retry(httpserver, tmp_path):
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeCommitter([InmindExportTimeout(candidate_commit=CANDIDATE)])
    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'note.txt': local},
        committer=committer,
        probe=FakeProbe(landed=True, parent=BASE),
    )
    assert outcome.commit_sha == CANDIDATE
    assert committer.calls == 1


async def test_base_branch_changed_fails_without_retry(httpserver, tmp_path):
    """乐观锁发现快照过期：良性竞争，同一预算内直接重试。"""
    local = write(tmp_path, 'note.txt', b'hello\n')
    committer = FakeCommitter(
        [
            GiteaBaseBranchChanged('base moved'),
            CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=False),
        ]
    )
    with pytest.raises(GiteaBaseBranchChanged):
        await run_upload(
            make_config(httpserver.url_for('/')),
            {'note.txt': local},
            committer=committer,
            probe=FakeProbe(landed=False),
        )
    assert committer.calls == 1


async def test_deterministic_error_propagates_without_retry(httpserver, tmp_path):
    """推送拒绝等确定性失败：原样上抛，一次提交都不多烧。"""
    local = write(tmp_path, 'note.txt', b'hello\n')
    rejected = GiteaPushRejected('pre-receive hook declined')
    committer = FakeCommitter([rejected])
    with pytest.raises(GiteaPushRejected) as info:
        await run_upload(
            make_config(httpserver.url_for('/')),
            {'note.txt': local},
            committer=committer,
            probe=FakeProbe(landed=False),
        )
    assert info.value is rejected
    assert committer.calls == 1


# ---------------------------------------------------------------------------
# 预校验：坏输入在任何网络动作之前失败
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    'bad_path',
    ['', 'a//b', 'a/../b', './a', 'a/./b', 'a\\\\b', ' a', 'a ', '.git/config', 'x/.git/y'],
)
async def test_invalid_repo_paths_rejected_before_network(httpserver, tmp_path, bad_path):
    local = write(tmp_path, 'ok.txt', b'hello\n')
    committer = FakeCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True)])
    with pytest.raises(ValueError):
        await run_upload(
            make_config(httpserver.url_for('/')),
            {bad_path: local},
            committer=committer,
            probe=FakeProbe(landed=False),
        )
    assert committer.calls == 0  # 网络动作之前已失败


async def test_duplicate_paths_rejected_before_network(httpserver, tmp_path):
    local = write(tmp_path, 'ok.txt', b'hello\n')
    committer = FakeCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True)])
    with pytest.raises(ValueError, match='重复路径'):
        await run_upload(
            make_config(httpserver.url_for('/')),
            [('same.txt', local), ('same.txt', write(tmp_path, 'ok2.txt', b'x'))],
            committer=committer,
            probe=FakeProbe(landed=False),
        )
    assert committer.calls == 0


async def test_empty_file_list_rejected(httpserver, tmp_path):
    committer = FakeCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True)])
    with pytest.raises(ValueError):
        await run_upload(
            make_config(httpserver.url_for('/')),
            {},
            committer=committer,
            probe=FakeProbe(landed=False),
        )
    assert committer.calls == 0


# ---------------------------------------------------------------------------
# 建树正确性：pointer vs 原文、零字节、阈值强制 LFS（经真实 HTTP 传实体）
# ---------------------------------------------------------------------------


def serve_lfs(httpserver, object_server, *, skip_oids: set[str] | None = None) -> dict:
    """装配 batch（动态回 upload action）+ PUT（计数）处理器；返回计数器。"""

    def batch_handler(request: Request) -> Response:
        objects = []
        for obj in request.json.get('objects', []):
            row = {'oid': obj['oid'], 'size': obj['size']}
            if not (skip_oids and obj['oid'] in skip_oids):
                row['actions'] = {'upload': {'href': object_server.url_for(f'/obj/{obj["oid"]}')}}
            objects.append(row)
        return Response(
            response=json.dumps({'objects': objects}),
            content_type='application/vnd.git-lfs+json',
        )

    counter = {'put': 0}

    def put_handler(request: Request) -> Response:
        counter['put'] += 1
        return Response(status=200)

    httpserver.expect_request(BATCH_RE).respond_with_handler(batch_handler)
    object_server.expect_request(re.compile(r'^/obj/')).respond_with_handler(put_handler)
    return counter


async def test_tree_building_pointer_raw_zero_and_threshold(httpserver, object_server, tmp_path):
    """建树四条规则一次覆盖：pattern LFS 写 pointer、普通文件读原文、
    零字节即空文件（即使命中 pattern 也不传实体）、小文件超过低阈值被强制 LFS。"""
    png = write(tmp_path, 'img/a.png', b'PNG-DATA')  # 命中内置 pattern → LFS
    note = write(tmp_path, 'doc/note.txt', b'plain')  # 普通文件（5B < 阈值 12）→ 原文
    zero = write(tmp_path, 'img/zero.png', b'')  # 零字节 → 空文件、无实体
    big = write(tmp_path, 'raw/big.dat', b'0123456789' * 2)  # 20B >= 阈值 12 → 强制 LFS
    meta = write(tmp_path, 'raw/f[1].dat', b'META' * 5)  # 20B 同上，文件名含 glob 元字符
    files = {
        'img/a.png': png,
        'doc/note.txt': note,
        'img/zero.png': zero,
        'raw/big.dat': big,
        'raw/f[1].dat': meta,
    }
    counter = serve_lfs(httpserver, object_server)

    committer = FakeCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True)])
    outcome = await run_upload(
        make_config(httpserver.url_for('/'), lfs_threshold=12),
        files,
        committer=committer,
        probe=FakeProbe(landed=False),
    )

    # 实体侧：png + big + meta 三个实体各传一次（zero 不传），共 3 次 PUT。
    assert outcome.uploaded == 3
    assert outcome.bytes_sent == len(b'PNG-DATA') + 20 + 20
    assert counter['put'] == 3

    # 树侧：逐路径校验内容。
    tree = {tf.path: tf.content for tf in committer.requests[0].files}
    assert tree['img/a.png'] == build_pointer(hashlib.sha256(b'PNG-DATA').hexdigest(), len(b'PNG-DATA'))
    assert tree['doc/note.txt'] == b'plain'
    assert tree['img/zero.png'] == b''
    assert tree['raw/big.dat'] == build_pointer(hashlib.sha256(b'0123456789' * 2).hexdigest(), 20)
    assert tree['raw/f[1].dat'] == build_pointer(hashlib.sha256(b'META' * 5).hexdigest(), 20)

    # 阈值兜底声明：big/meta 均未命中任何内置 pattern，必须随 CommitRequest
    # 携带根锚定字面模式（AUTO 策略下由提交器追加进 .gitattributes）。
    # 顺序与扫描顺序一致；元字符文件名验证转义 + 引号包裹链路。
    extras = committer.requests[0].extra_lfs_patterns
    assert extras[0] == '"/raw/big.dat"'
    assert extras[1] == literal_lfs_pattern('raw/f[1].dat')
    # 钉死转义形态：glob 元字符反斜杠转义后经 JSON 转义，反斜杠在值中成双。
    assert extras[1] == '"/raw/f\\\\[1\\\\].dat"'
    # 自校验同款：字面模式必须能回匹配原路径（与 scanning.threshold_literal_patterns 一致）。
    assert is_lfs_path('raw/big.dat', extras)
    assert is_lfs_path('raw/f[1].dat', extras)
    # 锚定语义：其他目录的同名文件不被误伤。
    assert not is_lfs_path('other/big.dat', extras)


async def test_same_content_two_paths_uploads_entity_once(httpserver, object_server, tmp_path):
    """不同路径同内容：实体只传一次，两个路径各自写 pointer。"""
    content = b'shared-entity'
    first = write(tmp_path, 'a/x.bin', content)
    second = write(tmp_path, 'b/y.bin', content)
    counter = serve_lfs(httpserver, object_server)

    committer = FakeCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True)])
    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'a/x.bin': first, 'b/y.bin': second},
        committer=committer,
        probe=FakeProbe(landed=False),
    )

    assert outcome.uploaded == 1
    assert counter['put'] == 1
    pointer = build_pointer(hashlib.sha256(content).hexdigest(), len(content))
    tree = {tf.path: tf.content for tf in committer.requests[0].files}
    assert tree['a/x.bin'] == pointer
    assert tree['b/y.bin'] == pointer


async def test_existing_entity_skipped_but_tree_committed(httpserver, object_server, tmp_path):
    """服务端已有实体：零流量跳过，提交照常发生。"""
    content = b'already-there'
    local = write(tmp_path, 'a/x.bin', content)
    oid = hashlib.sha256(content).hexdigest()
    counter = serve_lfs(httpserver, object_server, skip_oids={oid})

    committer = FakeCommitter([CommitOutcome(commit_sha=CANDIDATE, base_commit=BASE, created=True)])
    outcome = await run_upload(
        make_config(httpserver.url_for('/')),
        {'a/x.bin': local},
        committer=committer,
        probe=FakeProbe(landed=False),
    )

    assert outcome.uploaded == 0 and outcome.skipped == 1 and outcome.bytes_sent == 0
    assert counter['put'] == 0
    tree = {tf.path: tf.content for tf in committer.requests[0].files}
    assert tree['a/x.bin'] == build_pointer(oid, len(content))


# ---------------------------------------------------------------------------
# 同步门面：运行中的事件循环里调用直接报错
# ---------------------------------------------------------------------------


async def test_sync_upload_rejects_running_loop(httpserver, tmp_path):
    from inmind_hub.sync import upload as sync_upload

    local = write(tmp_path, 'note.txt', b'hello\n')
    cfg = make_config(httpserver.url_for('/'))
    with pytest.raises(RuntimeError, match='事件循环'):
        sync_upload(
            cfg,
            REPO,
            BRANCH,
            {'note.txt': local},
            message='msg',
            author_name=AUTHOR[0],
            author_email=AUTHOR[1],
            mode='commit',
        )
