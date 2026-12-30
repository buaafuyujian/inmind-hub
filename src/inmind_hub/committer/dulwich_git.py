"""dulwich 实现：无 git 二进制的纯 Python 提交器（docs/08 方案 A，C13 A2c 路线）。

模块拆分（与 downloader/uploader 子包同风格，每个函数职责单一、可独立单测）：

- 输入校验   ``_validate_request`` / ``_validate_tree_file``   调用方参数
- 策略合并   ``_merge_gitattributes`` / ``_render_gitattributes``  .gitattributes 三策略
- 树构造     ``build_tree``            递归写 blob/子树（dulwich 自动排序）
- 提交构造   ``build_commit``          父提交 = 已存在目标分支头 SHA；新分支为无父根提交
- 清单收集   ``collect_local_objects`` 缺父自然截断的显式对象清单
- 推送       ``DulwichCommitter._push`` 底层 send_pack + CAS + 结果判定

关键事实全部来自 C13 spike 的真实环境验证（docs/08 附录）：

1. ``porcelain.push`` 在本地缺父场景必然 KeyError（MissingObjectFinder
   会把缺失父对象列入发送集），因此必须绕过它，直接调
   ``client.send_pack(path, update_refs, generate_pack_data)`` 并自带
   pack 生成器；
2. dulwich 对"服务端拒绝单个 ref"**不抛异常**：拒绝原因在
   ``SendPackResult.ref_status[ref]``（None=成功，str=拒绝消息），
   调用方必须主动检查，否则拒绝会被静默吞掉、误判推送成功；
3. ``update_refs(refs)`` 返回 ``{ref: new_sha}`` 而不是 (old, new)
   元组 —— old 由客户端从服务端通告的 refs 快照自动填入（协议 v0
   的 CAS 语义），非快进覆盖天然成立，这就是 force push 的协议层表达；
4. ``Commit.author_timezone / commit_timezone`` 必须是 int 秒偏移
   （用 0）；网上旧教程的 b'+0000' 会在 format_timezone 里 TypeError；
5. Windows 上 dulwich 的 pack 文件句柄不释放会拦住临时目录清理，
   必须显式 ``Repo.close()`` + ``ignore_cleanup_errors=True``。
"""

from __future__ import annotations

import logging
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import urllib3.exceptions
from dulwich.client import HTTPUnauthorized, SendPackResult
from dulwich.object_store import generate_unpacked_objects
from dulwich.objects import Blob, Commit, ObjectID, Tree
from dulwich.repo import Repo

from ..config import HubConfig
from ..errors import (
    BranchChanged,
    GitCommitFailed,
    PublishResultUnknown,
    PublishTimeout,
    PushRejected,
    RepositoryAuthenticationError,
)
from ..git_transport import create_git_transport
from ..paths import valid_branch_name, valid_relative_path
from .base import (
    CommitOutcome,
    CommitRequest,
    GitattributesPolicy,
    MergeRepoApi,
    RemoteTreeEntry,
    RepoApi,
    RepoSnapshot,
    TreeFile,
    require_merge_api,
    require_remote_tree_api,
)
from .gitattributes_overrides import apply_auto_gitattributes

logger = logging.getLogger(__name__)

# 树构造统一使用 (path, content, mode) 三元组，files 合并 .gitattributes 后也归一化为此形态
TreeEntry = tuple[str, bytes | Path, int]


def _validate_request(request: CommitRequest) -> None:
    """调用方输入校验：非法输入是编程错误，抛 ValueError 而非传输错误。"""
    if request.mode not in ('commit', 'overlay', 'orphan'):
        raise ValueError(f'不支持的提交模式: {request.mode!r}')
    if not valid_relative_path(request.repo) or len(request.repo.split('/')) != 2:
        raise ValueError('仓库名必须是 owner/repo 形式')
    if not valid_branch_name(request.branch):
        raise ValueError('分支名不合法')
    if not request.message:
        raise ValueError('提交说明不能为空')
    _validate_author(request.author_name, request.author_email)
    if request.policy is GitattributesPolicy.CUSTOM and request.gitattributes_content is None:
        raise ValueError('policy=GitattributesPolicy.CUSTOM 时必须提供 gitattributes_content')
    seen: set[str] = set()
    for item in request.files:
        _validate_tree_file(item, seen)


