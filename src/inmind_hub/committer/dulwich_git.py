"""dulwich 实现：无 git 二进制的纯 Python 提交器（docs/08 方案 A，C13 A2c 路线）。

模块拆分（与 downloader/uploader 子包同风格，每个函数职责单一、可独立单测）：

- 输入校验   ``_validate_request`` / ``_validate_tree_file``   调用方参数
- 策略合并   ``_merge_gitattributes`` / ``_render_gitattributes``  .gitattributes 三策略
- 树构造     ``build_tree``            递归写 blob/子树（dulwich 自动排序）
- 提交构造   ``build_commit``          父提交 = 默认分支头 SHA 的新提交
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
from urllib.parse import quote

import httpx
import urllib3.exceptions
from dulwich.client import HTTPUnauthorized, SendPackResult, get_transport_and_path
from dulwich.object_store import generate_unpacked_objects
from dulwich.objects import Blob, Commit, ObjectID, Tree
from dulwich.repo import Repo

from ..config import HubConfig
from ..errors import (
    DatasetRepositoryNotFound,
    GiteaAuthenticationError,
    GiteaBaseBranchChanged,
    GiteaDefaultBranchUnavailable,
    GiteaError,
    GiteaInvalidResponse,
    GiteaPermissionDenied,
    GiteaPushRejected,
    InmindDefaultBranchOverwriteForbidden,
    InmindExportResultUnknown,
    InmindExportTimeout,
    InmindGitCommitFailed,
)
from ..http import create_sync_client
from ..paths import valid_branch_name, valid_commit, valid_relative_path
from .base import (
    CommitOutcome,
    CommitRequest,
    GitattributesPolicy,
    RepoApi,
    RepoSnapshot,
    TreeFile,
)

logger = logging.getLogger(__name__)

# 树构造统一使用 (path, content, mode) 三元组，files 合并 .gitattributes 后也归一化为此形态
TreeEntry = tuple[str, bytes | Path, int]


def _validate_request(request: CommitRequest) -> None:
    """调用方输入校验：非法输入是编程错误，抛 ValueError 而非传输错误。"""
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


def _merge_gitattributes(request: CommitRequest, patterns: tuple[str, ...]) -> tuple[TreeEntry, ...]:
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
        entries.append(('.gitattributes', _render_gitattributes(merged), 0o100644))
    elif request.policy is GitattributesPolicy.CUSTOM:
        entries = [entry for entry in entries if entry[0] != '.gitattributes']
        # 校验已保证 CUSTOM 时 content 非 None；这里防御空白内容按空文件写入
        content = request.gitattributes_content if request.gitattributes_content is not None else b''
        entries.append(('.gitattributes', content, 0o100644))
    # NONE：entries 原样返回（调用方 files 自带 .gitattributes 则保留）
    return tuple(entries)


def build_tree(store: Any, files: Sequence[TreeEntry]) -> ObjectID:
    """把扁平的 (路径, 内容, 模式) 清单递归写成一棵 git tree，返回 tree id。

    独立成纯函数的理由：树构造是提交器里最易错的一环（git 要求树条目
    按规则排序、目录与文件同名字典序混排），便于白盒单测。

    dulwich 的 ``Tree.add`` 后 ``iteritems()`` 会按 git 规则自动排序，
    序列化顺序天然合法，无需手工排序（C13 spike 验证）。
    """
    tree = Tree()
    entries: dict[str, tuple[bytes | Path, int]] = {}
    subdirs: dict[str, list[TreeEntry]] = {}
    for path, content, mode in files:
        head, _, rest = path.partition('/')
        if rest:
            subdirs.setdefault(head, []).append((rest, content, mode))
        else:
            if head in entries:
                raise InmindGitCommitFailed(f'Git 提交失败：树条目重复: {head!r}')
            entries[head] = (content, mode)
    # 文件与子目录同名（如 'a' 与 'a/b'）在 git 树里是非法冲突，提前拦截
    conflict = set(entries) & set(subdirs)
    if conflict:
        raise InmindGitCommitFailed(f'Git 提交失败：路径文件/目录冲突: {sorted(conflict)[0]!r}')
    for name in sorted(entries):
        content, mode = entries[name]
        # 条目清单只持有路径；每次仅读取当前 blob，避免整棵普通文件树同时驻留内存。
        data = content.read_bytes() if isinstance(content, Path) else content
        blob = Blob.from_string(data)
        store.add_object(blob)
        tree.add(name.encode(), mode, ObjectID(blob.id))
        # 进入子目录前释放当前文件，避免每层递归都保留最后一个 blob。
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
            raise ValueError(
                f'父提交必须是 40 字节 ASCII hex，得到 {len(parent)} 字节（疑为原始二进制 SHA）'
            )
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
    """服务端逐 ref 拒绝（分支保护等）→ GiteaPushRejected。

    dulwich 对拒绝不抛异常（spike 结论 2），必须主动检查 ref_status：
    值为 str 即服务端拒绝消息。服务端原文只进 debug 日志 —— 错误码
    体系的安全约束要求异常不携带外部响应正文。
    """
    refuse = (result.ref_status or {}).get(ref)
    if refuse is not None:
        logger.debug('Gitea 拒绝更新 %s: %s', ref.decode('utf-8', 'replace'), refuse)
        raise GiteaPushRejected


def _raise_for_status(resp: httpx.Response) -> None:
    """REST 状态码 → 固定文案异常（错误码语义平移 Label Studio gitea_client）。"""
    if resp.status_code == 401:
        raise GiteaAuthenticationError
    if resp.status_code == 403:
        raise GiteaPermissionDenied
    if resp.status_code == 404:
        raise DatasetRepositoryNotFound
    if resp.status_code >= 400:
        raise GiteaError


class _RestRepoApi:
    """默认 RepoApi：Gitea REST 读取仓库快照。

    只读两个接口：仓库信息（默认分支名 + 是否为空）与分支头 SHA。
    不 fetch 任何 git 对象 —— 提交器的父提交只需要默认分支头的 SHA
    字符串，这是方案 A 相对"浅克隆"路线的流量优势（docs/08）。

    每次请求自建同步客户端（进程级共享 SSL 上下文，开销可忽略），
    因此本类无 close 生命周期，随提交器方法调用即用即弃。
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
            default_branch = info['default_branch']
            empty = bool(info.get('empty', False))
        except (KeyError, TypeError):
            raise GiteaInvalidResponse from None
        if not default_branch or empty:
            # 空仓库没有有效提交可作父提交（git_client.py 语义平移）
            raise GiteaDefaultBranchUnavailable
        base_commit = self._branch_head(repo, default_branch, missing_ok=False)
        assert base_commit is not None  # missing_ok=False 时缺失即抛错
        target_head = self._branch_head(repo, branch, missing_ok=True)
        return RepoSnapshot(
            default_branch=default_branch,
            base_commit=base_commit,
            target_exists=target_head is not None,
            target_head=target_head,
        )

    # ---- REST 小工具 ----

    def _request(self, method: str, path: str) -> httpx.Response:
        headers = {'Authorization': f'token {self._token}'} if self._token else {}
        with create_sync_client(self._config) as client:
            # 完整 URL = base + 路径；REST 地址固定，path 由调用方拼装
            return client.request(method, f'{self._base}{path}', headers=headers)

    def _get_json(self, path: str) -> dict:
        resp = self._request('GET', path)
        _raise_for_status(resp)
        try:
            data = resp.json()
        except ValueError:
            raise GiteaInvalidResponse from None
        if not isinstance(data, dict):
            raise GiteaInvalidResponse
        return data

    def _branch_head(self, repo: str, branch: str, *, missing_ok: bool) -> str | None:
        quoted_repo = quote(repo, safe='/')
        resp = self._request('GET', f'/api/v1/repos/{quoted_repo}/branches/{quote(branch, safe="")}')
        if resp.status_code == 404:
            # missing_ok：目标分支不存在是正常业务路径（新建分支）；
            # 默认分支不存在则说明仓库处于异常/空状态
            if missing_ok:
                return None
            raise GiteaDefaultBranchUnavailable
        _raise_for_status(resp)
        try:
            head = resp.json()['commit']['id']
        except (KeyError, TypeError, ValueError):
            raise GiteaInvalidResponse from None
        if not valid_commit(head):
            raise GiteaInvalidResponse
        return head


