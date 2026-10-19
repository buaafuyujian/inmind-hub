"""异步指数退避重试：min(cap, base*2**n) + jitter，基于 asyncio.sleep。

分类规则：仅 InmindHubError 且 status_code 属于可重试集合时才重试；
INMIND_HUB_RETRY_EXHAUSTED 自身不可重试（防止嵌套包装）。
429 优先使用服务端 Retry-After（由传输层以 retry_after 秒数属性挂在异常上，
异常序列化白名单不含该属性，不会越过 API 边界）。
耗尽时抛 InmindHubRetryExhausted(cause=原始异常)，自动继承 code/path/status_code。
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from .errors import InmindHubError, InmindHubRetryExhausted

T = TypeVar('T')

# 429 由 Retry-After 或退避处理；5xx 为服务端暂时性错误。
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


def is_retryable(exc: BaseException) -> bool:
    """该异常是否值得重试。4xx（除 429）立即上抛，不重试。"""
    if isinstance(exc, InmindHubRetryExhausted):
        return False
    return getattr(exc, 'status_code', None) in RETRYABLE_STATUS_CODES


def backoff_delay(base: float, cap: float, attempt: int, *, random_fn: Callable[[], float] = random.random) -> float:
    """第 attempt 次重试（从 0 起算）的等待秒数：min(cap, base*2**attempt) + jitter∈[0, base)。"""
    if attempt < 0:
        raise ValueError('attempt 不能为负')
    return min(cap, base * 2.0**attempt) + base * random_fn()


def _retry_after_delay(exc: InmindHubError) -> float | None:
    """读取传输层挂在异常上的 Retry-After 秒数（仅 429 场景设置）。"""
    value = getattr(exc, 'retry_after', None)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


async def with_retry(
    func: Callable[[], Awaitable[T]],
    *,
    max_retries: int,
    base: float,
    cap: float,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    random_fn: Callable[[], float] = random.random,
) -> T:
    """执行 func，可重试错误按指数退避重试，耗尽抛 InmindHubRetryExhausted。

    max_retries 为初始尝试之后的最大重试次数：max_retries=5 表示至多 6 次尝试。
    """
    if max_retries < 0:
        raise ValueError('max_retries 不能为负')
    attempt = 0
    while True:
        try:
            return await func()
        except InmindHubError as exc:
            if not is_retryable(exc):
                raise
            if attempt >= max_retries:
                raise InmindHubRetryExhausted(cause=exc, attempts=attempt + 1) from None
            delay = _retry_after_delay(exc)
            if delay is None:
                delay = backoff_delay(base, cap, attempt, random_fn=random_fn)
            await sleep(delay)
            attempt += 1