def _validate_author(name: str, email: str) -> None:
    """作者身份会写入提交对象的 ident 行，必须排除换行/尖括号注入。"""
    for label, value in (('作者姓名', name), ('作者邮箱', email)):
        if not value:
            raise ValueError(f'{label}不能为空')
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value) or '<' in value or '>' in value:
            raise ValueError(f'{label}含有非法字符')


def _validate_tree_file(item: TreeFile, seen: set[str]) -> None:
    """单个树条目的路径/模式位校验；重复路径在编程层就拒绝，不留给 git。"""
    if not valid_relative_path(item.path):
        raise ValueError(f'仓库相对路径不合法: {item.path!r}')
    if any(part == '.git' for part in item.path.split('/')):
        # .git 段由 git 实现保留（且大小写不敏感），用户文件不得占用
        raise ValueError(f'仓库相对路径不得包含 .git 段: {item.path!r}')
    if item.mode not in (0o100644, 0o100755):
        raise ValueError(f'不支持的文件模式: {oct(item.mode)}（仅支持 0o100644/0o100755）')
    if item.path in seen:
        raise ValueError(f'files 中存在重复路径: {item.path!r}')
    seen.add(item.path)


def _render_gitattributes(patterns: Sequence[str]) -> bytes:
    """把 LFS pattern 清单渲染为根 .gitattributes 内容（HF 模板同款行格式）。"""
    lines = [f'{pattern} filter=lfs diff=lfs merge=lfs -text' for pattern in patterns]
    return ('\n'.join(lines) + '\n').encode()


def _merge_gitattributes(
    request: CommitRequest,
    patterns: tuple[str, ...],
    *,
    base_content: bytes | None = None,
) -> tuple[TreeEntry, ...]:
    """按策略生成根 .gitattributes 并与 files 合并，归一化为三元组清单。

    AUTO / CUSTOM 模式下提交器生成的条目覆盖 files 中的同名条目；
    NONE 模式完全不注入，files 自带则原样保留。

    AUTO 渲染 = 内置/自定义模板 + request.extra_lfs_patterns（阈值兜底
    字面模式，去重保序追加在后）——后者保证"判定为 LFS 的文件"在
    .gitattributes 里必有声明行，与编排层的 LFS 判定保持一致。
    """
    entries: list[TreeEntry] = [(item.path, item.content, item.mode) for item in request.files]
    if request.policy is GitattributesPolicy.AUTO:
        entries = [entry for entry in entries if entry[0] != '.gitattributes']
        merged = tuple(dict.fromkeys((*patterns, *request.extra_lfs_patterns)))
        rendered = _render_gitattributes(merged)
        if base_content is not None:
            # overlay 保留旧规则原文，只追加当前模板中尚不存在的完整行。
            old_lines = base_content.splitlines()
            additions = [line for line in rendered.splitlines() if line not in old_lines]
            rendered = b'\n'.join([*old_lines, *additions])
            if rendered:
                rendered += b'\n'
        entries.append(('.gitattributes', rendered, 0o100644))
    elif request.policy is GitattributesPolicy.CUSTOM:
        entries = [entry for entry in entries if entry[0] != '.gitattributes']
        # 校验已保证 CUSTOM 时 content 非 None；这里防御空白内容按空文件写入
        content = request.gitattributes_content if request.gitattributes_content is not None else b''
        entries.append(('.gitattributes', content, 0o100644))
    # NONE：entries 原样返回（调用方 files 自带 .gitattributes 则保留）
    return tuple(entries)


def _entry_path(entry: TreeEntry | RemoteTreeEntry) -> str:
    """统一本次三元组与远端值对象的路径读取。"""
    return entry.path if isinstance(entry, RemoteTreeEntry) else entry[0]


def _merged_entries(
    files: Sequence[TreeEntry | RemoteTreeEntry],
    base_entries: Sequence[RemoteTreeEntry],
) -> tuple[TreeEntry | RemoteTreeEntry, ...]:
    """以 base tree 为底应用本次覆盖，同时处理文件与目录相互替换。"""
    merged: dict[str, TreeEntry | RemoteTreeEntry] = {}
    for base_entry in base_entries:
        if base_entry.path in merged:
            raise GitCommitFailed(f'Git 提交失败：远端树条目重复: {base_entry.path!r}')
        merged[base_entry.path] = base_entry
    seen: set[str] = set()
    for entry in files:
        path = _entry_path(entry)
        if path in seen:
            raise GitCommitFailed(f'Git 提交失败：树条目重复: {path!r}')
        for new_path in seen:
            if new_path.startswith(path + '/') or path.startswith(new_path + '/'):
                raise GitCommitFailed(f'Git 提交失败：路径文件/目录冲突: {path!r}')
        seen.add(path)
        for old_path in tuple(merged):
            # 同路径覆盖；新文件替换旧目录，或新目录替换旧文件时也要移除冲突项。
            if old_path == path or old_path.startswith(path + '/') or path.startswith(old_path + '/'):
                del merged[old_path]
        merged[path] = entry
    return tuple(merged.values())


