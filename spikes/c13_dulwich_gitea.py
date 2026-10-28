"""C13 spike：dulwich 对 Gitea 的无 git 二进制提交验证。

验证 docs/08-gitless-upload.md 方案 A（dulwich 纯 Python git push）的五个关键假设，
全部针对真实 Gitea（默认 172.19.69.113:3001 的 fyj-test 系列测试仓库）：

A1  浅 fetch（depth=1）即可拿到分支头提交 SHA（不克隆全量历史）；
A2  本地构造 parent 指向远端 SHA、但本地缺失该父对象的提交，可直接 push
    （git 协议允许：服务端持有父对象即可；dulwich 是否会容忍本地缺父要实测）；
A3  force 覆盖已存在的分支（"不存在则创建、存在则强制覆盖"语义）；
A4  分支保护拒绝的报错形态 —— dulwich 抛什么异常、消息里有没有可供错误
    映射的保护信息（需先在 Gitea UI 保护 spike/protected 分支，见下方步骤）；
A5  HTTPS + token 凭证回调（所有传输都走它，A2/A3 成功即通过）。

用法（token 用环境变量注入，不写入仓库历史）::

    $env:INMIND_HUB_TOKEN = '<token>'
    .venv\\Scripts\\python.exe spikes/c13_dulwich_gitea.py setup               # A1/A2/A3/A5
    .venv\\Scripts\\python.exe spikes/c13_dulwich_gitea.py prepare-protected   # 建 spike/protected
    # —— 去 Gitea UI：仓库 Settings → Branches → Add Protected Branch，
    #    pattern 填 spike/protected，不勾 Enable push / Enable force push ——
    .venv\\Scripts\\python.exe spikes/c13_dulwich_gitea.py probe-protected     # A4
    .venv\\Scripts\\python.exe spikes/c13_dulwich_gitea.py cleanup             # 清理临时分支

结论（A 可行 / 回退 B）追加在 docs/08-gitless-upload.md 附录，并同步 README D2。
"""

from __future__ import annotations

import argparse
import io
import os
import sys
import tempfile
import time
import traceback

import httpx
from dulwich import porcelain
from dulwich.client import SendPackResult, get_transport_and_path
from dulwich.object_store import generate_unpacked_objects
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import Repo

# ---------------------------------------------------------------------------
# 配置：全部来自环境变量，token 绝不硬编码
# ---------------------------------------------------------------------------
BASE_URL = os.environ.get('INMIND_HUB_BASE_URL', 'http://172.19.69.113:3001').rstrip('/')
TOKEN = os.environ.get('INMIND_HUB_TOKEN', '')
REPO = os.environ.get('INMIND_HUB_REPO', 'fyjuser/fyj-test')
VERIFY_BRANCH = 'spike/verify'
PROTECTED_BRANCH = 'spike/protected'


def _require_token() -> None:
    if not TOKEN:
        sys.exit('缺少 INMIND_HUB_TOKEN 环境变量')


def _remote_git_url() -> str:
    """dulwich 的智能 HTTP 端点：base_url + /<owner>/<repo>。"""
    return f'{BASE_URL}/{REPO}'


# ---------------------------------------------------------------------------
# Gitea REST API 辅助（独立 httpx 同步客户端，只用于验证与清理）
# ---------------------------------------------------------------------------
def _api(method: str, path: str, **kwargs) -> httpx.Response:
    headers = {'Authorization': f'token {TOKEN}'}
    with httpx.Client(base_url=BASE_URL, timeout=30) as client:
        resp = client.request(method, path, headers=headers, **kwargs)
    return resp


def _default_branch() -> str:
    resp = _api('GET', f'/api/v1/repos/{REPO}')
    resp.raise_for_status()
    return resp.json()['default_branch']


def _branch_head(branch: str) -> str | None:
    resp = _api('GET', f'/api/v1/repos/{REPO}/branches/{branch}')
    return resp.json()['commit']['id'] if resp.status_code == 200 else None


def _raw_file(path: str, ref: str) -> bytes | None:
    resp = _api('GET', f'/api/v1/repos/{REPO}/raw/{path}', params={'ref': ref})
    return resp.content if resp.status_code == 200 else None


