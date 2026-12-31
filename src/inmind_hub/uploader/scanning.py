"""上传本地扫描：清单规整、LFS 判定与哈希、有界并发和阈值字面模式。

本模块是 uploader 包内的私有实现，不属于包根或 uploader.__all__ 的公开导出。
发布级流程（实体上传、建树、提交和恢复）仍由 orchestrate 负责。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterable, Mapping
from pathlib import Path

from ..errors import InmindHubError
from ..gitattributes import is_lfs_path, literal_lfs_pattern, matches_pattern
from ..paths import valid_relative_path
from .core import UploadArtifact


async def scan_artifacts(
    pairs: list[tuple[str, Path]],
    patterns: tuple[str, ...],
    threshold: int,
    max_workers: int,
) -> list[UploadArtifact]:
    """按输入顺序返回扫描结果；并行 worker 失败时抛最小序号异常。"""
    if not pairs:
        return []
    if max_workers == 1 or len(pairs) == 1:
        return [await asyncio.to_thread(scan_file, path, local, patterns, threshold) for path, local in pairs]

    results: list[UploadArtifact | None] = [None] * len(pairs)
    failures: dict[int, BaseException] = {}
    next_index = 0

    async def worker() -> None:
        nonlocal next_index
        while next_index < len(pairs):
            index = next_index
            next_index += 1
            path, local = pairs[index]
            try:
                results[index] = await asyncio.to_thread(scan_file, path, local, patterns, threshold)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                failures[index] = exc
                raise

    tasks = [asyncio.ensure_future(worker()) for _ in range(min(max_workers, len(pairs)))]
    try:
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if failures:
            raise failures[min(failures)]
        return [result for result in results if result is not None]
    finally:
        # 无论成功、失败或取消，都等待 worker 协程退出，避免泄漏在途任务。
        await asyncio.gather(*tasks, return_exceptions=True)


async def scan_artifacts_tolerant(
    pairs: list[tuple[str, Path]],
    patterns: tuple[str, ...],
    threshold: int,
    max_workers: int,
) -> tuple[list[UploadArtifact], list[tuple[int, Exception]]]:
    """容错扫描：单文件缺失/不可读/变化记为该文件失败，其他文件继续。"""
    if not pairs:
        return [], []
    results: list[UploadArtifact | None] = [None] * len(pairs)
    failures: list[tuple[int, Exception]] = []
    if max_workers == 1 or len(pairs) == 1:
        for index, (path, local) in enumerate(pairs):
            try:
                results[index] = await asyncio.to_thread(scan_file, path, local, patterns, threshold)
            except (OSError, ValueError) as exc:
                failures.append((index, exc))
        return [item for item in results if item is not None], failures

    next_index = 0

    async def worker() -> None:
        nonlocal next_index
        while next_index < len(pairs):
            index = next_index
            next_index += 1
            path, local = pairs[index]
            try:
                results[index] = await asyncio.to_thread(scan_file, path, local, patterns, threshold)
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError) as exc:
                failures.append((index, exc))

    tasks = [asyncio.ensure_future(worker()) for _ in range(min(max_workers, len(pairs)))]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    failures.sort(key=lambda item: item[0])
    return [item for item in results if item is not None], failures


def normalize_files(
    files: Mapping[str, Path] | Iterable[tuple[str, Path]],
) -> list[tuple[str, Path]]:
    """清单规整 + 编程层预校验：坏输入在任何网络动作之前失败。

    与提交器的 _validate_tree_file 同一组规则（路径合法、无 .git 段、
    无重复路径），这里提前拦截是为了"不上传半个批次"——LFS 实体上传
    发生在提交器校验之前。
    """
    pairs = list(files.items()) if isinstance(files, Mapping) else list(files)
    if not pairs:
        raise ValueError('文件清单不能为空')
    seen: set[str] = set()
    out: list[tuple[str, Path]] = []
    for path, local in pairs:
        if not valid_relative_path(path) or any(part == '.git' for part in path.split('/')):
            raise ValueError(f'仓库相对路径不合法: {path!r}')
        if path in seen:
            raise ValueError(f'文件清单存在重复路径: {path!r}')
        seen.add(path)
        out.append((path, Path(local)))
    return out


def scan_file(path: str, local: Path, patterns: tuple[str, ...], threshold: int) -> UploadArtifact:
    """所有文件只 stat；仅需要 LFS 对象 ID 的内容流式计算 SHA-256。"""
    if not local.is_file():
        raise ValueError(f'本地文件不存在: {local}')
    size = local.stat().st_size
    lfs = size > 0 and (is_lfs_path(path, patterns) or size >= threshold)
    if not lfs:
        return UploadArtifact(local_path=local, path=path, size=size, sha256='', lfs=False)
    digest = hashlib.sha256()
    hashed_size = 0
    with local.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            hashed_size += len(chunk)
            digest.update(chunk)
    if hashed_size != size:
        raise ValueError(f'本地文件在扫描期间发生变化: {local}')
    return UploadArtifact(local_path=local, path=path, size=size, sha256=digest.hexdigest(), lfs=True)


def threshold_literal_patterns(artifacts: list[UploadArtifact], patterns: tuple[str, ...]) -> tuple[str, ...]:
    """为"阈值命中但未命中任何 pattern"的 LFS 文件生成根锚定字面模式。

    零字节文件不判 LFS（scan_file 已保证 lfs=True 时 size>0），这里无需再判。
    生成的字面模式逐条过自家匹配器自校验：转义/引号语义一旦与匹配器脱节，
    说明是编程错误，立刻暴露而不是把不一致的 .gitattributes 推上去。
    """
    extras: list[str] = []
    for item in artifacts:
        if item.lfs and not is_lfs_path(item.path, patterns):
            literal = literal_lfs_pattern(item.path)
            if not matches_pattern(item.path, literal):
                raise InmindHubError(f'LFS 字面模式自校验失败: {item.path!r}')
            extras.append(literal)
    return tuple(extras)
