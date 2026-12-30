"""异步指数退避重试：min(cap, base*2**n) + jitter，基于 asyncio.sleep。

分类规则：仅 InmindHubError 且 status_code 属于可重试集合时才重试；
INMIND_HUB_RETRY_EXHAUSTED 自身不可重试（防止嵌套包装）。
429 优先使用服务端 Retry-After（由传输层以 retry_after 秒数属性挂在异常上，
异常序列化白名单不含该属性，不会越过 API 边界）。
耗尽时抛 InmindHubRetryExhausted(cause=原始异常)，自动继承 code/path/status_code。

RetryPolicy 是传输层（下载/上传共用）的重试参数快照：from_config() 从
HubConfig 取 max_retries/backoff_base/backoff_cap，None 字段回落共享默认常量。
"""

from __future__ import annotations

import asyncio
import math
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import TypeVar

from .config import _DEFAULT_BACKOFF_BASE, _DEFAULT_BACKOFF_CAP, _DEFAULT_MAX_RETRIES, HubConfig
from .errors import InmindHubError, InmindHubRetryExhausted

T = TypeVar('T')

# 429 由 Retry-After 或退避处理；5xx 为服务端暂时性错误。
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER = 300.0


def parse_retry_after(value: str | None) -> float | None:
    """Parse delay seconds or an HTTP date, rejecting non-finite values."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        seconds = (date - datetime.now(timezone.utc)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return min(MAX_RETRY_AFTER, max(0.0, seconds))


@dataclass(frozen=True)
class RetryPolicy:
    """传输层重试参数快照（下载/上传共用，C12）。

    max_retries 为初始尝试之后的最大重试次数；base/cap 为指数退避的
    起步秒数与封顶秒数。from_config() 从 HubConfig 取值，None 字段回落
    与 HubConfig 共用的默认常量。
    """

    max_retries: int = _DEFAULT_MAX_RETRIES
    base: float = _DEFAULT_BACKOFF_BASE
    cap: float = _DEFAULT_BACKOFF_CAP

    @classmethod
    def from_config(cls, config: HubConfig) -> RetryPolicy:
        """config 中未显式指定的字段回落共享默认常量。"""
        return cls(
            max_retries=config.max_retries if config.max_retries is not None else _DEFAULT_MAX_RETRIES,
            base=config.backoff_base if config.backoff_base is not None else _DEFAULT_BACKOFF_BASE,
            cap=config.backoff_cap if config.backoff_cap is not None else _DEFAULT_BACKOFF_CAP,
        )


def is_retryable(exc: BaseException) -> bool:
    """该异常是否值得重试。4xx（除 429）立即上抛，不重试。

    显式 ``retryable = False`` 的异常（大小/哈希校验失败、响应格式错误等
    永久性故障，见 errors.py 约定）优先于 status_code 判定，直接不重试。
    """
    if isinstance(exc, InmindHubRetryExhausted):
        return False
    if getattr(exc, 'retryable', None) is False:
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
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 and math.isfinite(value):
        return min(MAX_RETRY_AFTER, float(value))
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
    这是固定预算入口；流式下载的进展续期走包内私有 ``_with_progress_retry``。
    """
    return await _run_with_retry(
        func,
        max_retries=max_retries,
        base=base,
        cap=cap,
        sleep=sleep,
        random_fn=random_fn,
        total_retries=max_retries,
        claim_progress=None,
    )


async def _with_progress_retry(
    func: Callable[[], Awaitable[T]],
    *,
    max_retries: int,
    base: float,
    cap: float,
    claim_progress: Callable[[], bool],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    random_fn: Callable[[], float] = random.random,
) -> T:
    """流式下载专用：有合格落盘进展时可补满基础额度，但累计重试不超过两倍。

    ``claim_progress`` 仅在可重试失败且总预算尚有余量时调用；返回真表示领取
    本轮进展并续期，由调用方负责在返回真时消费进展。每次获准重试都会消耗
    一次额度；退避指数按累计重试序号递增，补额不重置等待。无进展或门槛
    未达时的行为、异常包装均与 ``with_retry`` 一致。
    """
    return await _run_with_retry(
        func,
        max_retries=max_retries,
        base=base,
        cap=cap,
        sleep=sleep,
        random_fn=random_fn,
        total_retries=max_retries * 2,
        claim_progress=claim_progress,
    )


async def _run_with_retry(
    func: Callable[[], Awaitable[T]],
    *,
    max_retries: int,
    base: float,
    cap: float,
    sleep: Callable[[float], Awaitable[None]],
    random_fn: Callable[[], float],
    total_retries: int,
    claim_progress: Callable[[], bool] | None,
) -> T:
    """共享重试循环：固定预算与进展续期只在剩余额度处理上不同。"""
    if max_retries < 0:
        raise ValueError('max_retries 不能为负')
    retries = 0
    remaining = max_retries
    while True:
        try:
            return await func()
        except InmindHubError as exc:
            if not is_retryable(exc):
                raise
            if retries >= total_retries:
                raise InmindHubRetryExhausted(cause=exc, attempts=retries + 1) from None
            if claim_progress is not None and claim_progress():
                remaining = max_retries
            elif remaining <= 0:
                raise InmindHubRetryExhausted(cause=exc, attempts=retries + 1) from None
            remaining -= 1
            delay = _retry_after_delay(exc)
            if delay is None:
                delay = backoff_delay(base, cap, retries, random_fn=random_fn)
            await sleep(delay)
            retries += 1