def _delete_branch(branch: str) -> None:
    resp = _api('DELETE', f'/api/v1/repos/{REPO}/branches/{branch}')
    print(f'  删除分支 {branch}: HTTP {resp.status_code}')


# ---------------------------------------------------------------------------
# git 对象构造（纯 dulwich，无 git 二进制）
# ---------------------------------------------------------------------------
def _write_tree(object_store, files: dict[str, tuple[bytes, int]]) -> bytes:
    """把 {相对路径: (内容, mode)} 递归写成一棵 git tree，返回 tree id。

    Tree.add 后 iteritems 会按 git 规则自动排序（blob 与 subtree 的
    字典序混排），序列化顺序天然合法，无需手工排序。
    """
    tree = Tree()
    subdirs: dict[str, dict[str, tuple[bytes, int]]] = {}
    for relpath, (content, mode) in files.items():
        head, _, rest = relpath.partition('/')
        if rest:
            subdirs.setdefault(head, {})[rest] = (content, mode)
            continue
        blob = Blob.from_string(content)
        object_store.add_object(blob)
        tree.add(head.encode(), mode, blob.id)
    for name in sorted(subdirs):
        sub_id = _write_tree(object_store, subdirs[name])
        tree.add(name.encode(), 0o040000, sub_id)
    object_store.add_object(tree)
    return tree.id


def _make_commit(object_store, tree_id: bytes, parents: list[bytes], message: str) -> bytes:
    """构造提交对象；parents 指向的对象可以不在本地 object_store（A2 核心场景）。"""
    now = int(time.time())
    commit = Commit()
    commit.tree = tree_id
    commit.parents = parents
    commit.author = commit.committer = b'inmind-hub spike <spike@inmind.local>'
    commit.author_time = commit.commit_time = now
    # dulwich 1.x 要求 int（秒级 UTC 偏移）；网上旧教程的 b'+0000' 会在
    # format_timezone 里以 TypeError 收场
    commit.author_timezone = commit.commit_timezone = 0
    commit.encoding = b'UTF-8'
    commit.message = message.encode()
    object_store.add_object(commit)
    return commit.id


def _push(repo: Repo, ref: str, force: bool) -> SendPackResult:
    """推送单个分支引用；凭证经 username/token 走 HTTPS Basic（A5）。

    返回 SendPackResult。重要：dulwich 对"服务端拒绝单个 ref"不抛异常，
    拒绝原因在 result.ref_status[ref]（None=更新成功，str=服务端拒绝消息），
    同时服务端消息也会写入 errstream —— 调用方必须检查 ref_status，
    否则拒绝会被静默吞掉、误判为"推送成功"。
    """
    err_buf = io.BytesIO()
    with open(os.devnull, 'wb') as devnull:
        result = porcelain.push(
            repo,
            _remote_git_url(),
            refspecs=ref.encode(),
            force=force,
            username='inmind-hub',
            password=TOKEN,
            outstream=devnull,
            errstream=err_buf,
        )
    errors = err_buf.getvalue().decode('utf-8', 'replace').strip()
    if errors:
        print(f'  push errstream: {errors}')
    return result


def _ref_rejected(result: SendPackResult, ref: str) -> str | None:
    """取某个 ref 的服务端拒绝原因；None 表示该 ref 更新成功。

    ref_status 仅在服务端逐 ref 汇报状态（协议 v0 的 report-status）时
    非 None；防御性地按 None 处理为"无拒绝信息"。
    """
    return (result.ref_status or {}).get(ref.encode())