def build_tree(
    store: Any,
    files: Sequence[TreeEntry | RemoteTreeEntry],
    *,
    base_entries: Sequence[RemoteTreeEntry] = (),
) -> ObjectID:
    """把本次文件与可选 base tree 合并后递归写成 git tree。

    远端旧条目只保存模式与 SHA，直接引用即可；只有本次新文件才创建 blob。
    dulwich 的 ``Tree.add`` 后 ``iteritems()`` 会按 git 规则自动排序。
    """
    tree = Tree()
    entries: dict[str, TreeEntry | RemoteTreeEntry] = {}
    subdirs: dict[str, list[TreeEntry | RemoteTreeEntry]] = {}
    for entry in _merged_entries(files, base_entries):
        head, _, rest = _entry_path(entry).partition('/')
        if rest:
            # 递归层只保留相对路径；RemoteTreeEntry 也必须同步改写 path，防止目录层级重复。
            child = (
                RemoteTreeEntry(path=rest, mode=entry.mode, sha=entry.sha)
                if isinstance(entry, RemoteTreeEntry)
                else (rest, entry[1], entry[2])
            )
            subdirs.setdefault(head, []).append(child)
        else:
            if head in entries:
                raise GitCommitFailed(f'Git 提交失败：树条目重复: {head!r}')
            entries[head] = entry
    conflict = set(entries) & set(subdirs)
    if conflict:
        raise GitCommitFailed(f'Git 提交失败：路径文件/目录冲突: {sorted(conflict)[0]!r}')
    for name in sorted(entries):
        entry = entries[name]
        if isinstance(entry, RemoteTreeEntry):
            # 服务端已经持有旧对象，本地无需也不能伪造其内容。
            tree.add(name.encode(), entry.mode, ObjectID(entry.sha.encode()))
            continue
        # 每次仅读取当前新 blob，避免整棵普通文件树同时驻留内存。
        data = entry[1].read_bytes() if isinstance(entry[1], Path) else entry[1]
        blob = Blob.from_string(data)
        store.add_object(blob)
        tree.add(name.encode(), entry[2], ObjectID(blob.id))
        del data, blob
    for name in sorted(subdirs):
        sub_id = build_tree(store, subdirs[name])
        tree.add(name.encode(), 0o040000, sub_id)
    store.add_object(tree)
    return tree.id


def build_commit(
    store: Any,
    tree_id: bytes,
    # 接受 str 是有意的防御性规整（docstring 已记录勿回退），签名如实反映。
    parents: Sequence[bytes | str],
    message: str,
    author: bytes,
) -> bytes:
    """构造提交对象并入库；parents 指向的对象可以不在本地 store（A2 核心场景）。

    author 形如 ``b'Name <email>'``（调用方负责校验不含换行与尖括号）。
    """
    now = int(time.time())
    commit = Commit()
    commit.tree = tree_id
    # parents 必须是 40 字节 ASCII hex：dulwich 的序列化是 b"parent " + 元素原样
    # 拼写，若误传 bytes.fromhex() 得到的 20 字节原始 SHA，pack 里的 parent 行
    # 会是二进制乱码 —— 本地 rev-list 报 invalid object，服务端 receive-pack
    # 表现为 "missing necessary objects"（C14 抓包对比实验实锤，勿回退）。
    # 这里统一规整 str/bytes → hex bytes，非法输入按编程错误抛 ValueError。
    hex_parents: list[ObjectID] = []
    for parent in parents:
        if isinstance(parent, str):
            parent = parent.encode()
        if len(parent) != 40:
            raise ValueError(f'父提交必须是 40 字节 ASCII hex，得到 {len(parent)} 字节（疑为原始二进制 SHA）')
        hex_parents.append(ObjectID(parent))
    commit.parents = hex_parents
    commit.author = commit.committer = author
    commit.author_time = commit.commit_time = now
    # dulwich 1.x 要求 int（秒级 UTC 偏移）；旧教程的 b'+0000' 会 TypeError
    commit.author_timezone = commit.commit_timezone = 0
    commit.encoding = b'UTF-8'
    commit.message = message.encode()
    store.add_object(commit)
    return commit.id


