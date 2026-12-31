"""LFS 单对象 PUT 的对账恢复重试。

本模块只封装“尝试 → 传输结果不明时刷新动作 → 确认已有则收敛 / 仍缺失则用新动作继续”
的领域流程；通用次数、退避和异常包装仍由 ``retry.with_retry`` 提供，进度与 HTTP
细节由调用方注入。串行与并发上传共用这一实现，不依赖 ``LfsUploader`` 实例。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..errors import InmindHubError, LfsUploadError
from ..lfs import LfsActionMap
from ..retry import RetryPolicy, with_retry
from .rules import ActionPlan


async def put_with_action_recovery(
    actions: LfsActionMap,
    *,
    plan_action: Callable[[object], ActionPlan],
    refresh_actions: Callable[[], Awaitable[LfsActionMap]],
    put_once: Callable[[ActionPlan, Callable[[int], None]], Awaitable[int]],
    retry: RetryPolicy,
    on_attempt_start: Callable[[], None],
    on_bytes: Callable[[int], None],
) -> tuple[int, LfsActionMap]:
    """执行可对账的 PUT 重试，返回已发送字节数和最新动作集合。

    ``actions`` 必须包含 ``upload``。每次尝试先调用 ``on_attempt_start``，再把本次
    已交字节同步给 ``on_bytes``。只有已交出至少一个内容块、且传输异常带内部
    “结果未知”标记时，才调用 ``refresh_actions`` 重询同一对象：

    - 刷新后不再要求 ``upload``：先前实体已就绪，返回本次已交字节数；
    - 仍要求 ``upload``：用 ``plan_action`` 校验并更新下一轮计划，再沿原
      ``RetryPolicy`` 退避重试；
    - 重询失败直接传播；刷新动作不合法时标记为不可重试，不重新 PUT。

    返回值中的动作集合始终是当前最新版本，调用方据此决定是否及如何 verify。
    """
    current = actions
    plan = plan_action(current['upload'])

    async def attempt() -> int:
        nonlocal current, plan
        on_attempt_start()
        sent = 0

        def track(count: int) -> None:
            nonlocal sent
            sent += count
            on_bytes(count)

        try:
            return await put_once(plan, track)
        except InmindHubError as exc:
            if sent == 0 or not exc._transport_outcome_unknown:
                raise
            current = await refresh_actions()
            if 'upload' not in current:
                return sent
            try:
                plan = plan_action(current['upload'])
            except LfsUploadError as invalid:
                invalid._protocol_fatal = True
                invalid.retryable = False
                raise invalid from None
            raise

    sent = await with_retry(
        attempt,
        max_retries=retry.max_retries,
        base=retry.base,
        cap=retry.cap,
    )
    return sent, current
