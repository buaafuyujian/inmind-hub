"""提交器子包：无 git 二进制的纯 Python 提交（dulwich，docs/08 方案 A）。

对应上传链路的最后一步：LFS 实体由 ``uploader`` 包就绪后，pointer 文本、
普通小文件与最终 .gitattributes 由本包写成新提交；commit 发布完整新树，overlay
保留未冲突的旧树条目，orphan 发布完整新树并丢弃旧历史。commit、overlay 在已存在
分支保留目标父提交，新分支以及任意分支上的 orphan 创建无父根提交。
宿主不需要安装 git。

模块划分（与 downloader/uploader 子包同风格）：

- ``base``        —— 契约：CommitMode / CommitRequest / CommitOutcome / RepoSnapshot /
  GitattributesPolicy 三策略 / RepoApi、MergeRepoApi、CommitProbe 与 Committer 协议；
- ``dulwich_git`` —— 实现：树/提交构造、显式对象清单收集、底层 send_pack
  推送（绕过 porcelain.push 的缺父下钻，C13 spike A2c 路线）。
- ``gitattributes_overrides`` —— 包内私有 AUTO 属性校正：按实际 pointer/普通
  存储形态，整理已有属性文件并追加精确规则，不创建目录级属性文件。
"""

from .base import (
    CommitMode,
    CommitOutcome,
    CommitProbe,
    CommitRequest,
    Committer,
    GitattributesPolicy,
    MergeRepoApi,
    RemoteTreeEntry,
    RemoteTreeRepoApi,
    RepoApi,
    RepoSnapshot,
    TreeFile,
    require_merge_api,
    require_remote_tree_api,
)
from .dulwich_git import DulwichCommitter

__all__ = [
    'CommitMode',
    'CommitOutcome',
    'CommitProbe',
    'CommitRequest',
    'Committer',
    'DulwichCommitter',
    'GitattributesPolicy',
    'MergeRepoApi',
    'RemoteTreeEntry',
    'RemoteTreeRepoApi',
    'RepoApi',
    'RepoSnapshot',
    'TreeFile',
    'require_merge_api',
    'require_remote_tree_api',
]
