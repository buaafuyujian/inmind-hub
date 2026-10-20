"""单文件传输：把一个字节流 chunk 写到磁盘，在边界处校验凭据与格式。

路径即落盘位置唯一且"编号为交付"的地方；交接对象：

- 先写 ``<目标><part_suffix>``（默认 ``.part``），全部校验通过后才原子替换
  为正式文件；
  普通失败（断网/取消/超时）保留 .part + sidecar 供断点续传（C11），
  只有 size/hash 校验失败（真损坏）才删除碎片全量重下；
- REST raw 禁止重定向（Gitea raw 端点不发跳转，跳转变为异常）；
  LFS 实体允许跳转，重定向时校验目标 URL（禁止 MAX_REDIRECT_HOPS 层以上）
- 跨源时只携带"最小"凭据：跨源时替换为 ``Accept-Encoding: identity + LFS UA``
  最小头（签名 URL 与 action header 自带授权，SDK 不主动外发 Gitea Token），
  Range/If-Range 续传头一并保留
- HTTPS 来源禁止降级为 HTTP（防 sslstrip 式降级）
- 每次请求清空客户端 cookie jar，防存储侧 Cookie 跨文件/目录传播
- 正式读取时声明 size 为上界；超过即断并视为失败；已知 oid 时逐 chunk 校验 SHA-256
- 异常统一映射为业务异常（``from None``），原始 httpx 异常不携带原始
  请求（含签名 URL、Authorization 头等敏感信息）

断点续传（C11）：

- sidecar ``<目标>.part.meta`` 记录 url/size/etag/lfs，任一不匹配视为
  残留垃圾，删除后全量重下；
- 续传发 ``Range: bytes=<已有>-``（有 etag 时附 ``If-Range``），
  206 追加写、200 截断重写（内容已变或服务端忽略 Range）、416 直接校验收尾；
- 进度只上报新增字节，续传不重报已有部分。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from ..errors import (
    GiteaAuthenticationError,
    GiteaDownloadError,
    GiteaDownloadSizeMismatch,
    GiteaLfsDownloadError,
    GiteaLfsHashMismatch,
    GiteaPermissionDenied,
)
from .resume import (
    ResumeState,
    clear_resume_state,
    read_resume_state,
    write_resume_state,
)
from .rules import MAX_REDIRECT_HOPS, REDIRECT_STATUSES, http_url, origin

# Content-Range 首段校验：bytes <start>-<end>/<total|*>
_CONTENT_RANGE_RE = re.compile(r'bytes (\d+)-\d+/(?:\d+|\*)')


async def stream_file_to_disk(
    client: httpx.AsyncClient,
    url: str,
    destination: Path,
    *,
    path: str,
    size: int,
    headers: dict[str, str],
    oid: str | None = None,
    lfs: bool = False,
    lfs_user_agent: str,
    chunk_size: int,
    on_bytes: Callable[[int], None] | None = None,
    part_suffix: str = '.part',
) -> None:
    """从 ``url`` 流式写盘到 ``destination``，全部校验通过后才原子替换。

    参数
    ----
    client:
        复用的 httpx 异步客户端；cookie jar 会被每次请求清空，防传播
    destination:
        正式文件路径；写入期间使用同目录 ``.part`` 后缀临时文件
    path:
        仓库内路径；仅用于错误消息，不做任何 URL/文件拼接
    size:
        内容的精确字节数；超额或不足都视为失败
    headers:
        首跳请求头；LFS 重定向到跨源时会被替换为最小头
    oid:
        内容的 SHA-256（LFS 对象）；给定时逐 chunk 校验；普通文件为 None
    lfs:
        True 表示 LFS 实体下载（允许重定向）；False 表示 REST raw 下载，禁止重定向
    lfs_user_agent:
        LFS 跨源统一使用的 User-Agent（git-lfs 伪装，供存储侧识别）
    chunk_size:
        流式读取的内存字节上限
    on_bytes:
        每收到一个非空 chunk 时同步调用，参数为字节数；仅上报续传新增部分
    part_suffix:
        碎片临时文件后缀；LFS 实体用 ``.lfs.part``，与 raw/pointer 阶段的
        ``.part`` 隔离——否则续传重下 pointer 时会按"残留垃圾"清掉已保留的
        实体碎片（真实仓库 e2e 发现的 bug）
    """
    partial = destination.with_suffix(part_suffix)
    original_url = url
    state, downloaded = _prepare_resume(partial, url, size, lfs)
    digest = hashlib.sha256() if oid else None
    if digest is not None and downloaded:
        # 续传：把已有字节补喂给校验器，收尾时整体比对 oid
        _seed_digest(partial, digest, chunk_size)
    request_headers = dict(headers)
    if state is not None:
        request_headers['Range'] = f'bytes={downloaded}-'
        if state.etag:
            request_headers['If-Range'] = state.etag

    for hop in range(MAX_REDIRECT_HOPS + 1):
        try:
            async with client.stream('GET', url, headers=request_headers) as response:
                if lfs and response.status_code in REDIRECT_STATUSES:
                    url, request_headers = _next_hop(response, hop, url, path, lfs_user_agent, request_headers)
                    continue
                if state is not None and response.status_code == 416:
                    # Range 不可满足：本地碎片应已完整，只做校验 + 原子替换
                    _finalize_completed_partial(partial, destination, downloaded, size, digest, oid, path)
                    return
                if state is not None and response.status_code == 206:
                    _check_content_range(response, downloaded, path)
                    mode = 'ab'
                else:
                    # 200：If-Range 失效（内容已变）或服务端忽略 Range，
                    # 截断全量重写；校验状态与非续传路径完全对齐
                    state = None
                    downloaded = 0
                    request_headers = dict(headers)
                    _check_status(response, path, lfs)
                    # 尽早落 sidecar：即使随后立刻中断，下次也能从断点续传
                    write_resume_state(
                        partial,
                        ResumeState(
                            url=original_url,
                            size=size,
                            etag=response.headers.get('ETag'),
                            lfs=lfs,
                        ),
                    )
                    mode = 'wb'
                with open(partial, mode) as output:
                    async for chunk in response.aiter_bytes(chunk_size):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        # 上游返回超出声明大小时立即停止；写盘内容仍可信（校验不通过会删）
                        if downloaded > size:
                            raise GiteaDownloadSizeMismatch('下载文件大小不匹配', path=path)
                        output.write(chunk)
                        if on_bytes is not None:
                            on_bytes(len(chunk))
                        if digest is not None:
                            digest.update(chunk)
                if downloaded != size:
                    raise GiteaDownloadSizeMismatch('下载文件大小不匹配', path=path)
                if digest is not None and digest.hexdigest() != oid:
                    raise GiteaLfsHashMismatch('Git LFS 文件 SHA-256 校验失败', path=path)
                # 文件句柄先关闭再替换（兼容 Windows，删除占用文件时才可成功替换）
                partial.replace(destination)
                clear_resume_state(partial)
                return
        except (GiteaDownloadSizeMismatch, GiteaLfsHashMismatch):
            # 内容损坏（大小/哈希/续传范围不符）：碎片不可信，删除后下次全量重下
            partial.unlink(missing_ok=True)
            clear_resume_state(partial)
            raise
        except httpx.HTTPError:
            # 原始异常不携带签名 URL 与凭据头，统一映射（也不携带原始异常链）
            raise GiteaDownloadError('文件下载连接失败或超时', path=path) from None
        finally:
            # 存储侧 Cookie 也可能随文件响应传播
            client.cookies.clear()
    # MAX_REDIRECT_HOPS 层以上的重定向在 _next_hop 内抛出，走不到这里


def _prepare_resume(partial: Path, url: str, size: int, lfs: bool) -> tuple[ResumeState | None, int]:
    """决定续传起点；残留垃圾（不同源/超大小/无 sidecar）清空后从 0 开始。"""
    state = read_resume_state(partial)
    have = partial.stat().st_size if state is not None else 0
    garbage = (
        state is None  # 无 sidecar 的孤儿碎片
        or not state.compatible_with(url, size, lfs)
        or have > size  # 碎片比期望还大，只可能是残留
    )
    if garbage:
        partial.unlink(missing_ok=True)
        clear_resume_state(partial)
        return None, 0
    return state, have


def _seed_digest(partial: Path, digest: hashlib._Hash, chunk_size: int) -> None:
    """续传时把已有碎片字节补喂给 SHA-256 校验器。"""
    with open(partial, 'rb') as existing:
        while True:
            chunk = existing.read(chunk_size)
            if not chunk:
                return
            digest.update(chunk)


def _check_content_range(response: httpx.Response, expected_start: int, path: str) -> None:
    """206 响应的续传起点必须与本地碎片大小一致，否则视为损坏。"""
    match = _CONTENT_RANGE_RE.match(response.headers.get('Content-Range', ''))
    if not match or int(match.group(1)) != expected_start:
        raise GiteaDownloadSizeMismatch('续传响应范围与本地碎片不一致', path=path)


def _finalize_completed_partial(
    partial: Path,
    destination: Path,
    downloaded: int,
    size: int,
    digest: hashlib._Hash | None,
    oid: str | None,
    path: str,
) -> None:
    """416：本地碎片已完整，只做校验和原子替换，零字节下载。"""
    if downloaded != size:
        raise GiteaDownloadSizeMismatch('续传碎片大小与期望不符', path=path)
    if digest is not None and digest.hexdigest() != oid:
        raise GiteaLfsHashMismatch('Git LFS 文件 SHA-256 校验失败', path=path)
    partial.replace(destination)
    clear_resume_state(partial)


def _next_hop(
    response: httpx.Response,
    hop: int,
    url: str,
    path: str,
    lfs_user_agent: str,
    headers: dict[str, str],
) -> tuple[str, dict[str, str]]:
    """解析下一跳 LFS 重定向（Location），必要时收窄凭据头；返回 (url, headers)。

    凭据收窄原则：仅当目标与来源不同源（scheme/host/port）时替换为
    ``Accept-Encoding: identity + LFS UA`` 最小头；同源时保留原
    headers（签名 URL 与 action header 自带授权，SDK 不主动外发 Gitea Token）。
    Range/If-Range 续传头两种情况下都保留——跨源时 etag 可能失效，
    服务端回 200 即可，由调用方截断重写兜底。
    """
    location = response.headers.get('Location')
    if not location or hop == MAX_REDIRECT_HOPS:
        raise GiteaLfsDownloadError('Git LFS 重定向链无效', path=path)
    target = http_url(urljoin(url, location), path)
    if urlsplit(url).scheme == 'https' and urlsplit(target).scheme != 'https':
        raise GiteaLfsDownloadError('Git LFS 下载不允许降级为 HTTP', path=path)
    range_headers = {k: v for k, v in headers.items() if k.lower() in ('range', 'if-range')}
    if origin(url) != origin(target):
        return target, {'Accept-Encoding': 'identity', 'User-Agent': lfs_user_agent, **range_headers}
    return target, headers


def _check_status(response: httpx.Response, path: str, lfs: bool) -> None:
    """非 200 状态映射为相应业务异常；401/403 保留专门类型便于界面提示"""
    if response.status_code == 401:
        raise GiteaAuthenticationError(path=path)
    if response.status_code == 403:
        raise GiteaPermissionDenied(path=path)
    if response.status_code != 200:
        if lfs:
            raise GiteaLfsDownloadError('文件下载失败', path=path)
        raise GiteaDownloadError('文件下载失败', path=path)
