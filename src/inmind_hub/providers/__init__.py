"""Provider 适配层：唯一随宿主（Gitea/GitLab/...）变化的部分。"""

from .base import BranchInfo, FileEntry, RepoProvider
from .gitea import GiteaProvider
from .gitea_commit import GiteaCommitBackend

__all__ = ['BranchInfo', 'FileEntry', 'GiteaCommitBackend', 'GiteaProvider', 'RepoProvider']
