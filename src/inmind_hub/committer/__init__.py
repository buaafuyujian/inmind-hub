"""提交器子包：无 git 二进制的纯 Python 提交（dulwich，docs/08 方案 A）。

对应上传链路的最后一步：LFS 实体由 ``uploader`` 包就绪后，pointer 文本、
普通小文件与根 .gitattributes 由本包写成新提交并完整替换目标分支文件树。
已存在分支保留目标父提交，新分支创建无父根提交。宿主不需要安装 git。

模块划分（与 downloader/uploader 子包同风格）：

- ``base``        —— 契约：CommitRequest / CommitOutcome / RepoSnapshot /
  GitattributesPolicy 三策略 / RepoApi、CommitProbe 与 Committer 协议；
- ``dulwich_git`` —— 实现：树/提交构造、显式对象清单收集、底层 send_pack
  推送（绕过 porcelain.push 的缺父下钻，C13 spike A2c 路线）。
"""

from .base import (
    CommitOutcome,
    CommitProbe,
    CommitRequest,
    Committer,
    GitattributesPolicy,
    RepoApi,
    RepoSnapshot,
    TreeFile,
)
from .dulwich_git import DulwichCommitter

__all__ = [
    'CommitOutcome',
    'CommitProbe',
    'CommitRequest',
    'Committer',
    'DulwichCommitter',
    'GitattributesPolicy',
    'RepoApi',
    'RepoSnapshot',
    'TreeFile',
]
