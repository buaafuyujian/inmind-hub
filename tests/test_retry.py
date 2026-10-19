"""retry.py 契约：退避序列、可重试分类、Retry-After 优先、耗尽包装。"""

from __future__ import annotations

import pytest

from inmind_hub.errors import (
    DatasetRepositoryNotFound,
    GiteaAuthenticationError,
    GiteaError,
    GiteaPermissionDenied,
    InmindHubError,
    InmindHubRetryExhausted,
)
from inmind_hub.retry import backoff_delay, is_retryable, with_retry


class FakeClock:
    """记录 sleep 调用，不真正等待。"""

    def __init__(self):
        self.delays: list[float] = []

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)


def make_error(status_code: int, *, path: str | None = None, retry_after: float | None = None):
    exc = GiteaError(path=path, status_code=status_code)
    if retry_after is not None:
        exc.retry_after = retry_after  # 传输层内部属性，模拟 429 响应
    return exc


class TestBackoffSequence:
    def test_sequence_zero_jitter(self):
        delays = [backoff_delay(0.5, 8.0, n, random_fn=lambda: 0.0) for n in range(6)]
        assert delays == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]  # 第 5 次起封顶

    def test_cap_respected(self):
        for n in range(20):
            assert backoff_delay(0.5, 8.0, n, random_fn=lambda: 0.999) < 8.0 + 0.5

    def test_jitter_additive_within_base(self):
        for n in range(10):
            zero = backoff_delay(0.5, 8.0, n, random_fn=lambda: 0.0)
            full = backoff_delay(0.5, 8.0, n, random_fn=lambda: 1.0 - 1e-9)
            assert full - zero < 0.5

    def test_negative_attempt_rejected(self):
        with pytest.raises(ValueError):
            backoff_delay(0.5, 8.0, -1)


class TestClassification:
    @pytest.mark.parametrize('status', [429, 500, 502, 503, 504])
    def test_retryable_statuses(self, status):
        assert is_retryable(make_error(status)) is True

    @pytest.mark.parametrize(
        'exc',
        [
            make_error(400),
            make_error(401),
            make_error(403),
            make_error(404),
            GiteaAuthenticationError(),
            GiteaPermissionDenied(),
            DatasetRepositoryNotFound(),
            InmindHubError(status_code=200),
        ],
    )
    def test_non_retryable(self, exc):
        assert is_retryable(exc) is False

    def test_exhausted_marker_not_retryable(self):
        inner = make_error(503, path='a.bin')
        exhausted = InmindHubRetryExhausted(cause=inner, attempts=6)
        assert is_retryable(exhausted) is False

    def test_foreign_exception_not_retryable(self):
        assert is_retryable(ValueError('boom')) is False


class TestWithRetry:
    async def test_succeeds_first_try(self):
        clock = FakeClock()
        result = await with_retry(lambda: _ok(42), max_retries=5, base=0.5, cap=8.0, sleep=clock.sleep)
        assert result == 42
        assert clock.delays == []

    async def test_recovers_after_failures(self):
        clock = FakeClock()
        calls = {'n': 0}

        async def flaky():
            calls['n'] += 1
            if calls['n'] <= 3:
                raise make_error(503)
            return 'ok'

        result = await with_retry(flaky, max_retries=5, base=0.5, cap=8.0, sleep=clock.sleep,
                                   random_fn=lambda: 0.0)
        assert result == 'ok'
        assert calls['n'] == 4
        assert clock.delays == [0.5, 1.0, 2.0]

    async def test_non_retryable_raises_immediately(self):
        clock = FakeClock()
        err = DatasetRepositoryNotFound(path='x/y')
        with pytest.raises(DatasetRepositoryNotFound) as info:
            await with_retry(_raise(err), max_retries=5, base=0.5, cap=8.0, sleep=clock.sleep)
        assert info.value is err
        assert clock.delays == []

    async def test_exhaustion_wraps_cause(self):
        clock = FakeClock()
        err = make_error(503, path='dir/a.bin')
        with pytest.raises(InmindHubRetryExhausted) as info:
            await with_retry(_raise(err), max_retries=2, base=0.5, cap=8.0, sleep=clock.sleep,
                             random_fn=lambda: 0.0)
        exc = info.value
        assert exc.cause is err
        assert exc.original_code == err.code
        assert exc.path == 'dir/a.bin'
        assert exc.attempts == 3  # 1 次初始 + 2 次重试
        assert clock.delays == [0.5, 1.0]

    async def test_max_retries_zero_fails_fast(self):
        clock = FakeClock()
        with pytest.raises(InmindHubRetryExhausted):
            await with_retry(_raise(make_error(500)), max_retries=0, base=0.5, cap=8.0, sleep=clock.sleep)
        assert clock.delays == []

    async def test_retry_after_preferred_for_429(self):
        clock = FakeClock()
        calls = {'n': 0}

        async def flaky():
            calls['n'] += 1
            if calls['n'] == 1:
                raise make_error(429, retry_after=2.5)
            if calls['n'] == 2:
                raise make_error(429)  # 第二次无 Retry-After，回落退避
            return 'ok'

        await with_retry(flaky, max_retries=3, base=0.5, cap=8.0, sleep=clock.sleep, random_fn=lambda: 0.0)
        assert clock.delays == [2.5, 1.0]  # 第二次回落退避，attempt 计数照常递增

    async def test_negative_max_retries_rejected(self):
        with pytest.raises(ValueError):
            await with_retry(lambda: _ok(1), max_retries=-1, base=0.5, cap=8.0, sleep=FakeClock().sleep)


async def _ok(value):
    return value


def _raise(exc):
    async def inner():
        raise exc

    return inner
