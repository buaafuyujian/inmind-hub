"""Provider 适配层：后端元数据、Git/LFS 端点及提交核对能力。"""

from .base import BranchInfo, FileEntry, HubBackend, RepoBackend, RepoProvider, TransportProvider
from .gitea import GiteaBackend, GiteaCommitBackend, GiteaProvider

__all__ = [
    'BranchInfo',
    'FileEntry',
    'GiteaBackend',
    'GiteaCommitBackend',
    'GiteaProvider',
    'HubBackend',
    'RepoBackend',
    'RepoProvider',
    'TransportProvider',
]