def _collect_local_objects(store, head: bytes) -> list[bytes]:
    """从 head 起收集"本地 store 实际持有"的全部对象（commit→tree→blob）。

    父提交仅在本地存在时才递归下钻 —— 仅服务端持有的缺失父对象自然截断，
    不会被列入清单。返回的清单即"缺父 push"要显式发送的对象集合。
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


def _a2c_explicit_push(
    repo2: Repo, ref: bytes, remote_head: bytes, commit_id: bytes, files_v3: dict[str, tuple[bytes, int]]
) -> None:
    """A2c：显式对象清单 push —— 验证缺父提交可经底层 send_pack 送达服务端。

    porcelain.push 在缺父场景必然失败（A2b），因此绕过它，直接调用
    client.send_pack 并自带 generate_pack_data：只打包显式清单内的对象
    （新提交 + 树 + blob），不下钻父链；父对象不在清单中（服务端已持有）。
    """
    print('\n-- A2c 显式对象清单 push（绕过缺父下钻）--')
    objects = _collect_local_objects(repo2.object_store, commit_id)
    print(f'  显式清单 {len(objects)} 个对象（commit/tree/blob），不含缺失父提交')
    client, path = get_transport_and_path(
        _remote_git_url(),
        username='inmind-hub',
        password=TOKEN,
    )

    def update_refs(refs: dict[bytes, bytes]) -> dict[bytes, bytes]:
        # dulwich 约定：返回值只给"新 SHA"（删除时给 ZERO_SHA），
        # old 由客户端从服务端通告的 refs 快照自动填入（协议 v0 的 CAS 语义），
        # 因此非快进覆盖天然成立 —— 这正是 force push 的协议层表达。
        assert remote_head == refs.get(ref), 'fetch 后分支头发生了变化，需重试'
        return {ref: commit_id}

    def generate_pack_data(have, want, ofs_delta=True, progress=None):
        # 显式忽略 have/want：清单已确定，重复对象由服务端去重
        unpacked = generate_unpacked_objects(
            repo2.object_store,
            [(oid, None) for oid in objects],
            ofs_delta=ofs_delta,
            progress=progress,
        )
        return len(objects), iter(unpacked)

    result = client.send_pack(path.encode(), update_refs, generate_pack_data)
    refuse = _ref_rejected(result, ref.decode())
    got = _raw_file('spike.txt', VERIFY_BRANCH)
    _check(
        'A2c 缺父提交 push 成功且内容正确',
        refuse is None and got == files_v3['spike.txt'][0],
        f'refuse={refuse!r}, got={got!r}',
    )


def _pointer_file(oid: str, size: int) -> bytes:
    """标准 LFS pointer 文本（提交器构造树时的实体占位形态）。"""
    return (f'version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {size}\n').encode()


# ---------------------------------------------------------------------------
# 检查结果记录
# ---------------------------------------------------------------------------
_RESULTS: list[tuple[str, bool, str]] = []


def _check(name: str, ok: bool, detail: str = '') -> None:
    _RESULTS.append((name, ok, detail))
    print(f'  [{"PASS" if ok else "FAIL"}] {name}' + (f' — {detail}' if detail else ''))


def _summary() -> int:
    print('\n==== 汇总 ====')
    for name, ok, _detail in _RESULTS:
        print(f'  [{"PASS" if ok else "FAIL"}] {name}')
    failed = [n for n, ok, _ in _RESULTS if not ok]
    print(f'\n{len(_RESULTS) - len(failed)}/{len(_RESULTS)} 通过')
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# 子命令：setup —— A1 浅 fetch + A2 缺父提交 push + A3 force 覆盖
# ---------------------------------------------------------------------------
def cmd_setup(_args) -> int:
    _require_token()
    default = _default_branch()
    print(f'目标仓库 {REPO}，默认分支 {default}')
    # 幂等：清掉上次运行残留的 verify 分支（A2 需要推"新分支"才能非快进；
    # 不清理也能跑，但 A2 会撞 DivergedBranches，掩盖真实结论）
    if _branch_head(VERIFY_BRANCH) is not None:
        print(f'  清理残留分支 {VERIFY_BRANCH}')
        _delete_branch(VERIFY_BRANCH)

    with tempfile.TemporaryDirectory(prefix='inmind-spike-', ignore_cleanup_errors=True) as tmp:
        repo = Repo.init(tmp)

        # --- A1：浅 fetch 拿头提交 SHA ---
        print('\n-- A1 浅 fetch（depth=1）--')
        try:
            with open(os.devnull, 'wb') as devnull:
                result = porcelain.fetch(
                    repo,
                    _remote_git_url(),
                    depth=1,
                    username='inmind-hub',
                    password=TOKEN,
                    outstream=devnull,
                    errstream=devnull,
                )
            ref_name = f'refs/heads/{default}'.encode()
            fetched_head = result.refs.get(ref_name)
            api_head = _branch_head(default)
            _check(
                'A1 浅 fetch 成功且 SHA 与 REST API 一致',
                fetched_head is not None and fetched_head.decode() == api_head,
                f'fetch={fetched_head and fetched_head.decode()[:12]}, api={api_head[:12]}',
            )
        except Exception as exc:  # noqa: BLE001 —— spike 要记录一切失败形态
            _check('A1 浅 fetch', False, f'{type(exc).__name__}: {exc}')
            fetched_head = None

        if fetched_head is None:
            print('A1 失败，跳过后续依赖项')
            return _summary()

        # --- A2：构造"父对象本地缺失"的提交并 push ---
        print('\n-- A2 缺父提交 push（LFS pointer + .gitattributes + 子目录）--')
        head = fetched_head
        # depth=1 保证：头提交本身在本地（浅 clone 语义），但它的父对象缺失。
        # 新提交的 parent 指向 head 的父提交（服务端持有、本地没有）——
        # 这才是"本地缺父"的真实场景；默认分支只有单个提交（无父）时
        # 退化为 parent=head（对象在本地，push 不会触发缺父路径）。
        head_commit = repo.object_store[head]
        missing_parent = head_commit.parents[0] if head_commit.parents else head
        parent_missing = missing_parent not in repo.object_store
        print(f'  采用父提交 {missing_parent.decode()[:12]}，本地缺失: {parent_missing}（A2 前提）')
        files = {
            'spike.txt': (b'inmind-hub dulwich spike A2\n', 0o100644),
            '.gitattributes': (b'*.bin filter=lfs diff=lfs merge=lfs -text\n', 0o100644),
            'data/big.bin': (_pointer_file('ab' * 32, 4096), 0o100644),
            'data/note.txt': (b'nested dir file\n', 0o100644),
        }
        try:
            tree_id = _write_tree(repo.object_store, files)
            commit_id = _make_commit(
                repo.object_store,
                tree_id,
                [missing_parent],
                'spike: commit without local parent (A2)',
            )
            repo.refs[f'refs/heads/{VERIFY_BRANCH}'.encode()] = commit_id
            result = _push(repo, f'refs/heads/{VERIFY_BRANCH}', force=False)
            reject = _ref_rejected(result, f'refs/heads/{VERIFY_BRANCH}')
            _check('A2 缺父提交 push 成功', reject is None, reject or commit_id.decode()[:12])
        except Exception as exc:  # noqa: BLE001
            print(traceback.format_exc())
            _check('A2 缺父提交 push', False, f'{type(exc).__name__}: {exc}')
            return _summary()

        # 用 REST API 交叉验证服务端落库内容
        got = _raw_file('spike.txt', VERIFY_BRANCH)
        _check('A2 服务端 spike.txt 内容正确', got == files['spike.txt'][0], repr(got))
        got = _raw_file('.gitattributes', VERIFY_BRANCH)
        _check('A2 服务端 .gitattributes 内容正确', got == files['.gitattributes'][0], repr(got))
        got = _raw_file('data/big.bin', VERIFY_BRANCH)
        _check('A2 服务端 data/big.bin 是 LFS pointer 文本', got == files['data/big.bin'][0], repr(got))
        got = _raw_file('data/note.txt', VERIFY_BRANCH)
        _check('A2 服务端 data/note.txt 内容正确', got == files['data/note.txt'][0], repr(got))
        resp = _api('GET', f'/api/v1/repos/{REPO}/commits', params={'sha': VERIFY_BRANCH, 'limit': 1})
        parents = resp.json()[0].get('parents') or []
        _check(
            'A2 服务端提交的父提交 = 所选本地缺失的父提交',
            any(p['sha'] == missing_parent.decode() for p in parents),
            f'parents={[p["sha"][:12] for p in parents]}',
        )

        # --- A3：force 覆盖同一分支 ---
        print('\n-- A3 force 覆盖已存在分支 --')
        files_v2 = dict(files)
        files_v2['spike.txt'] = (b'inmind-hub dulwich spike A3 (force overwrite)\n', 0o100644)
        tree_v2 = _write_tree(repo.object_store, files_v2)
        commit_v2 = _make_commit(repo.object_store, tree_v2, [commit_id], 'spike: force overwrite (A3)')
        repo.refs[f'refs/heads/{VERIFY_BRANCH}'.encode()] = commit_v2
        try:
            result = _push(repo, f'refs/heads/{VERIFY_BRANCH}', force=True)
            reject = _ref_rejected(result, f'refs/heads/{VERIFY_BRANCH}')
            if reject is not None:
                _check('A3 force push 被服务端接受', False, reject)
            got = _raw_file('spike.txt', VERIFY_BRANCH)
            _check('A3 force push 后内容已替换', got == files_v2['spike.txt'][0], repr(got))
        except Exception as exc:  # noqa: BLE001
            print(traceback.format_exc())
            _check('A3 force push', False, f'{type(exc).__name__}: {exc}')

        # --- A2b：真·缺父场景（fyj-test 的 main 是根提交时 A2 会退化为
        # 本地有父，这里用全新仓库 + depth=1 fetch 强制构造"父对象本地缺失"）---
        print('\n-- A2b 真·缺父 push（父对象仅服务端持有）--')
        repo.close()
        tmp2 = tempfile.mkdtemp(prefix='inmind-spike-a2b-')
        repo2 = None
        try:
            repo2 = Repo.init(tmp2)
            with open(os.devnull, 'wb') as devnull:
                result2 = porcelain.fetch(
                    repo2,
                    _remote_git_url(),
                    depth=1,
                    username='inmind-hub',
                    password=TOKEN,
                    outstream=devnull,
                    errstream=devnull,
                )
            ref = f'refs/heads/{VERIFY_BRANCH}'.encode()
            # porcelain.fetch 不写入本地 refs，远端分支映射只在 result.refs 里
            fetched = result2.refs[ref]
            # depth=1：verify 头提交（A3 的 force 版）在本地，它的父（A2 提交）缺失
            true_parent = repo2.object_store[fetched].parents[0]
            truly_missing = true_parent not in repo2.object_store
            print(f'  父提交 {true_parent.decode()[:12]} 本地缺失: {truly_missing}')
            files_v3 = dict(files)
            files_v3['spike.txt'] = (b'inmind-hub dulwich spike A2b (missing parent)\n', 0o100644)
            tree_v3 = _write_tree(repo2.object_store, files_v3)
            commit_v3 = _make_commit(
                repo2.object_store,
                tree_v3,
                [true_parent],
                'spike: missing-parent commit (A2b)',
            )
            repo2.refs[ref] = commit_v3
        except Exception as exc:  # noqa: BLE001
            print(traceback.format_exc())
            _check('A2b 前置准备（fetch/构造提交）', False, f'{type(exc).__name__}: {exc}')
        else:
            # A2b：porcelain.push —— 预期失败。其打包器 MissingObjectFinder 会从
            # want 沿父链下钻到 have，途中 store[e] 读取本地缺失的父对象即 KeyError，
            # 请求到不了服务端。这个失败本身就是结论：porcelain.push 推不了缺父提交。
            # C3 的父是 C1 而非服务端头 C2，非快进，必须 force（与缺父验证正交）
            print('  A2b: porcelain.push（预期打包阶段 KeyError）')
            try:
                _push(repo2, f'refs/heads/{VERIFY_BRANCH}', force=True)
            except Exception as exc:  # noqa: BLE001
                _check('A2b porcelain.push 缺父失败（预期）', False, f'{type(exc).__name__}: {exc}')
            else:
                got = _raw_file('spike.txt', VERIFY_BRANCH)
                _check('A2b 缺父提交 porcelain.push 成功（出乎意料）', got == files_v3['spike.txt'][0], repr(got))
            # A2c：显式对象清单 push —— 绕过 MissingObjectFinder 的缺父下钻
            _a2c_explicit_push(repo2, ref, fetched, commit_v3, files_v3)
        finally:
            if repo2 is not None:
                repo2.close()
            import shutil

            shutil.rmtree(tmp2, ignore_errors=True)

        # --- A5：凭证回调（全程 HTTPS + token，成功即通过）---
        print('\n-- A5 HTTPS + token 凭证 --')
        a2_a3_ok = all(ok for name, ok, _ in _RESULTS if name.startswith(('A2 缺父', 'A3 force')))
        _check('A5 token 凭证完成全部 git 传输', a2_a3_ok)

        # Windows 上 dulwich 的 pack 文件句柄不释放会拦临时目录清理，先显式关闭
        repo.close()

    return _summary()


# ---------------------------------------------------------------------------
# 子命令：prepare-protected —— 建好分支等用户去 UI 开启保护
# ---------------------------------------------------------------------------
def cmd_prepare_protected(_args) -> int:
    _require_token()
    with tempfile.TemporaryDirectory(prefix='inmind-spike-', ignore_cleanup_errors=True) as tmp:
        repo = Repo.init(tmp)
        files = {'protected.txt': (b'branch to be protected by UI\n', 0o100644)}
        tree_id = _write_tree(repo.object_store, files)
        commit_id = _make_commit(repo.object_store, tree_id, [], 'spike: branch for protection test')
        repo.refs[f'refs/heads/{PROTECTED_BRANCH}'.encode()] = commit_id
        _push(repo, f'refs/heads/{PROTECTED_BRANCH}', force=True)
        head = _branch_head(PROTECTED_BRANCH)
        print(f'已推送 {PROTECTED_BRANCH}（head={head[:12]}）')
        print('请去 Gitea UI 保护该分支：Settings → Branches → Add Protected Branch，')
        print(f'pattern 填 {PROTECTED_BRANCH}，不勾 Enable push / Enable force push。')
    return 0


# ---------------------------------------------------------------------------
# 子命令：probe-protected —— A4 保护拒绝的报错形态
# ---------------------------------------------------------------------------
def cmd_probe_protected(_args) -> int:
    _require_token()
    if _branch_head(PROTECTED_BRANCH) is None:
        sys.exit(f'分支 {PROTECTED_BRANCH} 不存在，请先运行 prepare-protected')
    with tempfile.TemporaryDirectory(prefix='inmind-spike-', ignore_cleanup_errors=True) as tmp:
        repo = Repo.init(tmp)
        _branch_head(PROTECTED_BRANCH)  # 仅确认分支存在，避免保护未配置时误测
        files = {'protected.txt': (b'push onto protected branch (must be rejected)\n', 0o100644)}
        tree_id = _write_tree(repo.object_store, files)
        # 关键：探测提交必须是无父提交的根提交，对象全部在本地 store 齐备。
        # 若沿用远端 head 作父提交，本地缺少该父对象，打包阶段即 KeyError
        # （同 A2b 缺父问题），请求根本到不了服务端，测不到服务端拒绝的报错。
        commit_id = _make_commit(repo.object_store, tree_id, [], 'spike: attempt push on protected branch')
        repo.refs[f'refs/heads/{PROTECTED_BRANCH}'.encode()] = commit_id
        print('-- A4 向受保护分支 push（期望被服务端拒绝）--')
        # dulwich 对"服务端拒绝单个 ref"不抛异常，必须检查 ref_status：
        # 值为服务端拒绝消息字符串即拒绝；None 才是真的更新成功。
        result = _push(repo, f'refs/heads/{PROTECTED_BRANCH}', force=True)
        refuse_reason = _ref_rejected(result, f'refs/heads/{PROTECTED_BRANCH}')
        if refuse_reason is not None:
            _check('A4 保护分支拒绝 push（拒绝即预期）', True, f'ref_status: {refuse_reason}')
        else:
            _check('A4 保护分支拒绝 push', False, 'push 被服务端接受 —— 分支保护未生效？')
    return _summary()


# ---------------------------------------------------------------------------
# 子命令：cleanup —— 删除 spike/* 临时分支
# ---------------------------------------------------------------------------
def cmd_cleanup(_args) -> int:
    _require_token()
    resp = _api('GET', f'/api/v1/repos/{REPO}/branches', params={'limit': 50})
    resp.raise_for_status()
    for item in resp.json():
        name = item['name']
        if name.startswith('spike/'):
            _delete_branch(name)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('setup', help='A1/A2/A3/A5 主验证')
    sub.add_parser('prepare-protected', help='推送待保护分支（用户随后去 UI 设置）')
    sub.add_parser('probe-protected', help='A4 保护分支拒绝报错形态')
    sub.add_parser('cleanup', help='删除 spike/* 临时分支')
    args = parser.parse_args()
    handlers = {
        'setup': cmd_setup,
        'prepare-protected': cmd_prepare_protected,
        'probe-protected': cmd_probe_protected,
        'cleanup': cmd_cleanup,
    }
    return handlers[args.cmd](args)


if __name__ == '__main__':
    sys.exit(main())
