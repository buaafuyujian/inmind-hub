"""传输进度观测：TransferHandle（快照查询 + 事件回调，线程/协程安全）。

两种消费方式，对应两类宿主：

- ``snapshot()`` 主动查询：返回不可变快照 dataclass，适合 UI 轮询；
- ``on_event`` 回调：``file_start`` / ``file_bytes`` / ``file_done`` 三类事件，
  适合实时进度条或日志。

并发模型与隔离语义（重要）：

- 所有状态都保存在 TransferHandle **实例**中，没有模块级全局变量；
  默认每个下载会话（Downloader）使用自己的私有 handle，互不干扰。
- 实例内部用 threading.Lock 保护：下载在 asyncio 事件循环里推进，
  而 snapshot()/回调消费方可能在另一个线程（如 Qt UI 线程），锁保证两种
  并发下计数都不丢。
- 回调在锁外调用：回调内再调 snapshot() 或注册新回调不会死锁；
  代价是"事件发出后、回调执行前"状态可能已被后续事件推进——消费方
  应以 snapshot() 为准，事件仅作"有变化"的通知（携带当时的计数副本）。
- 若调用方把同一 handle 显式传给多个并发下载器，即声明要聚合视图：
  per-file 状态以 (repo, path) 为键，不同仓库同名文件不会互相覆盖；
  快照数值为该 handle 接入的所有会话的累计。
- 事件与快照绝不携带 URL、请求头或凭证，只带 repo/path/字节计数。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

logger = logging.getLogger(__name__)

EventKind = Literal['file_start', 'file_bytes', 'file_done', 'file_failed']


@dataclass(frozen=True)
class ProgressEvent:
    """单个进度事件；数值为发出瞬间的累计副本，消费方以 snapshot() 为准。"""

    kind: EventKind
    repo: str
    path: str
    bytes_done: int  # 该文件已累计字节
    bytes_total: int  # 该文件声明总字节（file_start 时已知）
    files_done: int  # 全局已完成文件数
    files_total: int  # 全局总文件数


@dataclass(frozen=True)
class FileProgress:
    """单个文件的进度状态；snapshot() 中的不可变视图。"""

    path: str
    bytes_done: int
    bytes_total: int
    finished: bool


@dataclass(frozen=True)
class ProgressSnapshot:
    """某一时刻的全部进度；字段均为当时累计值，查询后不受后续事件影响。"""

    files: tuple[FileProgress, ...]
    bytes_done: int
    bytes_total: int
    files_done: int
    files_total: int


@dataclass
class _FileState:
    """文件级可变状态；只在锁内访问。"""

    bytes_total: int
    bytes_done: int = 0
    finished: bool = False


class TransferHandle:
    """进度句柄：下载器往里写事件，调用方查快照或挂回调。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._files: dict[tuple[str, str], _FileState] = {}
        self._bytes_done = 0
        self._bytes_total = 0
        self._files_total = 0
        self._files_done = 0
        self._subscribers: list[Callable[[ProgressEvent], None]] = []

    # ---- 订阅 ----

    def on_event(self, callback: Callable[[ProgressEvent], None]) -> Callable[[], None]:
        """订阅事件；返回取消函数。回调在锁外、事件循环线程上同步调用。

        回调抛出的异常不会中断下载（打印后吞掉），进度观测不允许
        反过来弄坏传输主流程。
        """
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    # ---- 查询 ----

    def snapshot(self) -> ProgressSnapshot:
        """返回当前累计值的不可变快照；可与事件并发调用。"""
        with self._lock:
            files = tuple(
                FileProgress(
                    path=path,
                    bytes_done=state.bytes_done,
                    bytes_total=state.bytes_total,
                    finished=state.finished,
                )
                for (repo, path), state in self._files.items()
            )
            return ProgressSnapshot(
                files=files,
                bytes_done=self._bytes_done,
                bytes_total=self._bytes_total,
                files_done=self._files_done,
                files_total=self._files_total,
            )

    def forget(self) -> None:
        """清空全部状态（含已完成条目）；长驻进程在会话间复用 handle 时调用。"""
        with self._lock:
            self._files.clear()
            self._bytes_done = 0
            self._bytes_total = 0
            self._files_total = 0
            self._files_done = 0

    # ---- 写入（下载器侧 API） ----

    def file_start(self, repo: str, path: str, size: int) -> None:
        """登记一个文件开始下载；size 为声明总字节。"""
        key = (repo, path)
        with self._lock:
            previous = self._files.get(key)
            if previous is not None:
                # 同一 (repo, path) 重复 start（重试场景）：先整体回滚上一轮
                # 计数，再按新声明重新统计，避免同一文件被累计两次。
                self._bytes_done -= previous.bytes_done
                self._bytes_total -= previous.bytes_total
                self._files_total -= 1
                if previous.finished:
                    self._files_done -= 1
            self._files_total += 1
            self._bytes_total += size
            self._files[key] = _FileState(bytes_total=size)
            state = self._files[key]
            event = self._make_event_locked('file_start', repo, path, state)
        self._emit(event)

    def file_bytes(self, repo: str, path: str, count: int) -> None:
        """累加已接收字节；count 必须 > 0。未知文件（未 start）的计数被忽略。"""
        if count <= 0:
            return
        key = (repo, path)
        with self._lock:
            state = self._files.get(key)
            if state is None or state.finished:
                return
            state.bytes_done += count
            self._bytes_done += count
            event = self._make_event_locked('file_bytes', repo, path, state)
        self._emit(event)

    def file_skip(self, repo: str, path: str) -> None:
        """文件因命中去重（同 oid 已下载）而零流量完成：注销该条目。

        pointer 探路字节同步回滚，全局计数保持"真实传输流量"语义；
        未 start 或已 finished 的文件忽略。不发事件。
        """
        key = (repo, path)
        with self._lock:
            state = self._files.get(key)
            if state is None or state.finished:
                return
            self._bytes_done -= state.bytes_done
            self._bytes_total -= state.bytes_total
            self._files_total -= 1
            del self._files[key]

    def file_resize(self, repo: str, path: str, size: int) -> None:
        """修改文件的进度目标（pointer 识别后切换到实体大小）。

        已收字节清零：pointer 阶段只是探路（131 字节左右），不计入实体
        进度；全局计数同步回滚。不发事件，随后的 file_bytes 事件自然
        驱动 UI 更新。未 start 或已 finished 的文件忽略。
        """
        key = (repo, path)
        with self._lock:
            state = self._files.get(key)
            if state is None or state.finished:
                return
            self._bytes_total += size - state.bytes_total
            self._bytes_done -= state.bytes_done
            state.bytes_total = size
            state.bytes_done = 0

    def file_done(self, repo: str, path: str) -> None:
        """标记文件完成；未收到的字节差额会计入 done（防御截断响应提前结束）。"""
        key = (repo, path)
        with self._lock:
            state = self._files.get(key)
            if state is None or state.finished:
                return
            missing = state.bytes_total - state.bytes_done
            if missing > 0:
                state.bytes_done += missing
                self._bytes_done += missing
            state.finished = True
            self._files_done += 1
            event = self._make_event_locked('file_done', repo, path, state)
        self._emit(event)

    def file_failed(self, repo: str, path: str) -> None:
        """标记文件失败：注销条目，避免半成品永久占用分母。

        部分已收字节一并回滚：bytes_done 只反映"当前在途任务"的进度，
        失败文件不得让全局百分比越界（done <= total 恒成立）；
        条目注销后，迟到的 bytes 事件因查不到文件而被忽略；
        同一 path 重试时 file_start 从零重建，不叠加旧账。
        """
        key = (repo, path)
        with self._lock:
            state = self._files.get(key)
            if state is None or state.finished:
                return
            self._bytes_done -= state.bytes_done
            self._files_total -= 1
            self._bytes_total -= state.bytes_total
            del self._files[key]
            event = self._make_event_locked('file_failed', repo, path, state)
        self._emit(event)

    # ---- 内部 ----

    def _make_event_locked(
        self, kind: EventKind, repo: str, path: str, state: _FileState
    ) -> ProgressEvent:
        """构造事件副本；必须在锁内调用（读取全局计数）。不触发回调。"""
        return ProgressEvent(
            kind=kind,
            repo=repo,
            path=path,
            bytes_done=state.bytes_done,
            bytes_total=state.bytes_total,
            files_done=self._files_done,
            files_total=self._files_total,
        )

    def _emit(self, event: ProgressEvent) -> None:
        """锁外调用全部回调；单条回调异常只告警不传播。"""
        with self._lock:
            subscribers = list(self._subscribers)
        for callback in subscribers:
            try:
                callback(event)
            except Exception:  # noqa: BLE001 -- 观测回调绝不影响传输主流程
                # 仍要留痕：吞掉是为保护传输，不是让回调里的 bug 无声消失。
                logger.warning('进度回调 %r 抛出异常，已吞掉', callback, exc_info=True)
