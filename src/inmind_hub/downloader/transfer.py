"""单文件传输：把一个字节流 chunk 写到磁盘，在边界处校验凭据与格式。

路径即目录树中的最终落盘位置；交接对象：

- 默认 RESUMABLE 先写 ``<目标><part_suffix>``（默认 ``.part``），普通失败保留
  .part + sidecar 供跨调用续传（C11）；隔离模式按逻辑调用选独享随机碎片，同调用重试
  复用，最终失败或取消只清自己的碎片，不跨调用续传；两种模式都在全部校验通过后经
  可靠替换发布（正常直接原子替换，覆盖失败才备份切换）；真损坏仍删除碎片全量重下；
- REST raw 禁止重定向（Gitea raw 端点不发跳转，跳转变为异常）；
  LFS 实体允许跳转，重定向时校验目标 URL（跳数上限由 max_redirect_hops 控制，
  默认 MAX_REDIRECT_HOPS，C18 起可由配置覆盖；lfs_follow_redirects=False 时
  重定向即确定性失败）
- 跨源时只携带"最小"凭据：跨源时替换为 ``Accept-Encoding: identity + LFS UA``
  最小头（签名 URL 与 action header 自带授权，SDK 不主动外发 Gitea Token），
  Range/If-Range 续传头一并保留
- HTTPS 来源禁止降级为 HTTP（防 sslstrip 式降级）
- 每次请求清空客户端 cookie jar，防存储侧 Cookie 跨文件/目录传播
- 正式读取时声明 size 为上界；超过即断并视为失败；已知 oid 时逐 chunk 校验 SHA-256
- 异常统一映射为业务异常（``from None``），原始 httpx 异常不携带原始
  请求（含签名 URL、Authorization 头等敏感信息）

断点续传（C11）：

- sidecar ``<目标>.part.meta`` 记录 key/oid/size/etag/lfs：LFS 实体按
  (oid, size) 匹配（预签名 URL 每次 Batch 都变，URL 不参与匹配），raw 按
  (key, size) 匹配；key 是 URL 的 SHA-256 指纹，原始签名 URL 不落盘；
- 续传发 ``Range: bytes=<已有>-``（有 etag 时附 ``If-Range``），
  206 追加写、200 截断重写（内容已变或服务端忽略 Range）、416 直接校验收尾；
- 进度只上报新增字节，续传不重报已有部分。

重试（C12）：可重试错误（429/5xx、连接类失败，以及流正常结束但未写满声明区间的
不足响应）由外层按指数退避重试；每次重试重新进入传输，C11 sidecar 自动断点续传，
已下载字节不重复传输。不足响应在抛出前先保存已写前缀与检查点，零字节不产生进展；
超额、响应范围/编码错误、哈希失败与重定向链错误仍是永久性错误（retryable=False），
立即上抛并清理碎片，不烧重试预算。
流式下载只把本次真实写到 .part 新最高位置的净新增按 chunk_size 累计；自上次
续期达到门槛时，可重试失败把剩余额度补回 max_retries，累计重试硬上限仍是
2 * max_retries，退避按累计次数递增。旧检查点与回退重放不产生进展。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import IO
from urllib.parse import urljoin, urlsplit

import httpx

from .._http_rules import is_html_media_type
from ..config import SingleFileDownloadMode
from ..errors import (
    DownloadError,
    DownloadHashMismatch,
    DownloadSizeMismatch,
    LfsDownloadError,
    LfsHashMismatch,
    RepositoryAuthenticationError,
    RepositoryPermissionDenied,
)
from ..retry import RetryPolicy, _with_progress_retry, parse_retry_after
from .cleanup import remove_local_path
from .hashes import new_git_blob_digest
from .replacement import replace_downloaded_async
from .resume import (
    EMPTY_PREFIX_SHA256,
    ResumeState,
    clear_resume_state,
    read_resume_state,
    resume_key_for_url,
    write_resume_state,
)
from .rules import MAX_REDIRECT_HOPS, REDIRECT_STATUSES, http_url, origin

# 续传请求固定为 bytes=<start>-，因此 206 必须明确给出起止位置和总大小。
# 三个数字都捕获下来逐项检查；fullmatch 负责拒绝尾随文本等非法格式。
_CONTENT_RANGE_RE = re.compile(r'bytes (\d+)-(\d+)/(\d+)')
_CHECKPOINT_BYTES = 8 * 1024 * 1024
logger = logging.getLogger(__name__)


def _download_partial_path(destination: Path, part_suffix: str, mode: SingleFileDownloadMode) -> Path:
    """为一次逻辑下载选择碎片路径；随机名只用于隔离模式，调用重试复用同一路径。"""
    if mode is SingleFileDownloadMode.ISOLATED:
        return destination.with_name(f'.{destination.name}.{uuid.uuid4().hex[:12]}{part_suffix}')
    return destination.with_name(destination.name + part_suffix)


def _discard_isolated_partial(partial: Path) -> None:
    """整次隔离下载失败或取消后，只清理本次调用自己的随机碎片和 sidecar。"""
    try:
        remove_local_path(partial)
    except OSError:
        logger.warning('隔离下载碎片清理失败')
    try:
        clear_resume_state(partial)
    except OSError:
        logger.warning('隔离下载续传元数据清理失败')


class _WrittenProgress:
    """本次流式下载的最高已写位置与已兑换进展，仅用于重试预算续期。

    基线从成功准备续传现场后的偏移开始，旧检查点不算本次进展；只记录
    已成功写入正文的绝对位置，回退重写到旧位置不会增加净进展。
    """

    def __init__(self) -> None:
        self._started = False
        self._highest = 0
        self._claimed = 0

    def start(self, offset: int) -> None:
        """仅第一次尝试建立基线，后续重试的既有字节不计为新进展。"""
        if self._started:
            return
        self._started = True
        self._highest = offset
        self._claimed = offset

    def observe(self, offset: int) -> None:
        """记录已成功写入的正文位置；回退重写低于历史最高位置时忽略。"""
        if offset > self._highest:
            self._highest = offset

    def claim(self, required: int) -> bool:
        """累计净新增达到门槛时领取并清空已兑换进展，返回是否准予续期。"""
        if not self._started or required <= 0 or self._highest - self._claimed < required:
            return False
        self._claimed = self._highest
        return True


def _new_content_digest(size: int, oid: str | None, git_sha: str | None) -> hashlib._Hash | None:
    """创建随接收字节更新的哈希器；raw 与 LFS 在一次传输中只使用一种。"""
    if oid is not None:
        return hashlib.sha256()
    if git_sha is None:
        return None
    # Git blob 头部必须先于第一个内容 chunk 写入，具体规则与缓存校验共享。
    return new_git_blob_digest(size, git_sha)


def _verify_content_digest(
    digest: hashlib._Hash | None,
    oid: str | None,
    git_sha: str | None,
    path: str,
) -> None:
    """直接比较流式累计结果，避免完成后再次读取整个临时文件。"""
    if digest is None:
        return
    actual = digest.hexdigest()
    if git_sha is not None and actual != git_sha:
        raise DownloadHashMismatch(path=path)
    if oid is not None and actual != oid:
        raise LfsHashMismatch('Git LFS 文件 SHA-256 校验失败', path=path)


async def stream_file_to_disk(
    client: httpx.AsyncClient,
    url: str,
    destination: Path,
    *,
    path: str,
    size: int,
    headers: dict[str, str],
    oid: str | None = None,
    git_sha: str | None = None,
    lfs: bool = False,
    lfs_user_agent: str,
    chunk_size: int,
    on_bytes: Callable[[int], None] | None = None,
    part_suffix: str = '.part',
    retry: RetryPolicy | None = None,
    follow_lfs_redirects: bool = True,
    max_redirect_hops: int = MAX_REDIRECT_HOPS,
    mode: SingleFileDownloadMode = SingleFileDownloadMode.RESUMABLE,
    replace_retry_timeout: float = 0.0,
) -> None:
    """从 ``url`` 流式写盘到 ``destination``，全部校验通过后才可靠替换发布。

    参数
    ----
    client:
        复用的 httpx 异步客户端；cookie jar 会被每次请求清空，防传播
    destination:
        正式文件路径；写入期间在同目录使用固定 ``.part`` 碎片或隔离模式的独享随机碎片
    path:
        仓库内路径；仅用于错误消息，不做任何 URL/文件拼接
    size:
        内容的精确字节数；超额或不足都视为失败
    headers:
        首跳请求头；LFS 重定向到跨源时会被替换为最小头
    oid:
        内容的 SHA-256（LFS 对象）；给定时逐 chunk 校验；普通文件为 None
    git_sha:
        普通 Git blob 的完整 SHA-1/SHA-256；Provider 提供时在落盘前校验
    lfs:
        True 表示 LFS 实体下载（允许重定向）；False 表示 REST raw 下载，禁止重定向
    lfs_user_agent:
        LFS 跨源统一使用的 User-Agent（git-lfs 伪装，供存储侧识别）
    chunk_size:
        流式读取的内存字节上限，也是重试续期所需的累计净新增门槛
    on_bytes:
        每收到一个非空 chunk 时同步调用，参数为字节数；仅上报续传新增部分
    part_suffix:
        碎片临时文件后缀；LFS 实体用 ``.lfs.part``，与 raw/pointer 阶段的
        ``.part`` 隔离——否则续传重下 pointer 时会按"残留垃圾"清掉已保留的
        实体碎片（真实仓库 e2e 发现的 bug）
    retry:
        重试策略（None 取模块默认：基础额度 5 次、0.5s 起步、8s 封顶）；只重试
        429/5xx 与连接类失败，校验失败与重定向错误立即上抛（errors.py 的
        retryable 约定）；每次重试重新进入传输，C11 sidecar 自动断点续传。
        合格落盘进展可补满基础额度，累计重试最多为基础额度两倍；0 不重试
    follow_lfs_redirects:
        C18：LFS 实体是否跟随 3xx 重定向（默认 True）；False 时遇重定向抛
        ``LfsDownloadError(retryable=False)``，供网关存储不跳转/安全审计场景
    max_redirect_hops:
        C18：重定向链最多允许的总跳数（默认 ``rules.MAX_REDIRECT_HOPS``=5）
    mode:
        单文件下载模式。默认 RESUMABLE 保留固定碎片和跨调用续传；ISOLATED 仅在本次
        调用内复用独享随机碎片，最终失败或取消时清理，不跨调用续传。
    replace_retry_timeout:
        最终 ``os.replace`` 失败后的总重试预算（秒）；0 只尝试一次。由 ``Downloader``
        传入解析后的配置值，等待不会阻塞事件循环。
    """
    policy = retry if retry is not None else RetryPolicy()
    written = _WrittenProgress()
    partial = _download_partial_path(destination, part_suffix, mode)
    succeeded = False
    try:
        await _with_progress_retry(
            lambda: _stream_once(
                client,
                url,
                destination,
                path=path,
                size=size,
                headers=headers,
                oid=oid,
                git_sha=git_sha,
                lfs=lfs,
                lfs_user_agent=lfs_user_agent,
                chunk_size=chunk_size,
                on_bytes=on_bytes,
                part_suffix=part_suffix,
                follow_lfs_redirects=follow_lfs_redirects,
                max_redirect_hops=max_redirect_hops,
                written=written,
                partial=partial,
                replace_retry_timeout=replace_retry_timeout,
            ),
            max_retries=policy.max_retries,
            base=policy.base,
            cap=policy.cap,
            claim_progress=lambda: written.claim(chunk_size),
        )
        succeeded = True
    finally:
        if mode is SingleFileDownloadMode.ISOLATED and not succeeded:
            _discard_isolated_partial(partial)


async def _stream_once(
    client: httpx.AsyncClient,
    url: str,
    destination: Path,
    *,
    path: str,
    size: int,
    headers: dict[str, str],
    oid: str | None = None,
    git_sha: str | None = None,
    lfs: bool = False,
    lfs_user_agent: str,
    chunk_size: int,
    on_bytes: Callable[[int], None] | None = None,
    part_suffix: str = '.part',
    follow_lfs_redirects: bool = True,
    max_redirect_hops: int = MAX_REDIRECT_HOPS,
    written: _WrittenProgress | None = None,
    partial: Path | None = None,
    replace_retry_timeout: float = 0.0,
) -> None:
    """单次网络传输尝试（不含网络重试）；短 206 区间顺序续完，最终替换可按预算重试。"""
    # 追加而非替换后缀：a.bin 与 a.txt 的碎片不能都退化成 a.part。
    if partial is None:
        partial = destination.with_name(destination.name + part_suffix)
    destination.parent.mkdir(parents=True, exist_ok=True)
    original_url = url
    resume_key = resume_key_for_url(original_url)
    state, downloaded = _prepare_resume(partial, resume_key, size, lfs, oid)
    digest = _new_content_digest(size, oid, git_sha)
    prefix_digest = hashlib.sha256()
    if state is not None:
        try:
            # 同一次顺序读盘校验已确认前缀，并补算可选 Git blob/LFS 哈希。
            await asyncio.to_thread(
                _seed_digest,
                partial,
                digest,
                chunk_size,
                downloaded=downloaded,
                prefix_digest=prefix_digest,
                expected_prefix=state.prefix_sha256,
            )
        except ValueError:
            # 前缀与检查点不符时不得续传；清理后按全量响应重建现场。
            remove_local_path(partial)
            clear_resume_state(partial)
            state = None
            downloaded = 0
            digest = _new_content_digest(size, oid, git_sha)
            prefix_digest = hashlib.sha256()
    if written is not None:
        written.start(downloaded)
    since_checkpoint = 0
    full_restart_attempted = False
    request_headers = dict(headers)
    if state is not None:
        request_headers['Range'] = f'bytes={downloaded}-'
        if state.etag and not state.etag.startswith('W/'):
            # If-Range 只接受强校验器；弱 ETag 不能证明两个响应属于同一内容版本。
            request_headers['If-Range'] = state.etag
        elif state.last_modified:
            request_headers['If-Range'] = state.last_modified

    while True:
        for hop in range(max_redirect_hops + 1):
            try:
                async with client.stream('GET', url, headers=request_headers) as response:
                    if lfs and response.status_code in REDIRECT_STATUSES:
                        # C18：配置禁跳时重定向是确定性结果，不烧重试预算。
                        if not follow_lfs_redirects:
                            raise LfsDownloadError('Git LFS 重定向已被配置禁用', path=path, retryable=False)
                        url, request_headers = _next_hop(
                            response, hop, url, path, lfs_user_agent, request_headers, max_redirect_hops
                        )
                        continue
                    if state is not None and response.status_code == 416:
                        if downloaded == size:
                            # 只有本地碎片已完整时才允许零字节校验收尾。
                            await _finalize_completed_partial(
                                partial,
                                destination,
                                downloaded,
                                size,
                                digest,
                                oid,
                                path,
                                git_sha=git_sha,
                                replace_retry_timeout=replace_retry_timeout,
                            )
                            return
                        if lfs and not full_restart_attempted:
                            # 某些网关会对合法 Range 返回 416，且其声明总大小不可信。
                            # 不完整碎片不据此收尾，与 HTML 拒绝共用一次全量回退。
                            full_restart_attempted = True
                            request_headers = {
                                key: value
                                for key, value in request_headers.items()
                                if key.lower() not in {'range', 'if-range'}
                            }
                            break
                        await _finalize_completed_partial(
                            partial,
                            destination,
                            downloaded,
                            size,
                            digest,
                            oid,
                            path,
                            git_sha=git_sha,
                            replace_retry_timeout=replace_retry_timeout,
                        )
                    if (
                        lfs
                        and state is not None
                        and response.status_code == 200
                        and is_html_media_type(response.headers.get('Content-Type', ''))
                        and not full_restart_attempted
                    ):
                        # 部分存储网关用 HTML 错误页拒绝 Range。仅在本次续传中回退一次，
                        # 下一请求显式去掉 Range/If-Range；仍是 HTML 则由正常校验拒绝。
                        full_restart_attempted = True
                        request_headers = {
                            key: value
                            for key, value in request_headers.items()
                            if key.lower() not in {'range', 'if-range'}
                        }
                        break
                    range_end = size
                    if state is not None and response.status_code == 206:
                        # 服务端可以缩短本次区间；end+1 是下一轮请求的排他边界。
                        range_end = _check_content_range(response, downloaded, size, path) + 1
                        _check_response_validators(response, state, path)
                        mode = 'ab'
                    else:
                        # 200：If-Range 失效（内容已变）或服务端忽略 Range，
                        # 截断全量重写；校验状态与非续传路径完全对齐
                        state = None
                        downloaded = 0
                        if digest is not None:
                            # 全量重写必须同时丢弃旧碎片已预填的 Git blob/LFS 哈希状态。
                            digest = _new_content_digest(size, oid, git_sha)
                        prefix_digest = hashlib.sha256()
                        since_checkpoint = 0
                        request_headers = dict(headers)
                        _check_status(response, path, lfs)
                        # 尽早落空检查点：即使随后立刻中断，下次也能安全恢复。
                        state = ResumeState(
                            key=resume_key,
                            size=size,
                            etag=response.headers.get('ETag'),
                            last_modified=response.headers.get('Last-Modified'),
                            lfs=lfs,
                            oid=oid,
                            downloaded_bytes=0,
                            prefix_sha256=EMPTY_PREFIX_SHA256,
                        )
                        write_resume_state(partial, state)
                        mode = 'wb'
                    # 响应元数据全部可信后才开始写碎片，避免无效长度或编码污染续传现场。
                    _check_response_headers(response, range_end - downloaded, path)
                    # open/close 仍由上下文管理器负责，避免工作线程 open 的取消窗口。
                    with open(partial, mode) as output:
                        try:
                            async for chunk in response.aiter_bytes(chunk_size):
                                if not chunk:
                                    continue
                                downloaded += len(chunk)
                                # 正文不得超过当前声明区间；多出的字节不属于本区间，不能留给下一轮。
                                if downloaded > range_end:
                                    raise DownloadSizeMismatch('下载文件大小不匹配', path=path)
                                await asyncio.to_thread(output.write, chunk)
                                if written is not None:
                                    written.observe(downloaded)
                                if on_bytes is not None:
                                    on_bytes(len(chunk))
                                if digest is not None:
                                    digest.update(chunk)
                                prefix_digest.update(chunk)
                                since_checkpoint += len(chunk)
                                if since_checkpoint >= _CHECKPOINT_BYTES:
                                    assert state is not None
                                    state = await asyncio.to_thread(
                                        _save_checkpoint, partial, output, state, downloaded, prefix_digest
                                    )
                                    since_checkpoint = 0
                            if downloaded < range_end:
                                # 正常结束但不足不是内容损坏；先持久化已收前缀，再按连接类失败续传。
                                assert state is not None
                                if since_checkpoint:
                                    state = await asyncio.to_thread(
                                        _save_checkpoint, partial, output, state, downloaded, prefix_digest
                                    )
                                raise DownloadError('下载响应提前结束', path=path)
                        except httpx.HTTPError:
                            # 可处理的网络异常只需收尾一次；强制终止则回退到最近周期检查点。
                            if since_checkpoint:
                                assert state is not None
                                state = await asyncio.to_thread(
                                    _save_checkpoint, partial, output, state, downloaded, prefix_digest
                                )
                            raise
                    if downloaded != range_end:
                        raise DownloadSizeMismatch('下载文件大小不匹配', path=path)
                    if downloaded == size:
                        _verify_content_digest(digest, oid, git_sha, path)
                        # 文件句柄先关闭再替换（兼容 Windows，删除占用文件时才可成功替换）
                        await replace_downloaded_async(
                            partial,
                            destination,
                            retry_timeout=replace_retry_timeout,
                        )
                        clear_resume_state(partial)
                        return
                    # 当前短区间已完整写盘；保留原校验器，从排他边界继续请求。
                    request_headers = dict(request_headers)
                    request_headers['Range'] = f'bytes={downloaded}-'
                    break
            except (DownloadSizeMismatch, DownloadHashMismatch, LfsHashMismatch):
                if lfs and state is not None and response.status_code == 206 and not full_restart_attempted:
                    # 不可信 206 在写盘前/收尾时均可放弃；不携带续传头全量核对一次。
                    full_restart_attempted = True
                    request_headers = {
                        key: value for key, value in request_headers.items() if key.lower() not in {'range', 'if-range'}
                    }
                    break
                # 内容损坏（大小/哈希/续传范围不符）：碎片不可信，删除后下次全量重下
                remove_local_path(partial)
                clear_resume_state(partial)
                raise
            except httpx.HTTPError:
                # 原始异常不携带签名 URL 与凭据头，统一映射（也不携带原始异常链）
                raise DownloadError('文件下载连接失败或超时', path=path) from None
            finally:
                # 存储侧 Cookie 也可能随文件响应传播
                client.cookies.clear()
        else:
            # 防御性兜底：未通过完整校验并落盘时，绝不能把本次下载当作成功。
            raise LfsDownloadError('Git LFS 重定向链无效', path=path, retryable=False)


def _prepare_resume(
    partial: Path,
    key: str,
    size: int,
    lfs: bool,
    oid: str | None,
) -> tuple[ResumeState | None, int]:
    """决定续传起点；残留垃圾（不同源/超大小/无 sidecar）清空后从 0 开始。

    LFS 按 (oid, size) 匹配（URL 不参与，预签名 URL 每次 Batch 都变），
    raw 按 (key, size) 匹配；正确性由收尾 SHA-256==oid 兜底。
    """
    state = read_resume_state(partial)
    actual_size = partial.stat().st_size if state is not None else 0
    downloaded = state.downloaded_bytes if state is not None else None
    garbage = (
        state is None  # 无 sidecar 的孤儿碎片
        or not state.compatible_with(key, size, lfs, oid)
        or downloaded is None  # 旧格式没有可证明的检查点
        or state.prefix_sha256 is None
        or not 0 <= downloaded <= size
        or actual_size < downloaded
    )
    if garbage:
        remove_local_path(partial)
        clear_resume_state(partial)
        return None, 0
    # 实际文件可能包含上次崩溃后多写的尾部，调用方校验前缀后再截断。
    assert downloaded is not None
    return state, downloaded


def _seed_digest(
    partial: Path,
    digest: hashlib._Hash | None,
    chunk_size: int,
    *,
    downloaded: int,
    prefix_digest: hashlib._Hash,
    expected_prefix: str | None,
) -> None:
    """一次读盘补算内容哈希、验证检查点前缀，并截断未确认尾部。"""
    remaining = downloaded
    with open(partial, 'rb') as existing:
        while remaining:
            chunk = existing.read(min(chunk_size, remaining))
            if not chunk:
                raise ValueError('检查点超过实际碎片内容')
            if digest is not None:
                digest.update(chunk)
            prefix_digest.update(chunk)
            remaining -= len(chunk)
    if expected_prefix is None or prefix_digest.hexdigest() != expected_prefix:
        raise ValueError('碎片前缀与检查点不匹配')
    with open(partial, 'r+b') as existing:
        existing.truncate(downloaded)


def _save_checkpoint(
    partial: Path,
    output: IO[bytes],
    state: ResumeState,
    downloaded: int,
    prefix_digest: hashlib._Hash,
) -> ResumeState:
    """先同步碎片，再原子发布对应检查点，保留上一份状态直到替换成功。"""
    output.flush()
    os.fsync(output.fileno())
    checkpoint = replace(state, downloaded_bytes=downloaded, prefix_sha256=prefix_digest.hexdigest())
    write_resume_state(partial, checkpoint)
    return checkpoint


def _check_content_range(response: httpx.Response, expected_start: int, size: int, path: str) -> int:
    """校验 206 与当前偏移一致，返回包含在响应中的最后一个字节下标。

    服务端可以合法缩短结束位置，调用方随后从 end+1 继续请求；总大小不同、
    start>end 或区间越过文件末尾仍属于不可信响应。
    """
    match = _CONTENT_RANGE_RE.fullmatch(response.headers.get('Content-Range', ''))
    if match is None:
        raise DownloadSizeMismatch('续传响应范围与本地碎片不一致', path=path)

    start, end, total = (int(value) for value in match.groups())
    # 空文件本来就不应返回 206；start > end 同样在这里被明确拒绝。
    if start != expected_start or total != size or start > end or end >= size:
        raise DownloadSizeMismatch('续传响应范围与本地碎片不一致', path=path)
    return end


def _check_response_validators(response: httpx.Response, state: ResumeState, path: str) -> None:
    """206 必须与续传初始校验器一致；强 ETag 优先于 Last-Modified。"""
    _check_response_etag(response, state.etag, path)
    if (not state.etag or state.etag.startswith('W/')) and state.last_modified is not None:
        if response.headers.get('Last-Modified') != state.last_modified:
            raise DownloadSizeMismatch('续传响应内容版本与本地碎片不一致', path=path)


def _check_response_etag(response: httpx.Response, previous: str | None, path: str) -> None:
    """强 ETag 存在时，206 必须明确返回同一个内容版本。

    缺失响应 ETag 也视为不一致：此时无法证明服务端没有把其他版本的区间
    拼到旧碎片后面。弱 ETag 不参与 If-Range，因此这里没有可比较的强校验器。
    """
    if previous is None or previous.startswith('W/'):
        return
    if response.headers.get('ETag') != previous:
        raise DownloadSizeMismatch('续传响应内容版本与本地碎片不一致', path=path)


def _check_response_headers(response: httpx.Response, expected_bytes: int, path: str) -> None:
    """校验最终数据响应是否仍表示未经转换的剩余文件字节。

    Content-Length 可以因 chunked 传输而省略，但一旦提供就必须等于本次
    待接收字节数。httpx 会解码压缩内容，而非 identity 编码会让 Range 偏移、
    Git blob 哈希和 LFS OID 的字节语义失去依据，因此在写盘前直接拒绝。
    """
    if is_html_media_type(response.headers.get('Content-Type', '')):
        raise DownloadSizeMismatch('下载响应是 HTML 而不是文件内容', path=path)
    encoding = response.headers.get('Content-Encoding')
    if encoding is not None and encoding.strip().lower() != 'identity':
        raise DownloadSizeMismatch('下载响应长度或编码与预期不一致', path=path)

    raw_length = response.headers.get('Content-Length')
    if raw_length is None:
        return
    length = raw_length.strip()
    # 只接受 ASCII 十进制非负整数；负数、指数、逗号和其他文本均不合法。
    if re.fullmatch(r'[0-9]+', length) is None or int(length) != expected_bytes:
        raise DownloadSizeMismatch('下载响应长度或编码与预期不一致', path=path)


async def _finalize_completed_partial(
    partial: Path,
    destination: Path,
    downloaded: int,
    size: int,
    digest: hashlib._Hash | None,
    oid: str | None,
    path: str,
    *,
    git_sha: str | None = None,
    replace_retry_timeout: float = 0.0,
) -> None:
    """416：本地碎片已完整，只做校验和原子替换，零字节下载。"""
    if downloaded != size:
        raise DownloadSizeMismatch('续传碎片大小与期望不符', path=path)
    _verify_content_digest(digest, oid, git_sha, path)
    await replace_downloaded_async(partial, destination, retry_timeout=replace_retry_timeout)
    clear_resume_state(partial)


def _next_hop(
    response: httpx.Response,
    hop: int,
    url: str,
    path: str,
    lfs_user_agent: str,
    headers: dict[str, str],
    max_redirect_hops: int = MAX_REDIRECT_HOPS,
) -> tuple[str, dict[str, str]]:
    """解析下一跳 LFS 重定向（Location），必要时收窄凭据头；返回 (url, headers)。

    凭据收窄原则：仅当目标与来源不同源（scheme/host/port）时替换为
    ``Accept-Encoding: identity + LFS UA`` 最小头；同源时保留原
    headers（签名 URL 与 action header 自带授权，SDK 不主动外发 Gitea Token）。
    Range/If-Range 续传头两种情况下都保留——跨源时 etag 可能失效，
    服务端回 200 即可，由调用方截断重写兜底。
    """
    location = response.headers.get('Location')
    if not location or hop == max_redirect_hops:
        raise LfsDownloadError('Git LFS 重定向链无效', path=path, retryable=False)
    target = http_url(urljoin(url, location), path)
    if urlsplit(url).scheme == 'https' and urlsplit(target).scheme != 'https':
        raise LfsDownloadError('Git LFS 下载不允许降级为 HTTP', path=path, retryable=False)
    range_headers = {k: v for k, v in headers.items() if k.lower() in ('range', 'if-range')}
    if origin(url) != origin(target):
        return target, {'Accept-Encoding': 'identity', 'User-Agent': lfs_user_agent, **range_headers}
    return target, headers


def _check_status(response: httpx.Response, path: str, lfs: bool) -> None:
    """非 200 状态映射为相应业务异常；401/403 保留专门类型便于界面提示。

    其余状态以真实 status_code 携带在异常上，供 with_retry 分类（429/5xx
    重试、其余 4xx 立即上抛）；429 时把 Retry-After 秒数挂到异常属性，
    优先于指数退避。
    """
    if response.status_code == 401:
        raise RepositoryAuthenticationError(path=path)
    if response.status_code == 403:
        raise RepositoryPermissionDenied(path=path)
    if response.status_code != 200:
        if lfs:
            error: DownloadError | LfsDownloadError = LfsDownloadError(
                '文件下载失败', path=path, status_code=response.status_code
            )
        else:
            error = DownloadError('文件下载失败', path=path, status_code=response.status_code)
        retry_after = _parse_retry_after(response.headers.get('Retry-After'))
        if retry_after is not None:
            error.retry_after = retry_after
        raise error


def _parse_retry_after(value: str | None) -> float | None:
    return parse_retry_after(value)
