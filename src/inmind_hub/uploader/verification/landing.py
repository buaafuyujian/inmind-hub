"""候选提交是否已落地的公共判定：恢复与最终核验共用。"""

from __future__ import annotations

from enum import Enum

from ...committer.base import CommitProbe
from ...errors import BranchChanged, InmindHubError, PublishResultUnknown, RemoteVerificationError
from ...providers.base import CommitGraphProvider


class CandidateState(Enum):
    """候选提交相对目标分支当前历史的位置。"""

    LANDED = 'landed'
    NOT_LANDED = 'not_landed'
    UNKNOWN = 'unknown'


class LandingResolver:
    """先用廉价精确 HEAD 探测，只有 HEAD 不同且有能力时再查真实提交图。"""

    def __init__(self, probe: CommitProbe, graph: CommitGraphProvider | None = None):
        self._probe = probe
        self._graph = graph

    async def resolve(self, repo: str, branch: str, candidate: str) -> CandidateState:
        try:
            exact = await self._probe.head_equals(repo, branch, candidate)
        except InmindHubError:
            return CandidateState.UNKNOWN
        if exact is True:
            return CandidateState.LANDED
        if exact is None:
            return CandidateState.UNKNOWN
        if self._graph is None:
            return CandidateState.NOT_LANDED
        try:
            reachable = await self._graph.commit_is_reachable(repo, branch, candidate)
        except InmindHubError:
            return CandidateState.UNKNOWN
        if reachable is True:
            return CandidateState.LANDED
        if reachable is False:
            return CandidateState.NOT_LANDED
        return CandidateState.UNKNOWN


def require_landed(
    state: CandidateState,
    candidate: str,
    *,
    expected_blobs: tuple[tuple[str, str], ...] = (),
) -> None:
    """将最终核验的落地状态映射为既有错误契约。"""
    if state is CandidateState.LANDED:
        return
    if state is CandidateState.NOT_LANDED:
        raise BranchChanged
    raise PublishResultUnknown(candidate_commit=candidate, expected_blobs=expected_blobs)


def content_verification_error() -> RemoteVerificationError:
    """已落地后的内容/读取失败统一固定错误，不携带底层敏感文本。"""
    return RemoteVerificationError()
