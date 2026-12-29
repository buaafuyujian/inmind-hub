"""Provider 适配层：后端元数据、Git/LFS 端点及提交核对能力。"""

from .base import (
    BranchInfo,
    CommitGraphProvider,
    CommitLookupProvider,
    DefaultBranchProvider,
    FileEntry,
    GitObjectProvider,
    HubBackend,
    LfsObjectProvider,
    RepoBackend,
    RepoProvider,
    TransportProvider,
)
from .gitea import GiteaBackend, GiteaCommitBackend, GiteaProvider

__all__ = [
    'BranchInfo',
    'CommitGraphProvider',
    'CommitLookupProvider',
    'DefaultBranchProvider',
    'FileEntry',
    'GiteaBackend',
    'GiteaCommitBackend',
    'GiteaProvider',
    'GitObjectProvider',
    'HubBackend',
    'LfsObjectProvider',
    'RepoBackend',
    'RepoProvider',
    'TransportProvider',
]