def collect_local_objects(store: Any, head: bytes) -> list[bytes]:
    """从 head 起收集"本地 store 实际持有"的全部对象（commit→tree→blob）。

    父提交仅在本地存在时才递归下钻 —— 仅服务端持有的缺失父对象自然
    截断，不会被列入清单。返回的清单即"缺父 push"要显式发送的对象集合
    （spike A2c）：新提交 + 树 + blob，父链对象由服务端持有。
    """
    objects: list[bytes] = []
    seen: set[bytes] = set()

    def walk(obj_id: bytes) -> None:
        if obj_id not in store:
            # overlay 新 tree 会引用服务端旧 blob；这些对象不需要也不应重新打包。
            return
        if obj_id in seen:
            return
        seen.add(obj_id)
        objects.append(obj_id)
        obj = store[obj_id]
        if isinstance(obj, Commit):
            for parent in obj.parents:
                if parent in store:  # 缺父不下钻：服务端已持有，无需发送
                    walk(parent)
            walk(obj.tree)
        elif isinstance(obj, Tree):
            for _name, _mode, child in obj.iteritems():
                walk(child)

    walk(head)
    return objects


def _raise_if_ref_rejected(result: SendPackResult, ref: bytes) -> None:
    """服务端逐 ref 拒绝（分支保护等）→ PushRejected。

    dulwich 对拒绝不抛异常（spike 结论 2），必须主动检查 ref_status：
    值为 str 即服务端拒绝消息。服务端原文只进 debug 日志 —— 错误码
    体系的安全约束要求异常不携带外部响应正文。
    """
    refuse = (result.ref_status or {}).get(ref)
    if refuse is not None:
        logger.debug('Gitea 拒绝更新 %s: %s', ref.decode('utf-8', 'replace'), refuse)
        raise PushRejected


def collect_blob_identities(store: Any, tree_id: bytes, *, prefix: str = '') -> tuple[tuple[str, str], ...]:
    """读取刚构造的树，冻结完整叶子路径及 blob SHA，供推送后核验。"""
    tree = store[tree_id]
    if not isinstance(tree, Tree):
        raise GitCommitFailed('Git 提交失败：提交根对象不是 tree')
    identities: list[tuple[str, str]] = []
    for name, mode, child in tree.iteritems():
        path = f'{prefix}{name.decode("utf-8")}'
        if mode == 0o040000:
            identities.extend(collect_blob_identities(store, child, prefix=f'{path}/'))
        else:
            identities.append((path, child.decode()))
    return tuple(sorted(identities))


