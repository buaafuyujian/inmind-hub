"""Gitea 宿主适配子包：元数据、提交核对与后端组合。"""

from .backend import GiteaBackend
from .commit import GiteaCommitBackend
from .provider import GiteaProvider

__all__ = ['GiteaBackend', 'GiteaCommitBackend', 'GiteaProvider']
