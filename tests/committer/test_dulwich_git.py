"""提交器单元测试（不联网）：FakeApi + FakeTransport 注入验证全部决策路径。

对应 docs/dev/commit-plan.md C14：
- 树/提交构造白盒直测（dulwich MemoryRepo，验证排序/模式位/时区 int/缺父截断）；
- .gitattributes 三策略（AUTO 渲染覆盖、CUSTOM 覆盖、NONE 保留调用方内容）；
- 推送 CAS 冲突 → GiteaBaseBranchChanged(retryable)；
- ref_status 拒绝 → GiteaPushRejected（固定文案，不携带服务端原文）；
- 网络异常 → InmindExportResultUnknown(candidate_commit=40 位 hex)。

dulwich 1.x 表示约定（实测）：对象 id 一律是 40 字节 ASCII hex（bytes），
commit() 对外返回时 decode() 为 40 位字符串（valid_commit 兼容）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import urllib3.exceptions
from dulwich.client import HTTPUnauthorized, SendPackResult, get_transport_and_path
from dulwich.objects import Blob
from dulwich.repo import MemoryRepo, Repo

from inmind_hub.committer import (
    CommitRequest,
    DulwichCommitter,
    GitattributesPolicy,
    RemoteTreeEntry,
    RepoSnapshot,
    TreeFile,
)
from inmind_hub.committer.dulwich_git import (
    _merge_gitattributes,
    _render_gitattributes,
    build_commit,
    build_tree,
    collect_local_objects,
)
from inmind_hub.config import HubConfig
from inmind_hub.errors import (
    GiteaAuthenticationError,
    GiteaBaseBranchChanged,
    GiteaPushRejected,
    InmindExportResultUnknown,
    InmindExportTimeout,
    InmindGitCommitFailed,
)
from inmind_hub.paths import valid_commit

MAIN_HEAD = 'a' * 40
OLD_HEAD = 'b' * 40
REF = b'refs/heads/dataset/v1'


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeApi:
    """RepoApi 替身：返回固定快照并记录调用。"""

    def __init__(self, snapshot: RepoSnapshot):
        self._snapshot = snapshot
        self.calls: list[tuple[str, str]] = []

    def snapshot(self, repo: str, branch: str) -> RepoSnapshot:
        self.calls.append((repo, branch))
        return self._snapshot


class FakeTransport:
    """dulwich client 替身：记录 send_pack 全参数，可编排返回/异常。

    advertised 非 None 时模拟真实 dulwich 行为：先调 update_refs（CAS
    校验因此真实生效，不一致会抛 GiteaBaseBranchChanged），再生成 pack
    并记录产物 sha 列表。这样测试覆盖的是 commit() 真实代码路径。
    """

    def __init__(
        self, result: SendPackResult | None = None, error: Exception | None = None, advertised: dict | None = None
    ):
        self.result = result
        self.error = error
        self.advertised = advertised
        self.pack_calls: list[tuple] = []
        self.produced_shas: list[bytes] = []

    def send_pack(self, path, update_refs, generate_pack_data):
        self.pack_calls.append((path, update_refs, generate_pack_data))
        if self.error is not None:
            raise self.error
        if self.advertised is not None:
            update_refs(self.advertised)
            count, iterator = generate_pack_data([], [], ofs_delta=False)
            # UnpackedObject.sha 是方法（返回 20 字节原始 sha），_sha 是缓存字段
            self.produced_shas = [item.sha() for item in iterator]
            assert count == len(self.produced_shas)
        return self.result


def _snapshot_new() -> RepoSnapshot:
    return RepoSnapshot(default_branch='main', base_commit=MAIN_HEAD, target_exists=False, target_head=None)


def _snapshot_existing() -> RepoSnapshot:
    return RepoSnapshot(default_branch='main', base_commit=MAIN_HEAD, target_exists=True, target_head=OLD_HEAD)


def _config(base_url: str = 'http://gitea.local', **kwargs) -> HubConfig:
    return HubConfig(base_url=base_url, token='tk', connect_timeout=1.0, read_timeout=1.0, **kwargs)


def _committer(
    snapshot: RepoSnapshot, transport: FakeTransport, base_url: str = 'http://gitea.local'
) -> DulwichCommitter:
    return DulwichCommitter(
        _config(base_url),
        api=FakeApi(snapshot),
        transport_factory=lambda repo: (transport, f'/{repo}'),
    )


def _request(**kwargs) -> CommitRequest:
    defaults = dict(
        repo='fyjuser/fyj-test',
        branch='dataset/v1',
        files=(TreeFile('data/labels.json', b'{"ok": true}\n'),),
        message='upload dataset',
        author_name='tester',
        author_email='tester@example.com',
    )
    defaults.update(kwargs)
    return CommitRequest(**defaults)


class FakeMergeApi(FakeApi):
    """merge 只读接口替身，记录 tree 与属性读取。"""

    def __init__(self, snapshot, entries, attributes):
        super().__init__(snapshot)
        self.entries = entries
        self.attributes = attributes
        self.tree_calls = []
        self.file_calls = []

    def remote_tree(self, repo, commit):
        self.tree_calls.append((repo, commit))
        return self.entries

    def remote_file(self, repo, commit, path):
        self.file_calls.append((repo, commit, path))
        return self.attributes


class MappingMergeApi(FakeMergeApi):
    """按路径返回基础树属性；不存在的属性文件返回 None。"""

    def __init__(self, snapshot, entries, attributes):
        super().__init__(snapshot, entries, None)
        self.attributes = attributes

    def remote_file(self, repo, commit, path):
        self.file_calls.append((repo, commit, path))
        return self.attributes.get(path)


def _flatten_tree(store, tree_id, prefix=''):
    """展开测试 tree，便于核对旧 SHA、模式位和新 blob。"""
    result = {}
    for name, mode, sha in store[tree_id].iteritems():
        path = prefix + name.decode()
        if mode == 0o040000:
            result.update(_flatten_tree(store, sha, prefix=path + '/'))
        else:
            result[path] = (mode, sha)
    return result


def _ok_result() -> SendPackResult:
    return SendPackResult({}, ref_status={REF: None})


# ---------------------------------------------------------------------------
# 端到端（假快照 + 假传输）：主流程
# ---------------------------------------------------------------------------


def test_commit_creates_new_branch():
    transport = FakeTransport(result=_ok_result(), advertised={REF: None})
    outcome = _committer(_snapshot_new(), transport).commit(_request())

    assert outcome.created is True
    assert outcome.base_commit is None
    assert valid_commit(outcome.commit_sha)

    # 传输层收到的路径与新提交进入显式对象清单逐一核对
    path, update_refs, _gen = transport.pack_calls[0]
    assert path == b'/fyjuser/fyj-test'
    assert bytes.fromhex(outcome.commit_sha) in transport.produced_shas

    # CAS 语义：新分支通告 None → 允许创建；通告任何已存在值 → 中止
    assert update_refs({REF: None}) == {REF: outcome.commit_sha.encode()}
    with pytest.raises(GiteaBaseBranchChanged):
        update_refs({REF: b'c' * 40})


def test_commit_existing_branch_preserves_target_parent():
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    outcome = _committer(_snapshot_existing(), transport).commit(_request())

    assert outcome.created is False
    assert outcome.base_commit == OLD_HEAD
    assert bytes.fromhex(outcome.commit_sha) in transport.produced_shas
    _path, update_refs, _gen = transport.pack_calls[0]
    # 快照头与服务端通告一致 → 非快进覆盖成立（force 的协议层表达）
    assert update_refs({REF: OLD_HEAD.encode()}) == {REF: outcome.commit_sha.encode()}


def test_commit_aborts_when_branch_head_changed():
    # 快照说目标分支头是 OLD_HEAD，服务端通告却已变成别的值 → 乐观锁中止
    transport = FakeTransport(result=_ok_result(), advertised={REF: b'd' * 40})
    committer = _committer(_snapshot_existing(), transport)

    with pytest.raises(GiteaBaseBranchChanged) as exc_info:
        committer.commit(_request())
    assert exc_info.value.retryable is None
    assert len(transport.pack_calls) == 1


def test_commit_aborts_when_branch_created_concurrently():
    # 快照说目标分支不存在，服务端通告却已有该分支（他人抢先创建）→ 同样中止
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = _committer(_snapshot_new(), transport)

    with pytest.raises(GiteaBaseBranchChanged):
        committer.commit(_request())


def test_commit_refused_by_server_maps_push_rejected():
    result = SendPackResult({}, ref_status={REF: 'pre-receive hook declined'})
    transport = FakeTransport(result=result)
    committer = _committer(_snapshot_new(), transport)

    with pytest.raises(GiteaPushRejected) as exc_info:
        committer.commit(_request())
    # 安全约束：异常文案固定，不携带服务端拒绝原文
    assert 'pre-receive' not in str(exc_info.value)


@pytest.mark.parametrize('error', [ConnectionError('reset by peer'), OSError('broken pipe')])
def test_network_error_maps_result_unknown(error):
    transport = FakeTransport(error=error)
    committer = _committer(_snapshot_new(), transport)

    with pytest.raises(InmindExportResultUnknown) as exc_info:
        committer.commit(_request())
    # candidate_commit 契约：调用方凭该 SHA 核对服务端是否实际落地
    assert valid_commit(exc_info.value.candidate_commit)
    assert exc_info.value.retryable is False


@pytest.mark.parametrize('error', [TimeoutError(), urllib3.exceptions.TimeoutError()])
def test_timeout_maps_export_timeout(error):
    transport = FakeTransport(error=error)
    committer = _committer(_snapshot_new(), transport)

    with pytest.raises(InmindExportTimeout) as exc_info:
        committer.commit(_request())
    assert valid_commit(exc_info.value.candidate_commit)


def test_unauthorized_maps_auth_error():
    transport = FakeTransport(error=HTTPUnauthorized(None, 'http://gitea.local/fyjuser/fyj-test'))
    committer = _committer(_snapshot_new(), transport)

    with pytest.raises(GiteaAuthenticationError):
        committer.commit(_request())


def test_default_branch_commit_allowed_and_preserves_parent():
    snapshot = _snapshot_existing()
    transport = FakeTransport(result=_ok_result())
    committer = _committer(snapshot, transport)

    outcome = committer.commit(_request(branch=snapshot.default_branch))

    assert outcome.created is False
    assert outcome.base_commit == OLD_HEAD
    assert len(transport.pack_calls) == 1


def test_orphan_existing_branch_builds_parentless_root_and_updates_ref(monkeypatch):
    from inmind_hub.committer import dulwich_git as module

    seen_parents = []
    original = module.build_commit

    def spy(store, tree_id, parents, *args):
        seen_parents.append(list(parents))
        return original(store, tree_id, parents, *args)

    monkeypatch.setattr(module, 'build_commit', spy)
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    outcome = _committer(_snapshot_existing(), transport).commit(_request(mode='orphan'))

    assert seen_parents == [[]]
    assert outcome.commit_sha != OLD_HEAD
    assert outcome.base_commit is None
    assert outcome.created is False
    assert bytes.fromhex(outcome.commit_sha) in transport.produced_shas
    _path, update_refs, _gen = transport.pack_calls[0]
    assert update_refs({REF: OLD_HEAD.encode()}) == {REF: outcome.commit_sha.encode()}


def test_orphan_allowed_on_default_branch():
    snapshot = _snapshot_existing()
    transport = FakeTransport(result=_ok_result())

    outcome = _committer(snapshot, transport).commit(_request(branch=snapshot.default_branch, mode='orphan'))

    assert outcome.commit_sha != OLD_HEAD
    assert outcome.base_commit is None
    assert outcome.created is False
    assert len(transport.pack_calls) == 1


def test_orphan_new_branch_is_created_without_parent():
    transport = FakeTransport(result=_ok_result(), advertised={REF: None})

    outcome = _committer(_snapshot_new(), transport).commit(_request(mode='orphan'))

    assert outcome.commit_sha != OLD_HEAD
    assert outcome.base_commit is None
    assert outcome.created is True
    assert bytes.fromhex(outcome.commit_sha) in transport.produced_shas


def test_orphan_aborts_when_branch_head_changed():
    transport = FakeTransport(result=_ok_result(), advertised={REF: b'd' * 40})

    with pytest.raises(GiteaBaseBranchChanged):
        _committer(_snapshot_existing(), transport).commit(_request(mode='orphan'))
    assert len(transport.pack_calls) == 1


def test_orphan_updates_existing_ref_to_parentless_root_in_local_bare_repository(tmp_path):
    """经真实 Dulwich send_pack 更新本地裸仓：已有非空历史也能比较更新到无父新根。"""
    remote_path = tmp_path / 'remote.git'
    bare = Repo.init_bare(remote_path, mkdir=True)
    try:
        store = bare.object_store
        first = build_commit(store, build_tree(store, (('old.txt', b'one', 0o100644),)), [], 'old one', b'T <t@e>')
        old = build_commit(store, build_tree(store, (('old.txt', b'two', 0o100644),)), [first], 'old two', b'T <t@e>')
        bare.refs[REF] = old
    finally:
        bare.close()
    snapshot = RepoSnapshot(
        default_branch='main', base_commit=old.decode(), target_exists=True, target_head=old.decode()
    )
    committer = DulwichCommitter(
        _config(reuse_identical_commit=True),
        api=FakeApi(snapshot),
        transport_factory=lambda repo: get_transport_and_path(str(remote_path)),
    )

    outcome = committer.commit(_request(mode='orphan'))

    assert outcome.commit_sha != old.decode()
    assert outcome.base_commit is None
    assert outcome.created is False
    assert 'old.txt' not in dict(outcome.expected_blobs)
    check = Repo(str(remote_path))
    try:
        assert check.refs[REF].decode() == outcome.commit_sha
        assert list(check[outcome.commit_sha.encode()].parents) == []
    finally:
        check.close()


def test_snapshot_requested_before_push():
    snapshot = _snapshot_new()
    api = FakeApi(snapshot)
    transport = FakeTransport(result=_ok_result())
    committer = DulwichCommitter(_config(), api=api, transport_factory=lambda repo: (transport, f'/{repo}'))
    committer.commit(_request())
    assert api.calls == [('fyjuser/fyj-test', 'dataset/v1')]


# ---------------------------------------------------------------------------
# 树/提交构造（白盒：dulwich MemoryRepo）
# ---------------------------------------------------------------------------


def test_build_tree_nested_modes_and_order():
    store = MemoryRepo().object_store
    files = (
        ('z.txt', b'z', 0o100644),
        ('dir/a.txt', b'a', 0o100644),
        ('dir/sub/b.bin', b'b', 0o100755),
        ('m.txt', b'm', 0o100644),
    )
    tree_id = build_tree(store, files)
    tree = store[tree_id]

    # iteritems 顺序即序列化顺序：必须符合 git 树排序规则（dulwich 自动排序）
    names = [name for name, _mode, _sha in tree.iteritems()]
    assert names == sorted(names)
    # 模式位原样保留
    assert tree[b'z.txt'][0] == 0o100644
    assert tree[b'm.txt'][0] == 0o100644
    # 子树递归构造，可寻址到最深层
    dir_tree = store[tree[b'dir'][1]]
    assert dir_tree[b'a.txt'][0] == 0o100644
    sub_tree = store[dir_tree[b'sub'][1]]
    assert sub_tree[b'b.bin'][0] == 0o100755


def test_build_tree_reads_path_immediately_before_each_blob(tmp_path, monkeypatch):
    """Path 条目按文件读取并立即写对象，不预先读取整棵树。"""
    store = MemoryRepo().object_store
    first = tmp_path / 'a.txt'
    second = tmp_path / 'b.txt'
    contents = {first: b'first', second: b'second'}
    events: list[str] = []
    original_add_object = store.add_object

    def read_bytes(path):
        events.append(f'read {path.name}')
        return contents[path]

    def add_object(obj):
        if isinstance(obj, Blob):
            events.append(f'add {obj.as_raw_string().decode()}')
        original_add_object(obj)

    monkeypatch.setattr(Path, 'read_bytes', read_bytes)
    monkeypatch.setattr(store, 'add_object', add_object)
    tree_id = build_tree(store, ((first.name, first, 0o100644), (second.name, second, 0o100644)))

    assert events == ['read a.txt', 'add first', 'read b.txt', 'add second']
    tree = store[tree_id]
    assert store[tree[b'a.txt'][1]].as_raw_string() == b'first'
    assert store[tree[b'b.txt'][1]].as_raw_string() == b'second'


def test_build_tree_rejects_file_dir_conflict():
    store = MemoryRepo().object_store
    with pytest.raises(InmindGitCommitFailed):
        build_tree(store, (('a', b'x', 0o100644), ('a/b', b'y', 0o100644)))


def test_build_tree_empty_is_valid():
    store = MemoryRepo().object_store
    tree_id = build_tree(store, ())
    assert len(store[tree_id].items()) == 0


def test_build_commit_metadata_and_missing_parent():
    store = MemoryRepo().object_store
    tree_id = build_tree(store, (('a.txt', b'a', 0o100644),))
    # parent 必须是 40 字节 ASCII hex；缺失（服务端持有）是合法场景
    missing_parent = ('11' * 20).encode()
    commit_id = build_commit(store, tree_id, [missing_parent], 'msg', b'Tester <t@example.com>')
    commit = store[commit_id]

    assert commit.tree == tree_id
    assert commit.parents == [missing_parent]  # 缺父允许：服务端持有
    assert commit.author == b'Tester <t@example.com>'
    assert commit.committer == commit.author
    assert commit.message == b'msg'
    assert commit.encoding == b'UTF-8'
    # spike 结论 4：时区必须是 int 秒偏移
    assert isinstance(commit.author_timezone, int)
    assert commit.author_timezone == 0


def test_collect_local_objects_truncates_missing_parent():
    store = MemoryRepo().object_store
    parent_id = build_commit(store, build_tree(store, (('p.txt', b'p', 0o100644),)), [], 'parent', b'T <t@e>')
    missing = ('22' * 20).encode()  # 缺失父：40 字节 hex，对象本体服务端持有
    child_id = build_commit(
        store, build_tree(store, (('c.txt', b'c', 0o100644),)), [parent_id, missing], 'child', b'T <t@e>'
    )

    objects = collect_local_objects(store, child_id)
    # 本地持有的：child、两个树、blob x2、parent（本地存在才下钻）
    assert parent_id in objects
    assert child_id in objects
    # 清单总数 = child + parent + 2 trees + 2 blobs
    assert len(objects) == 6
    # 缺失父对象不在清单中：不会触发 porcelain 的 KeyError 路径
    assert missing not in objects
    assert all(oid in store for oid in objects)


def test_build_commit_parent_must_be_hex_not_raw_binary():
    """C14 线上事故回归：parent 误传 bytes.fromhex() 的 20 字节原始 SHA 时，
    dulwich 会把二进制原样写进 pack 的 parent 行（序列化是 b"parent " + p），
    服务端 receive-pack 的 fsck/connectivity 检查报 missing necessary objects。
    build_commit 必须在入口拦截这种编程错误。
    """
    store = MemoryRepo().object_store
    tree_id = build_tree(store, (('a.txt', b'a', 0o100644),))
    raw_parent = bytes.fromhex('11' * 20)
    with pytest.raises(ValueError, match='40 字节'):
        build_commit(store, tree_id, [raw_parent], 'msg', b'T <t@e>')


def test_build_commit_serializes_parent_line_as_ascii_hex():
    """序列化回归：无论传入 str 还是 bytes，pack 里的 parent 行必须是
    40 字符 ASCII hex（git 对象格式硬性要求），不允许出现非 ASCII 字节。
    """
    store = MemoryRepo().object_store
    tree_id = build_tree(store, (('a.txt', b'a', 0o100644),))
    parent_hex = 'ab' * 20
    via_str = build_commit(store, tree_id, [parent_hex], 'm1', b'T <t@e>')
    via_bytes = build_commit(store, tree_id, [parent_hex.encode()], 'm2', b'T <t@e>')
    for commit_id in (via_str, via_bytes):
        commit = store[commit_id]
        raw_lines = commit.as_raw_string().split(b'\n')
        parent_lines = [ln for ln in raw_lines if ln.startswith(b'parent ')]
        assert parent_lines == [b'parent ' + parent_hex.encode()]
        # 整行必须是可打印 ASCII（二进制乱码会直接失败）
        assert all(32 <= byte <= 126 for line in raw_lines for byte in line)


# ---------------------------------------------------------------------------
def test_build_tree_merges_remote_entries_and_skips_remote_objects():
    store = MemoryRepo().object_store
    remote = (
        RemoteTreeEntry('keep.txt', 0o100644, '1' * 40),
        RemoteTreeEntry('nested/link', 0o120000, '2' * 40),
        RemoteTreeEntry('vendor', 0o160000, '3' * 40),
        RemoteTreeEntry('replace.txt', 0o100644, '4' * 40),
    )
    tree_id = build_tree(
        store,
        (('replace.txt', b'new-content', 0o100644), ('new.txt', b'added', 0o100755)),
        base_entries=remote,
    )
    entries = _flatten_tree(store, tree_id)

    assert entries['keep.txt'] == (0o100644, b'1' * 40)
    assert entries['nested/link'] == (0o120000, b'2' * 40)
    assert entries['vendor'] == (0o160000, b'3' * 40)
    assert store[entries['replace.txt'][1]].data == b'new-content'
    assert store[entries['new.txt'][1]].data == b'added'
    assert entries['new.txt'][0] == 0o100755

    commit_id = build_commit(store, tree_id, [], 'merge', b'T <t@e>')
    objects = collect_local_objects(store, commit_id)
    for entry in remote:
        if entry.path != 'replace.txt':
            assert entry.sha.encode() not in objects


def test_overlay_replaces_file_and_directory_in_both_directions():
    store = MemoryRepo().object_store
    base = (
        RemoteTreeEntry('file-to-dir', 0o100644, '1' * 40),
        RemoteTreeEntry('dir-to-file/child.txt', 0o100644, '2' * 40),
    )
    tree_id = build_tree(
        store,
        (
            ('file-to-dir/child.txt', b'directory-now', 0o100644),
            ('dir-to-file', b'file-now', 0o100644),
        ),
        base_entries=base,
    )
    entries = _flatten_tree(store, tree_id)
    assert set(entries) == {'file-to-dir/child.txt', 'dir-to-file'}
    assert store[entries['file-to-dir/child.txt'][1]].data == b'directory-now'
    assert store[entries['dir-to-file'][1]].data == b'file-now'


def test_overlay_commit_reads_base_tree_and_preserves_old_attributes():
    remote = (RemoteTreeEntry('keep.txt', 0o100644, '1' * 40),)
    api = FakeMergeApi(_snapshot_existing(), remote, b'*.custom filter=lfs diff=lfs merge=lfs -text\n')
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(_config(), api=api, transport_factory=lambda repo: (transport, f'/{repo}'))

    outcome = committer.commit(_request(mode='overlay'))

    assert outcome.base_commit == OLD_HEAD
    assert api.tree_calls == [('fyjuser/fyj-test', OLD_HEAD)]
    assert api.file_calls == [('fyjuser/fyj-test', OLD_HEAD, '.gitattributes')]
    assert b'1' * 40 not in transport.produced_shas


def test_overlay_rejects_backend_without_read_capabilities():
    committer = _committer(_snapshot_existing(), FakeTransport())
    with pytest.raises(ValueError, match='不支持 overlay'):
        committer.commit(_request(mode='overlay'))


def test_merge_gitattributes_appends_only_missing_lines():
    request = _request(mode='overlay', extra_lfs_patterns=('"/literal.bin"',))
    entries = _merge_gitattributes(
        request,
        ('*.bin',),
        base_content=b'*.custom filter=lfs diff=lfs merge=lfs -text\n*.bin filter=lfs diff=lfs merge=lfs -text\n',
    )
    content = next(content for path, content, _mode in entries if path == '.gitattributes')
    assert content.startswith(b'*.custom filter=lfs diff=lfs merge=lfs -text\n')
    assert content.count(b'*.bin filter=lfs diff=lfs merge=lfs -text\n') == 1
    assert b'"/literal.bin" filter=lfs diff=lfs merge=lfs -text\n' in content


# .gitattributes 三策略
# ---------------------------------------------------------------------------


def test_render_gitattributes_line_format():
    content = _render_gitattributes(('*.bin', 'saved_model/**/*'))
    assert (
        content == b'*.bin filter=lfs diff=lfs merge=lfs -text\nsaved_model/**/* filter=lfs diff=lfs merge=lfs -text\n'
    )


def test_merge_auto_injects_and_overrides():
    request = _request(
        files=(
            TreeFile('.gitattributes', b'custom line\n'),
            TreeFile('data/a.json', b'{}'),
        )
    )
    entries = _merge_gitattributes(request, ('*.bin',))
    names = [path for path, _c, _m in entries]
    # 调用方自带的 .gitattributes 被 AUTO 生成内容覆盖（仅保留一份）
    assert names.count('.gitattributes') == 1
    ga = dict((p, c) for p, c, _m in entries)['.gitattributes']
    assert ga == _render_gitattributes(('*.bin',))


def test_merge_auto_appends_extra_patterns():
    """阈值兜底字面模式追加在内置模板之后；与模板重复时去重保序。"""
    request = _request(extra_lfs_patterns=('"/raw/big.dat"', '*.bin'))
    entries = _merge_gitattributes(request, ('*.bin',))
    ga = dict((p, c) for p, c, _m in entries)['.gitattributes']
    # '*.bin' 与 extras 重复 → 只出现一次；字面模式追加在后
    assert ga == _render_gitattributes(('*.bin', '"/raw/big.dat"'))


def test_extra_patterns_ignored_under_custom_and_none():
    """CUSTOM / NONE 策略下声明由调用方全权负责，extra_lfs_patterns 被忽略。"""
    custom = _merge_gitattributes(
        _request(
            policy=GitattributesPolicy.CUSTOM,
            gitattributes_content=b'mine\n',
            extra_lfs_patterns=('"/raw/big.dat"',),
        ),
        ('*.bin',),
    )
    assert dict((p, c) for p, c, _m in custom)['.gitattributes'] == b'mine\n'

    kept = _merge_gitattributes(
        _request(
            files=(TreeFile('.gitattributes', b'caller\n'),),
            policy=GitattributesPolicy.NONE,
            extra_lfs_patterns=('"/raw/big.dat"',),
        ),
        ('*.bin',),
    )
    assert dict((p, c) for p, c, _m in kept)['.gitattributes'] == b'caller\n'


def test_merge_custom_overrides_and_none_keeps():
    files = (TreeFile('.gitattributes', b'caller line\n'), TreeFile('a.txt', b'a'))
    custom = _merge_gitattributes(
        _request(files=files, policy=GitattributesPolicy.CUSTOM, gitattributes_content=b'my rules\n'),
        ('*.bin',),
    )
    assert dict((p, c) for p, c, _m in custom)['.gitattributes'] == b'my rules\n'

    kept = _merge_gitattributes(_request(files=files, policy=GitattributesPolicy.NONE), ('*.bin',))
    assert dict((p, c) for p, c, _m in kept)['.gitattributes'] == b'caller line\n'

    no_ga = _merge_gitattributes(_request(policy=GitattributesPolicy.NONE), ('*.bin',))
    assert '.gitattributes' not in [p for p, _c, _m in no_ga]


def test_auto_merge_reconciles_nested_lfs_pointer_without_creating_attribute():
    old = b'*.bin -filter -diff -merge -text\n'
    pointer = b'version https://git-lfs.github.com/spec/v1\n' + b'oid sha256:' + b'a' * 64 + b'\nsize 123\n'
    entries = (
        RemoteTreeEntry('keep.txt', 0o100644, '1' * 40),
        RemoteTreeEntry('sub/.gitattributes', 0o100644, '2' * 40),
    )
    api = MappingMergeApi(_snapshot_existing(), entries, {'.gitattributes': None, 'sub/.gitattributes': old})
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(_config(), api=api, transport_factory=lambda repo: (transport, f'/{repo}'))
    request = _request(mode='overlay', files=(TreeFile('sub/big.bin', pointer),))

    outcome = committer.commit(request)
    expected_attribute = old + b'"/big.bin" filter=lfs diff=lfs merge=lfs -text\n'

    assert dict(outcome.expected_blobs)['sub/big.bin'] == Blob.from_string(pointer).id.decode()
    assert dict(outcome.expected_blobs)['sub/.gitattributes'] == Blob.from_string(expected_attribute).id.decode()
    assert (
        dict(outcome.expected_blobs)['.gitattributes']
        == Blob.from_string(_render_gitattributes(_config().effective_lfs_patterns)).id.decode()
    )
    assert api.file_calls == [
        ('fyjuser/fyj-test', OLD_HEAD, '.gitattributes'),
        ('fyjuser/fyj-test', OLD_HEAD, 'sub/.gitattributes'),
    ]
    assert set(dict(outcome.expected_blobs)) == {'keep.txt', '.gitattributes', 'sub/big.bin', 'sub/.gitattributes'}


def test_auto_merge_adds_negative_only_to_existing_root_attribute(tmp_path):
    local = tmp_path / 'a.custom'
    local.write_bytes(b'plain bytes')
    old = b'*.custom filter=lfs diff=lfs merge=lfs -text\n'
    entries = (RemoteTreeEntry('keep.txt', 0o100644, '1' * 40),)
    api = MappingMergeApi(_snapshot_existing(), entries, {'.gitattributes': old})
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(_config(), api=api, transport_factory=lambda repo: (transport, f'/{repo}'))
    request = _request(mode='overlay', files=(TreeFile('data/a.custom', local),))

    outcome = committer.commit(request)
    generated_root = _merge_gitattributes(request, _config().effective_lfs_patterns, base_content=old)[-1][1]
    assert isinstance(generated_root, bytes)
    expected_root = generated_root + b'"/data/a.custom" -filter -diff -merge -text\n'

    assert dict(outcome.expected_blobs)['.gitattributes'] == Blob.from_string(expected_root).id.decode()
    assert api.file_calls == [('fyjuser/fyj-test', OLD_HEAD, '.gitattributes')]
    assert 'data/.gitattributes' not in dict(outcome.expected_blobs)


def test_auto_replace_does_not_treat_pointer_shaped_plain_bytes_as_lfs():
    pointer_shaped_text = b'version https://git-lfs.github.com/spec/v1\n' + b'oid sha256:' + b'a' * 64 + b'\nsize 123\n'
    transport = FakeTransport(result=_ok_result())
    request = _request(files=(TreeFile('docs/example.txt', pointer_shaped_text),))

    outcome = _committer(_snapshot_new(), transport).commit(request)

    expected_root = _render_gitattributes(_config().effective_lfs_patterns)
    assert dict(outcome.expected_blobs)['.gitattributes'] == Blob.from_string(expected_root).id.decode()
    assert dict(outcome.expected_blobs)['docs/example.txt'] == Blob.from_string(pointer_shaped_text).id.decode()
    assert set(dict(outcome.expected_blobs)) == {'.gitattributes', 'docs/example.txt'}


def test_auto_policy_end_to_end_in_tree():
    """AUTO 策略真实走完 commit()：显式清单包含新提交与 .gitattributes blob。"""
    transport = FakeTransport(result=_ok_result(), advertised={REF: None})
    committer = _committer(_snapshot_new(), transport)
    committer.commit(_request(files=(TreeFile('data/a.json', b'{}'),)))

    # 清单构成：commit + 根 tree + data 子 tree + 2 个 blob（a.json 与 .gitattributes）
    assert len(transport.produced_shas) == 5
    _path, update_refs, _gen = transport.pack_calls[0]
    new_sha = update_refs({REF: None})[REF]
    # update_refs 返回 40 字节 hex；produced_shas 是 pack 生成器的 20 字节原始 sha
    hex_sha = new_sha.decode() if isinstance(new_sha, bytes) else new_sha
    assert bytes.fromhex(hex_sha) in transport.produced_shas


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('repo', ['', 'noseparator', 'a/b/c', ' a/b', 'a//b'])
def test_invalid_repo_rejected(repo):
    with pytest.raises(ValueError):
        _committer(_snapshot_new(), FakeTransport()).commit(_request(repo=repo))


@pytest.mark.parametrize('branch', ['', '-bad', 'refs/heads/x', 'a..b', 'a b', 'x.lock'])
def test_invalid_branch_rejected(branch):
    with pytest.raises(ValueError):
        _committer(_snapshot_new(), FakeTransport()).commit(_request(branch=branch))


def test_custom_policy_requires_content():
    with pytest.raises(ValueError):
        _committer(_snapshot_new(), FakeTransport()).commit(
            _request(policy=GitattributesPolicy.CUSTOM, gitattributes_content=None)
        )


@pytest.mark.parametrize('path', ['../x', 'a/../b', '.git/config', 'a/.git/x', 'x\\y', 'a//b'])
def test_invalid_file_path_rejected(path):
    files = (TreeFile(path, b'x'),)
    with pytest.raises(ValueError):
        _committer(_snapshot_new(), FakeTransport()).commit(_request(files=files))


def test_duplicate_path_rejected():
    files = (TreeFile('a.txt', b'1'), TreeFile('a.txt', b'2'))
    with pytest.raises(ValueError):
        _committer(_snapshot_new(), FakeTransport()).commit(_request(files=files))


def test_invalid_mode_rejected():
    files = (TreeFile('a.txt', b'1', mode=0o100600),)
    with pytest.raises(ValueError):
        _committer(_snapshot_new(), FakeTransport()).commit(_request(files=files))


@pytest.mark.parametrize('mode', ['replace', 'merge'])
def test_legacy_commit_mode_rejected(mode):
    with pytest.raises(ValueError, match='不支持的提交模式'):
        _committer(_snapshot_new(), FakeTransport()).commit(_request(mode=mode))


@pytest.mark.parametrize('author', [('bad\nname', 'a@b.c'), ('ok', 'bad<email>'), ('', 'a@b.c')])
def test_invalid_author_rejected(author):
    with pytest.raises(ValueError):
        _committer(_snapshot_new(), FakeTransport()).commit(_request(author_name=author[0], author_email=author[1]))


def test_unresolved_config_rejected():
    with pytest.raises(ValueError):
        DulwichCommitter(HubConfig())


def test_new_branch_builds_root_commit(monkeypatch):
    from inmind_hub.committer import dulwich_git as module

    seen_parents = []
    original = module.build_commit

    def spy(store, tree_id, parents, *args):
        seen_parents.append(list(parents))
        return original(store, tree_id, parents, *args)

    monkeypatch.setattr(module, 'build_commit', spy)
    transport = FakeTransport(result=_ok_result())
    _committer(_snapshot_new(), transport).commit(_request())

    assert seen_parents == [[]]


def test_programming_error_is_not_mislabeled_as_unknown_result():
    transport = FakeTransport(error=ValueError('local implementation bug'))
    committer = _committer(_snapshot_new(), transport)

    with pytest.raises(ValueError, match='local implementation bug'):
        committer.commit(_request())


def test_commit_freezes_blob_identities_before_returning():
    outcome = _committer(_snapshot_new(), FakeTransport(result=_ok_result())).commit(_request())
    identities = dict(outcome.expected_blobs)

    assert identities['data/labels.json'] == Blob.from_string(b'{"ok": true}\n').id.decode()
    assert '.gitattributes' in identities


@pytest.mark.parametrize('error', [ConnectionError('reset by peer'), TimeoutError()])
def test_result_unknown_carries_frozen_blob_identities(error):
    with pytest.raises((InmindExportResultUnknown, InmindExportTimeout)) as info:
        _committer(_snapshot_new(), FakeTransport(error=error)).commit(_request())

    identities = dict(info.value.expected_blobs)
    assert identities['data/labels.json'] == Blob.from_string(b'{"ok": true}\n').id.decode()
    assert 'expected_blobs' not in info.value.to_dict()


# ---------------------------------------------------------------------------
# 相同最终树复用已有提交（显式 opt-in）
# ---------------------------------------------------------------------------


def _existing_blob_entry(path: str, content: bytes, mode: int = 0o100644) -> RemoteTreeEntry:
    return RemoteTreeEntry(path, mode, Blob.from_string(content).id.decode())


def test_reuse_identical_replace_returns_existing_head_without_creating_or_pushing():
    content = b'stable tree\n'
    api = FakeMergeApi(_snapshot_existing(), (_existing_blob_entry('note.txt', content),), None)
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(
        _config(reuse_identical_commit=True), api=api, transport_factory=lambda repo: (transport, f'/{repo}')
    )
    request = _request(
        files=(TreeFile('note.txt', content),),
        policy=GitattributesPolicy.NONE,
    )

    outcome = committer.commit(request)

    assert outcome.commit_sha == outcome.base_commit == OLD_HEAD
    assert outcome.created is False
    assert dict(outcome.expected_blobs) == {'note.txt': Blob.from_string(content).id.decode()}
    assert transport.pack_calls == []
    assert api.tree_calls == [('fyjuser/fyj-test', OLD_HEAD)]


@pytest.mark.parametrize(
    ('old_content', 'old_mode', 'new_content', 'new_mode'),
    [
        (b'same length\n', 0o100644, b'different!\n', 0o100644),
        (b'mode only\n', 0o100644, b'mode only\n', 0o100755),
    ],
)
def test_reuse_creates_commit_when_content_or_mode_differs(old_content, old_mode, new_content, new_mode):
    api = FakeMergeApi(_snapshot_existing(), (_existing_blob_entry('note.txt', old_content, old_mode),), None)
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(
        _config(reuse_identical_commit=True), api=api, transport_factory=lambda repo: (transport, f'/{repo}')
    )
    request = _request(
        files=(TreeFile('note.txt', new_content, mode=new_mode),),
        policy=GitattributesPolicy.NONE,
    )

    outcome = committer.commit(request)

    assert outcome.commit_sha != OLD_HEAD
    assert outcome.base_commit == OLD_HEAD
    assert len(transport.pack_calls) == 1


def test_reuse_identical_overlay_also_returns_existing_head():
    content = b'merged same\n'
    entries = (_existing_blob_entry('note.txt', content), _existing_blob_entry('keep.txt', b'old'))
    api = FakeMergeApi(_snapshot_existing(), entries, None)
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(
        _config(reuse_identical_commit=True), api=api, transport_factory=lambda repo: (transport, f'/{repo}')
    )
    request = _request(
        files=(TreeFile('note.txt', content),),
        policy=GitattributesPolicy.NONE,
        mode='overlay',
    )

    outcome = committer.commit(request)

    assert outcome.commit_sha == outcome.base_commit == OLD_HEAD
    assert transport.pack_calls == []


def test_orphan_never_reuses_identical_head_or_reads_old_tree():
    content = b'stable tree\n'
    entries = (_existing_blob_entry('stale.txt', b'old'),)
    api = FakeMergeApi(_snapshot_existing(), entries, b'*.txt filter=lfs\n')
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(
        _config(reuse_identical_commit=True), api=api, transport_factory=lambda repo: (transport, f'/{repo}')
    )
    request = _request(
        files=(TreeFile('note.txt', content),),
        policy=GitattributesPolicy.NONE,
        mode='orphan',
    )

    outcome = committer.commit(request)

    assert outcome.commit_sha != OLD_HEAD
    assert outcome.base_commit is None
    assert outcome.created is False
    assert dict(outcome.expected_blobs) == {'note.txt': Blob.from_string(content).id.decode()}
    assert len(transport.pack_calls) == 1
    assert api.tree_calls == []
    assert api.file_calls == []


def test_reuse_disabled_by_default_still_creates_new_commit_for_same_tree():
    content = b'stable tree\n'
    api = FakeMergeApi(_snapshot_existing(), (_existing_blob_entry('note.txt', content),), None)
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(_config(), api=api, transport_factory=lambda repo: (transport, f'/{repo}'))
    request = _request(files=(TreeFile('note.txt', content),), policy=GitattributesPolicy.NONE)

    outcome = committer.commit(request)

    assert outcome.commit_sha != OLD_HEAD
    assert outcome.base_commit == OLD_HEAD
    assert len(transport.pack_calls) == 1
    assert api.tree_calls == []  # 默认关闭不为复用额外读取基础树


def test_reuse_enabled_new_branch_has_no_existing_commit_to_reuse():
    transport = FakeTransport(result=_ok_result(), advertised={REF: None})
    committer = DulwichCommitter(
        _config(reuse_identical_commit=True),
        api=FakeApi(_snapshot_new()),
        transport_factory=lambda repo: (transport, f'/{repo}'),
    )
    outcome = committer.commit(_request(policy=GitattributesPolicy.NONE))
    assert outcome.base_commit is None
    assert outcome.created is True
    assert len(transport.pack_calls) == 1


def test_empty_overlay_creates_new_unchanged_tree_commit_by_default():
    content = b'keep me\n'
    entries = (_existing_blob_entry('keep.txt', content),)
    api = FakeMergeApi(_snapshot_existing(), entries, None)
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(_config(), api=api, transport_factory=lambda repo: (transport, f'/{repo}'))
    request = _request(files=(), policy=GitattributesPolicy.NONE, mode='overlay')

    outcome = committer.commit(request)

    assert outcome.commit_sha != OLD_HEAD
    assert outcome.base_commit == OLD_HEAD
    assert outcome.created is False
    assert len(transport.pack_calls) == 1
    assert dict(outcome.expected_blobs) == {'keep.txt': Blob.from_string(content).id.decode()}


def test_empty_overlay_with_reuse_identical_returns_existing_head():
    content = b'keep me\n'
    entries = (_existing_blob_entry('keep.txt', content),)
    api = FakeMergeApi(_snapshot_existing(), entries, None)
    transport = FakeTransport(result=_ok_result(), advertised={REF: OLD_HEAD.encode()})
    committer = DulwichCommitter(
        _config(reuse_identical_commit=True), api=api, transport_factory=lambda repo: (transport, f'/{repo}')
    )
    request = _request(files=(), policy=GitattributesPolicy.NONE, mode='overlay')

    outcome = committer.commit(request)

    assert outcome.commit_sha == outcome.base_commit == OLD_HEAD
    assert outcome.created is False
    assert transport.pack_calls == []


def test_empty_commit_and_orphan_create_empty_tree_without_gitattributes():
    for mode, snapshot, advertised, expected_base in (
        ('commit', _snapshot_existing(), {REF: OLD_HEAD.encode()}, OLD_HEAD),
        ('orphan', _snapshot_existing(), {REF: OLD_HEAD.encode()}, None),
        ('commit', _snapshot_new(), {REF: None}, None),
    ):
        transport = FakeTransport(result=_ok_result(), advertised=advertised)
        committer = DulwichCommitter(
            _config(),
            api=FakeApi(snapshot),
            transport_factory=lambda repo, transport=transport: (transport, f'/{repo}'),
        )
        request = _request(
            files=(),
            policy=GitattributesPolicy.AUTO,
            gitattributes_content=b'ignored\n',
            extra_lfs_patterns=('*.bin',),
            mode=mode,
        )
        # 容错编排在零成功项时显式传 NONE，committer 不会自行生成 .gitattributes。
        request = CommitRequest(
            repo=request.repo,
            branch=request.branch,
            files=(),
            message=request.message,
            author_name=request.author_name,
            author_email=request.author_email,
            policy=GitattributesPolicy.NONE,
            mode=mode,
        )
        outcome = committer.commit(request)
        assert outcome.base_commit == expected_base
        assert outcome.expected_blobs == ()
        assert len(transport.pack_calls) == 1
