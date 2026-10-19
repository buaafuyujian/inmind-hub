"""Provider 适配层：唯一随宿主（Gitea/GitLab/...）变化的部分。"""

from .base import BranchInfo, FileEntry, RepoProvider
from .gitea import GiteaProvider

__all__ = ['BranchInfo', 'FileEntry', 'GiteaProvider', 'RepoProvider']