class DulwichCommitter:
    """基于 dulwich 的无 git 二进制提交器（同步）。

    api 与 transport_factory 都是可注入的测试缝：

    - ``api``               RepoApi，默认 ``_RestRepoApi``（Gitea REST）；
    - ``transport_factory`` ``(repo) -> (client, path)``，默认用
      ``get_transport_and_path`` 构造 dulwich 智能 HTTP 客户端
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
        self._api = api if api is not None else _RestRepoApi(config)
        self._transport_factory = transport_factory if transport_factory is not None else self._default_transport

    # ---- 公开入口 ----

    def commit(self, request: CommitRequest) -> CommitOutcome:
        """整体覆盖目标分支：不存在则新建、存在则强制覆盖。

        失败语义（对应错误码体系）：
        - 调用方参数非法           → ValueError（编程错误，应立即修复）；
        - 目标是仓库默认分支       → InmindDefaultBranchOverwriteForbidden；
        - 目标分支推送前被他人改动 → GiteaBaseBranchChanged（retryable，整体重试）；
        - 服务端拒绝（分支保护等） → GiteaPushRejected（固定文案，服务端原文只进 debug 日志）；
        - 网络异常、推送结果未知   → InmindExportResultUnknown(candidate_commit=...)。
        """
        _validate_request(request)
        snapshot = self._api.snapshot(request.repo, request.branch)
        if request.branch == snapshot.default_branch:
            raise InmindDefaultBranchOverwriteForbidden
        files = _merge_gitattributes(request, self._config.effective_lfs_patterns)
        ref = f'refs/heads/{request.branch}'
        commit_id = self._build_and_push(request, snapshot, files, ref)
        return CommitOutcome(
            # dulwich 1.x 的对象 id 是 40 字节 ASCII hex（bytes），decode 为 40 位字符串
            commit_sha=commit_id.decode(),
            base_commit=snapshot.base_commit,
            created=not snapshot.target_exists,
        )

    # ---- 内部步骤：构造与推送 ----

    def _build_and_push(
        self,
        request: CommitRequest,
        snapshot: RepoSnapshot,
        files: tuple[TreeEntry, ...],
        ref: str,
    ) -> bytes:
        """本地临时仓库构造对象树并推送；返回新提交 SHA（bytes）。

        临时仓库用后即弃（push 只发对象，不留下本地克隆），但对象必须
        在推送完成后再关闭句柄 —— pack 生成器要回读磁盘上的对象。
        """
        # dulwich 的 Commit.parents 必须存 40 字节 ASCII hex：其序列化是`parent ` + 原样拼写，
        # 若误传 bytes.fromhex() 的 20 字节原始 SHA，线上 pack 的 parent 行会是二进制乱码，
        # 服务端 receive-pack 的 fsck/connectivity 检查必然拒绝（missing necessary objects）——
        # 抓包对比实验实锤，勿回退（见 C14 排查记录）。
        base_hex = snapshot.base_commit.encode()
        author = f'{request.author_name} <{request.author_email}>'.encode()
        with tempfile.TemporaryDirectory(prefix='inmind-commit-', ignore_cleanup_errors=True) as tmp:
            repo = Repo.init(tmp)
            try:
                tree_id = build_tree(repo.object_store, files)
                commit_id = build_commit(repo.object_store, tree_id, [base_hex], request.message, author)
                objects = collect_local_objects(repo.object_store, commit_id)
                self._push(request.repo, ref, commit_id, objects, repo.object_store, snapshot)
                return commit_id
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
    ) -> None:
        """底层 send_pack 推送（绕过 porcelain.push，spike A2c）。

        CAS 基准：目标分支"快照时头 SHA"必须与服务端通告一致；不一致
        说明推送窗口内分支被其他客户端改动，抛 GiteaBaseBranchChanged
        让调用方取新快照整体重试，避免静默覆盖他人提交。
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
                raise GiteaBaseBranchChanged(retryable=True)
            return {ref_b: commit_id}

        def generate_pack_data(have: object, want: object, ofs_delta: bool = True,
                               progress: Callable[..., None] | None = None):
            # 显式忽略 have/want：清单已确定（新提交+树+blob，缺父截断），
            # 不下钻父链；清单外对象（缺失父链）由服务端持有/去重。
            unpacked = generate_unpacked_objects(
                store, [(ObjectID(oid), None) for oid in objects],
                ofs_delta=ofs_delta, progress=progress,
            )
            return len(objects), iter(unpacked)

        try:
            result = client.send_pack(path.encode(), update_refs, generate_pack_data)
        except GiteaBaseBranchChanged:
            raise
        except HTTPUnauthorized:
            raise GiteaAuthenticationError from None
        except (TimeoutError, urllib3.exceptions.TimeoutError):
            # 超时与结果未知同属一类语义，但错误码沿用品义区分（S5）
            raise InmindExportTimeout from None
        except Exception:
            # 连接中断类异常：push 可能已被服务端接收但应答丢失，
            # 结果未知，调用方凭 candidate_commit 核对（错误码契约），
            # 绝不允许在这一层盲目重试。
            raise InmindExportResultUnknown(candidate_commit=commit_id.decode()) from None
        _raise_if_ref_rejected(result, ref_b)

    # ---- 默认传输工厂 ----

    def _default_transport(self, repo: str) -> tuple[Any, str]:
        """dulwich 智能 HTTP 传输：``base_url/owner/repo`` + Basic(username, token)。

        username 用任意非空字符串即可（Gitea 只校验 token，spike A5）；
        HTTPS Basic 由 dulwich 全程内存内处理，凭证不落盘。
        """
        url = f'{self._config.base_url}/{repo}'
        return get_transport_and_path(url, username='inmind-hub', password=self._config.token or '')
