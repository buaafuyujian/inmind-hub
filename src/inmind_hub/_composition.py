"""私有组合根：集中默认 Backend / Committer / RepoApi 的装配与内置实现判断。

仅供包内调用；不是公开导入路径，不保证跨版本兼容。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from .config import HubConfig, RemoteVerifyLevel
from .providers.base import CommitGraphProvider, GitObjectProvider, LfsObjectProvider
from .providers.gitea import GiteaBackend, GiteaCommitBackend

if TYPE_CHECKING:
    from .committer.base import CommitProbe, Committer, RepoApi
    from .providers.base import HubBackend
    from .uploader.verification.base import RemoteVerifier
    from .uploader.verification.landing import LandingResolver


def create_backend(config: HubConfig) -> GiteaBackend:
    """创建默认完整后端；调用方负责关闭返回的实例。"""
    return GiteaBackend(config)


def create_default_repo_api(config: HubConfig) -> RepoApi:
    """为内置提交器创建默认仓库快照/提交核对 API。"""
    return GiteaCommitBackend(config)


def create_committer(config: HubConfig, *, backend: HubBackend) -> Committer:
    """创建默认内置提交器，并显式注入同一次上传使用的后端。"""
    from .committer.dulwich_git import DulwichCommitter

    return DulwichCommitter(config, api=backend, transport_factory=backend.git_transport)


def is_builtin_committer(committer: Committer) -> bool:
    """是否为内置 DulwichCommitter（保留其对 overlay/orphan/verify/延迟读盘的能力边界）。"""
    from .committer.dulwich_git import DulwichCommitter

    return isinstance(committer, DulwichCommitter)


def create_landing_resolver(*, backend: HubBackend, probe: CommitProbe | None = None) -> LandingResolver:
    """装配公共落地判定：精确探测来自注入 probe，真实提交图来自后端可选能力。"""
    from .uploader.verification.landing import LandingResolver

    # 显式 probe 是可注入测试缝：它同时接管恢复证据，不再额外访问真实后端。
    graph = backend if probe is None and isinstance(backend, CommitGraphProvider) else None
    return LandingResolver(probe if probe is not None else backend, graph)


def create_remote_verifier(
    config: HubConfig,
    *,
    backend: HubBackend,
    probe: CommitProbe | None = None,
) -> RemoteVerifier:
    """按配置等级与后端能力装配核验策略；能力缺失在写入前明确拒绝。"""
    from .uploader.verification.blob_content import BlobContentVerifier
    from .uploader.verification.full import FullVerifier
    from .uploader.verification.metadata import MetadataVerifier
    from .uploader.verification.off import OffVerifier

    level = config.verify_remote
    if not isinstance(level, RemoteVerifyLevel):
        raise ValueError('配置必须先 resolve 为 RemoteVerifyLevel')
    if level is RemoteVerifyLevel.OFF:
        return OffVerifier()
    if not isinstance(backend, CommitGraphProvider):
        raise ValueError(f'{level.value} 核验需要后端实现 CommitGraphProvider')
    landing = create_landing_resolver(backend=backend, probe=probe)
    if level is RemoteVerifyLevel.METADATA:
        from .committer.base import require_remote_tree_api

        return MetadataVerifier(landing, require_remote_tree_api(cast('RepoApi', backend)))
    if not isinstance(backend, GitObjectProvider):
        raise ValueError(f'{level.value} 核验需要后端实现 GitObjectProvider')
    git_content = BlobContentVerifier(landing, backend)
    if level is RemoteVerifyLevel.BLOB_CONTENT:
        return git_content
    if not isinstance(backend, LfsObjectProvider):
        raise ValueError('full 核验需要后端实现 LfsObjectProvider')
    return FullVerifier(git_content, backend)
