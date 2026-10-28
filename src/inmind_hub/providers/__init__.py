"""Provider 适配层：后端元数据、Git/LFS 端点及提交核对能力。"""

from .base import BranchInfo, FileEntry, HubBackend, RepoBackend, RepoProvider, TransportProvider
from .gitea import GiteaProvider
from .gitea_backend import GiteaBackend
from .gitea_commit import GiteaCommitBackend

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
