from __future__ import annotations

import pytest

from inmind_hub.errors import BranchChanged, PublishResultUnknown, RemoteVerificationError, RepositoryError
from inmind_hub.uploader.verification.landing import (
    CandidateState,
    LandingResolver,
    content_verification_error,
    require_landed,
)

from .support import ScriptedGraph, ScriptedProbe


@pytest.mark.parametrize(
    ('exact', 'reachable', 'expected'),
    [
        (True, False, CandidateState.LANDED),
        (False, True, CandidateState.LANDED),
        (False, False, CandidateState.NOT_LANDED),
        (False, None, CandidateState.UNKNOWN),
    ],
)
async def test_exact_fast_path_then_real_graph(exact, reachable, expected):
    probe = ScriptedProbe(exact)
    graph = ScriptedGraph(reachable)

    state = await LandingResolver(probe, graph).resolve('o/r', 'main', 'c' * 40)

    assert state is expected
    assert len(probe.calls) == 1
    assert len(graph.calls) == (0 if exact is True else 1)


async def test_exact_false_without_graph_preserves_legacy_custom_probe():
    probe = ScriptedProbe(False)

    assert await LandingResolver(probe).resolve('o/r', 'main', 'c' * 40) is CandidateState.NOT_LANDED


@pytest.mark.parametrize('where', ['probe', 'graph'])
@pytest.mark.parametrize('exact', [None, False])
async def test_read_errors_and_non_definite_graph_are_unknown(where, exact):
    probe = ScriptedProbe(exact, error=RepositoryError('sensitive') if where == 'probe' else None)
    graph = ScriptedGraph(None, error=RepositoryError('sensitive') if where == 'graph' else None)

    state = await LandingResolver(probe, graph).resolve('o/r', 'main', 'c' * 40)

    assert state is CandidateState.UNKNOWN


def test_require_landed_maps_errors_and_preserves_recovery_metadata():
    expected = (('a', 'b'),)
    require_landed(CandidateState.LANDED, 'c' * 40)
    with pytest.raises(BranchChanged):
        require_landed(CandidateState.NOT_LANDED, 'c' * 40)
    with pytest.raises(PublishResultUnknown) as info:
        require_landed(CandidateState.UNKNOWN, 'c' * 40, expected_blobs=expected)
    assert info.value.candidate_commit == 'c' * 40
    assert info.value.expected_blobs == expected


def test_content_error_is_fixed_and_retryable_false():
    error = content_verification_error()
    assert isinstance(error, RemoteVerificationError)
    assert error.retryable is False
    assert str(error) == '远端提交内容核验失败'
