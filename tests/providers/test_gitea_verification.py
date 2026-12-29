"""Gitea 后端可选核验能力：分页祖先证据与异常边界。"""

from __future__ import annotations

import pytest

from inmind_hub.config import HubConfig
from inmind_hub.providers import GiteaCommitBackend

PATH = '/api/v1/repos/fyjuser/fyj-test/commits'
MAIN = 'a' * 40
CANDIDATE = 'b' * 40
OLD = 'c' * 40


def _api(server):
    return GiteaCommitBackend(HubConfig(base_url=f'http://127.0.0.1:{server.port}', token='tk').resolve(env={}))


def _expect(server, page, payload, status=200, **kwargs):
    server.expect_request(PATH, query_string={'sha': 'out', 'limit': '50', 'page': str(page)}).respond_with_json(
        payload, status=status, **kwargs
    )


def test_reachable_candidate_found_on_later_page_short_circuits(threaded_server):
    _expect(threaded_server, 1, [{'sha': MAIN}])
    _expect(threaded_server, 2, [{'sha': CANDIDATE.upper()}, {'sha': OLD}])
    assert _api(threaded_server).commit_is_reachable('fyjuser/fyj-test', 'out', CANDIDATE) is True


def test_complete_graph_without_candidate_is_definite_false(threaded_server):
    _expect(threaded_server, 1, [{'sha': MAIN}])
    _expect(threaded_server, 2, [])
    assert _api(threaded_server).commit_is_reachable('fyjuser/fyj-test', 'out', CANDIDATE) is False


@pytest.mark.parametrize(
    ('page1', 'page2', 'status'),
    [
        ([], [], 500),
        ([{'sha': MAIN}], [{'sha': MAIN}], 200),
        ([{'sha': 'not-a-sha'}], [], 200),
        ({'not': 'list'}, [], 200),
    ],
)
def test_incomplete_or_malformed_history_is_unknown(threaded_server, page1, page2, status):
    _expect(threaded_server, 1, page1, status=status)
    if status == 200:
        _expect(threaded_server, 2, page2)
    assert _api(threaded_server).commit_is_reachable('fyjuser/fyj-test', 'out', CANDIDATE) is None


def test_invalid_json_is_unknown(threaded_server):
    threaded_server.expect_request(PATH, query_string={'sha': 'out', 'limit': '50', 'page': '1'}).respond_with_data(
        'not-json', status=200, content_type='application/json'
    )
    assert _api(threaded_server).commit_is_reachable('fyjuser/fyj-test', 'out', CANDIDATE) is None


def test_invalid_candidate_is_programming_error():
    backend = GiteaCommitBackend(HubConfig(base_url='http://gitea.invalid', token='tk').resolve(env={}))
    with pytest.raises(ValueError, match='candidate'):
        backend.commit_is_reachable('fyjuser/fyj-test', 'out', 'short')
