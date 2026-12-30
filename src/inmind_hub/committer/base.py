"""提交器契约：请求/结果/仓库快照/协议定义（C14）。

提交器负责 git 层的最后一步：把调用方准备好的小文件（普通文本、LFS
pointer、.gitattributes）写成一棵新提交树；commit 发布完整新树，overlay 保留未冲突旧条目，
orphan 把完整新树发布为无父新根并丢弃旧历史。
commit、overlay 在已存在分支上以目标 HEAD 为父提交并延续历史；
新分支以及任意分支上的 orphan 从无父根提交开始。

设计决策（对应 docs/08 与 C13 spike 结论）：

- **无 git 二进制**：实现走 dulwich 纯 Python git 协议（方案 A），pack
  发送用底层 ``client.send_pack`` + 显式对象清单（spike A2c 路线），
  绕过 ``porcelain.push`` —— 后者在"本地缺失父对象"场景必然 KeyError；
- **父提交 = 已存在目标分支头 SHA**：新分支使用无父根提交；只经 REST 读 SHA，不 fetch 任何 git 对象；
  新提交在本地临时仓库构造后即推，缺失的父对象由服务端持有；
- **candidate_commit 契约**：网络异常导致推送结果未知时抛
  ``PublishResultUnknown(candidate_commit=<新提交 SHA>)``，
  调用方凭该 SHA 向服务端核对提交是否实际落地；
- **.gitattributes 三策略**（调用方按参数显式选择）：
  ``AUTO``   提交器按 config 的内置 LFS pattern 模板生成根文件，并在构树前按本次
             实际 pointer/普通存储形态校正已有根/目录属性（不创建目录级文件）；
  ``CUSTOM`` 使用调用方给定的内容（``gitattributes_content``）；
  ``NONE``   不注入，调用方 files 里自带则原样保留；
  AUTO / CUSTOM 模式下提交器生成的 .gitattributes 覆盖 files 中的同名条目
  （根 .gitattributes 是 SDK 托管的 LFS 声明，不允许被调用方内容悄悄替换）；
- 提交器是**同步实现**（dulwich 传输同步阻塞）；异步编排由调用方
  （C16 门面）以 ``asyncio.to_thread`` 包装，这里不内置异步变体。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal, Protocol, cast

CommitMode = Literal['commit', 'overlay', 'orphan']


class GitattributesPolicy(Enum):
    """根 .gitattributes 的生成策略（调用方显式选择，无隐式魔法）。"""

    AUTO = 'auto'  # 按 HubConfig 的内置 LFS pattern 模板生成
    CUSTOM = 'custom'  # 使用 CommitRequest.gitattributes_content
    NONE = 'none'  # 不注入；files 自带 .gitattributes 则原样保留


@dataclass(frozen=True)
class TreeFile:
    """待写入提交树的一个文件。

    path 为仓库相对路径；content 为 bytes 时表示完整文件内容，为 Path 时
    由 DulwichCommitter 在写对应 blob 前按需读取（LFS 实体对应的 pointer
    文本由调用方用 ``lfs.build_pointer`` 生成）；mode 只允许常规文件
    0o100644 与可执行文件 0o100755（git 树条目的两种 blob 模式位）。
    """

    path: str
    content: bytes | Path
    mode: int = 0o100644


@dataclass(frozen=True)
class RemoteTreeEntry:
    """远端已有的叶子对象；合并构树时只引用 SHA，不回读旧 blob。"""

    path: str
    mode: int
    sha: str


@dataclass(frozen=True)
class CommitRequest:
    """一次提交的全部输入。

    repo 为 owner/repo；branch 为目标分支（默认分支也允许写入）；
    mode='commit' 时 files 是整棵树的完整清单；mode='overlay' 时 files 是本次
    新增/覆盖清单，目标分支上未冲突的旧条目由 Committer 按 base tree 保留。
    mode='orphan' 时 files 是完整清单，且新提交始终没有父提交，目标任务分支不再
    保留旧历史。commit、overlay 在已存在分支上以目标 HEAD 为父提交；新分支以及
    任意分支上的 orphan 创建无父根提交；
    message / author_name / author_email 原样写入提交对象。

    extra_lfs_patterns 是阈值兜底的产物：编排层把"大小达到 lfs_threshold
    但未命中任何内置/自定义 pattern"的文件转成根锚定字面模式（
    ``config.literal_lfs_pattern``）放在这里；AUTO 策略渲染 .gitattributes
    时追加在内置模板之后，提交器再按最终生效属性校正已有根/目录规则，保证
    "判定为 LFS"与"声明为 LFS"一致——否则 pointer 进了树而 .gitattributes
    没有声明，git clone 会拉到 pointer 文本本身。CUSTOM / NONE 策略下声明
    完全由调用方负责，该字段被忽略。
    """

    repo: str
    branch: str
    files: tuple[TreeFile, ...]
    message: str
    author_name: str
    author_email: str
    policy: GitattributesPolicy = GitattributesPolicy.AUTO
    gitattributes_content: bytes | None = None  # 仅 policy=CUSTOM 时读取
    extra_lfs_patterns: tuple[str, ...] = ()  # 仅 policy=AUTO 时追加渲染
    mode: CommitMode = 'commit'  # commit=完整新树；overlay=保留未冲突旧树条目；orphan=完整新树且无父


@dataclass(frozen=True)
class CommitOutcome:
    """commit() 成功后的汇总。

    commit_sha 是新提交 SHA，也是 candidate_commit 契约的同值；
    base_commit 是父提交（推送前一刻的默认分支头）；
    created 为 True 表示目标分支原本不存在、本次新建；
    开启 reuse_identical_commit 且树相同时 commit_sha == base_commit == 已有 HEAD，
    created=False，不创建提交也不推送。
    """

    commit_sha: str
    base_commit: str | None
    created: bool
    # 构树时冻结的 (路径, blob SHA)；仅用于可选远端核验，不影响现有调用方。
    expected_blobs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class RepoSnapshot:
    """推送前从服务端读取的仓库状态快照（推送 CAS 校验的基准）。"""

    default_branch: str  # 仓库默认分支名
    base_commit: str | None  # 默认分支头 SHA；空仓库为 None
    target_exists: bool  # 目标分支是否已存在
    target_head: str | None  # 已存在目标分支头 SHA，同时是新提交的父提交


class RepoApi(Protocol):
    """读取 RepoSnapshot 的最小接口（默认实现走 Gitea REST）。

    抽象成 Protocol 是为了可测试：单测注入 FakeApi 即可完全离线验证
    提交器的全部决策路径，不经任何网络。
    """

    def snapshot(self, repo: str, branch: str) -> RepoSnapshot:
        """读取仓库快照；仓库为空（无有效提交）时抛 DefaultBranchUnavailable。"""
        ...


class RemoteTreeRepoApi(RepoApi, Protocol):
    """可选远端核验所需的完整只读树能力。"""

    def remote_tree(self, repo: str, commit: str) -> tuple[RemoteTreeEntry, ...]:
        """返回固定提交的完整叶子清单；截断或非法响应必须显式失败。"""
        ...


class MergeRepoApi(RemoteTreeRepoApi, Protocol):
    """overlay 专用只读能力；commit、orphan 不要求自定义后端实现 remote_file。"""

    def remote_file(self, repo: str, commit: str, path: str) -> bytes | None:
        """读取少量需要合并内容的远端文件；不存在时返回 None。"""
        ...


def require_remote_tree_api(api: RepoApi) -> RemoteTreeRepoApi:
    """把远端核验能力检查收口到一处，不引入 overlay 的 remote_file 要求。"""
    if not callable(getattr(api, 'remote_tree', None)):
        raise ValueError('当前后端不支持远端核验所需的 remote_tree')
    return cast(RemoteTreeRepoApi, api)


def require_merge_api(api: RepoApi) -> MergeRepoApi:
    """把 overlay 所需的只读能力检查收口到一处；commit、orphan 不调用本函数。"""
    try:
        require_remote_tree_api(api)
    except ValueError:
        raise ValueError('当前后端不支持 overlay 所需的 remote_tree / remote_file') from None
    has_file = callable(getattr(api, 'remote_file', None))
    if not has_file:
        raise ValueError('当前后端不支持 overlay 所需的 remote_tree / remote_file')
    return cast(MergeRepoApi, api)


class CommitProbe(Protocol):
    """candidate_commit 核对的最小接口；单测注入假实现即可离线验证重试路径。"""

    async def head_equals(self, repo: str, branch: str, sha: str) -> bool | None:
        """True=已落地，False=确定是其他 HEAD，None=无法确认，禁止盲目重试。"""
        ...

    async def commit_parent(self, repo: str, sha: str) -> str | None:
        """读取提交的父提交 SHA；根提交或读取失败返回 None。"""
        ...


class Committer(Protocol):
    """提交器协议：按 CommitMode 替换或合并目标分支，返回新提交。"""

    def commit(self, request: CommitRequest) -> CommitOutcome:
        """执行一次提交；推送结果未知时抛 PublishResultUnknown。"""
        ...