class DulwichCommitter:
    """基于 dulwich 的无 git 二进制提交器（同步）。

    api 与 transport_factory 都是可注入的测试缝：

    - ``api``               RepoApi，默认 ``GiteaCommitBackend``（Gitea REST）；
    - ``transport_factory`` ``(repo) -> (client, path)``，默认用
      ``create_git_transport`` 构造带显式连接/读取超时的 HTTP 客户端
      （HTTPS Basic：任意非空 username + token 作 password，spike A5）。
    """

    def __init__(
        self,
        config: HubConfig,
        api: RepoApi | None = None,
        transport_factory: Callable[[str], tuple[Any, str]] | None = None,
    ) -> None:
        if not config.base_url:
            raise ValueError('config.base_url 不能为空（需先 resolve()）')
        if config.connect_timeout is None or config.read_timeout is None:
            raise ValueError('config 需先 resolve() 再创建提交器')
        self._config = config
        if api is None:
            from .._composition import create_default_repo_api

            api = create_default_repo_api(config)
        self._api = api
        self._transport_factory = transport_factory if transport_factory is not None else self._default_transport

    # ---- 公开入口 ----

    def supports_mode(self, mode: str) -> bool:
        """声明内置提交器支持的树更新模式，供编排层在上传前核对。"""
        return mode in ('commit', 'overlay', 'orphan')

    def commit(self, request: CommitRequest) -> CommitOutcome:
        """commit 发布完整新树，overlay 保留未冲突旧条目，orphan 发布无父新根。

        commit、overlay 在已存在分支上延续历史；orphan 对任意分支都生成无父提交，
        目标任务分支更新后不再可达旧历史。推送仍以读取到的旧分支头为前提。

        失败语义（对应错误码体系）：
        - 调用方参数非法           → ValueError（编程错误，应立即修复）；
        - 目标分支推送前被他人改动 → BranchChanged（调用方决定如何处理）；
        - 服务端拒绝（分支保护等） → PushRejected（固定文案，服务端原文只进 debug 日志）；
        - 网络异常、推送结果未知   → PublishResultUnknown(candidate_commit=...)。
        - 开启 reuse_identical_commit 且最终树与目标 HEAD 相同时，返回已有 HEAD，
          commit_sha == base_commit，不创建提交也不推送。
        """
        _validate_request(request)
        snapshot = self._api.snapshot(request.repo, request.branch)
        overlay_existing = request.mode == 'overlay' and snapshot.target_exists
        base_entries: tuple[RemoteTreeEntry, ...] = ()
        base_attributes: bytes | None = None
        base_file_reader: Callable[[str], bytes | None] | None = None
        reuse_identical = (
            self._config.reuse_identical_commit is True and snapshot.target_exists and request.mode != 'orphan'
        )
        if overlay_existing:
            remote: MergeRepoApi = require_merge_api(self._api)
            assert snapshot.target_head is not None
            remote_head = snapshot.target_head
            base_entries = remote.remote_tree(request.repo, remote_head)
            if request.policy is GitattributesPolicy.AUTO:
                base_attributes = remote.remote_file(request.repo, remote_head, '.gitattributes')

            def _read_base_file(path: str) -> bytes | None:
                return remote.remote_file(request.repo, remote_head, path)

            base_file_reader = _read_base_file
        elif reuse_identical:
            # commit 的复用判定需要完整基础树叶来重建并比较树身份，不读取旧 blob。
            remote_tree = require_remote_tree_api(self._api)
            assert snapshot.target_head is not None
            base_entries = remote_tree.remote_tree(request.repo, snapshot.target_head)
        files = _merge_gitattributes(
            request,
            self._config.effective_lfs_patterns,
            base_content=base_attributes,
        )
        if request.policy is GitattributesPolicy.AUTO:
            files = apply_auto_gitattributes(
                request,
                files,
                lfs_patterns=(*self._config.effective_lfs_patterns, *request.extra_lfs_patterns),
                base_entries=base_entries if overlay_existing else (),
                read_base_file=base_file_reader,
            )
        ref = f'refs/heads/{request.branch}'
        commit_id, expected_blobs = self._build_and_push(
            request,
            snapshot,
            files,
            ref,
            base_entries=base_entries,
            reuse_identical=reuse_identical,
        )
        if commit_id is None:
            assert snapshot.target_head is not None
            return CommitOutcome(
                commit_sha=snapshot.target_head,
                base_commit=snapshot.target_head,
                created=False,
                expected_blobs=expected_blobs,
            )
        return CommitOutcome(
            # dulwich 1.x 的对象 id 是 40 字节 ASCII hex（bytes），decode 为 40 位字符串
            commit_sha=commit_id.decode(),
            base_commit=snapshot.target_head if snapshot.target_exists and request.mode != 'orphan' else None,
            created=not snapshot.target_exists,
            expected_blobs=expected_blobs,
        )

    # ---- 内部步骤：构造与推送 ----

    def _build_and_push(
        self,
        request: CommitRequest,
        snapshot: RepoSnapshot,
        files: tuple[TreeEntry, ...],
        ref: str,
        *,
        base_entries: Sequence[RemoteTreeEntry] = (),
        reuse_identical: bool = False,
    ) -> tuple[bytes | None, tuple[tuple[str, str], ...]]:
        """本地临时仓库构造对象树并推送；返回新提交 SHA 与冻结的 blob 身份。

        临时仓库用后即弃（push 只发对象，不留下本地克隆），但对象必须
        在推送完成后再关闭句柄 —— pack 生成器要回读磁盘上的对象。
        """
        # dulwich 的 Commit.parents 必须存 40 字节 ASCII hex：其序列化是`parent ` + 原样拼写，
        # 若误传 bytes.fromhex() 的 20 字节原始 SHA，线上 pack 的 parent 行会是二进制乱码，
        # 服务端 receive-pack 的 fsck/connectivity 检查必然拒绝（missing necessary objects）——
        # 抓包对比实验实锤，勿回退（见 C14 排查记录）。
        # commit、overlay 在已存在目标分支上延续历史；新分支和 orphan 使用无父根提交。
        parent = snapshot.target_head if snapshot.target_exists and request.mode != 'orphan' else None
        parents = [parent.encode()] if parent is not None else []
        author = f'{request.author_name} <{request.author_email}>'.encode()
        with tempfile.TemporaryDirectory(prefix='inmind-commit-', ignore_cleanup_errors=True) as tmp:
            repo = Repo.init(tmp)
            try:
                tree_id = build_tree(repo.object_store, files, base_entries=base_entries)
                expected_blobs = collect_blob_identities(repo.object_store, tree_id)
                if reuse_identical and build_tree(repo.object_store, (), base_entries=base_entries) == tree_id:
                    # 完整树身份一致：不构造提交对象、不调用推送，返回已有 HEAD 即可。
                    return None, expected_blobs
                commit_id = build_commit(repo.object_store, tree_id, parents, request.message, author)
                objects = collect_local_objects(repo.object_store, commit_id)
                self._push(
                    request.repo,
                    ref,
                    commit_id,
                    objects,
                    repo.object_store,
                    snapshot,
                    expected_blobs=expected_blobs,
                )
                return commit_id, expected_blobs
            finally:
                # Windows：pack 句柄不释放会拦住临时目录清理（spike 结论 5）
                repo.close()

    def _push(
        self,
        repo_name: str,
        ref: str,
        commit_id: bytes,
        objects: list[bytes],
        store: Any,
        snapshot: RepoSnapshot,
        expected_blobs: tuple[tuple[str, str], ...] = (),
    ) -> None:
        """底层 send_pack 推送（绕过 porcelain.push，spike A2c）。

        CAS 基准：目标分支"快照时头 SHA"必须与服务端通告一致；不一致
        说明推送窗口内分支被其他客户端改动，抛 BranchChanged
        直接上抛冲突，避免编排层自动用完整文件树覆盖他人提交。
        """
        client, path = self._transport_factory(repo_name)
        ref_b = ref.encode()

        def update_refs(refs: dict) -> dict:
            # dulwich 约定：返回值只给"新 SHA"（删除时给 ZERO_SHA）；old 由
            # 客户端从服务端通告的 refs 快照自动填入（协议 v0 CAS），
            # 因此非快进覆盖天然成立 —— 这就是 force push 的协议层表达。
            # 这里额外比对通告值与本地快照，实现"乐观锁"。通告值的类型
            # （bytes/str）随 dulwich 版本与协议路径变化，统一规整后比较。
            advertised = refs.get(ref_b)
            advertised_hex = advertised.decode() if isinstance(advertised, bytes) else advertised
            expected_hex = snapshot.target_head  # None 表示目标分支不应存在
            if advertised_hex != expected_hex:
                raise BranchChanged
            return {ref_b: commit_id}

        def generate_pack_data(
            have: object, want: object, ofs_delta: bool = True, progress: Callable[..., None] | None = None
        ):
            # 显式忽略 have/want：清单已确定（新提交+树+blob，缺父截断），
            # 不下钻父链；清单外对象（缺失父链）由服务端持有/去重。
            unpacked = generate_unpacked_objects(
                store,
                [(ObjectID(oid), None) for oid in objects],
                ofs_delta=ofs_delta,
                progress=progress,
            )
            return len(objects), iter(unpacked)

        try:
            result = client.send_pack(path.encode(), update_refs, generate_pack_data)
        except BranchChanged:
            raise
        except HTTPUnauthorized:
            raise RepositoryAuthenticationError from None
        except (TimeoutError, urllib3.exceptions.TimeoutError):
            # 超时与结果未知同属一类语义，但错误码沿用品义区分（S5）
            raise PublishTimeout(candidate_commit=commit_id.decode(), expected_blobs=expected_blobs) from None
        except (urllib3.exceptions.HTTPError, OSError):
            # 连接中断类异常：push 可能已被服务端接收但应答丢失，
            # 结果未知，调用方凭 candidate_commit 核对（错误码契约），
            # 绝不允许在这一层盲目重试。
            raise PublishResultUnknown(candidate_commit=commit_id.decode(), expected_blobs=expected_blobs) from None
        _raise_if_ref_rejected(result, ref_b)

    # ---- 默认传输工厂 ----

    def _default_transport(self, repo: str) -> tuple[Any, str]:
        """dulwich 智能 HTTP 传输：``base_url/owner/repo`` + Basic(username, token)。

        username 用任意非空字符串即可（Gitea 只校验 token，spike A5）；
        HTTPS Basic 由 dulwich 全程内存内处理，凭证不落盘。
        """
        return create_git_transport(self._config, repo)
