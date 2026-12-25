"""GitLab 厂商骨架：仅预留实现位置，所有方法直接拒绝。"""

from .backend import GitLabBackend
from .commit import GitLabCommitBackend
from .provider import GitLabProvider

__all__ = ['GitLabBackend', 'GitLabCommitBackend', 'GitLabProvider']
