"""单文件传输：把一个字节流逐 chunk 落到磁盘，期间处理重定向与凭证传播。

这是下载链路中唯一与"逐跳网络行为"打交道的地方。核心不变量：

- 先写 ``<目标>.part``，全部校验通过后才原子替换为正式文件；
  任何失败路径都只剩（或不剩）.part 残片，绝不留看似完整的损坏文件。
- REST raw 下载禁止跟随重定向（Gitea raw 端点不该跳转，跳转即视为异常）；
  LFS 实体下载允许跳转，但逐跳重新校验目标 URL（最多 MAX_REDIRECT_HOPS 跳）。
- 每跳之间只允许"收窄"凭证：跨源时丢弃 action 给的全部自定义头，只保留
  Accept-Encoding: identity 与 LFS User-Agent，避免 Gitea Token 或签名串
  被泄漏到对象存储等第三方主机。
- HTTPS 来源不允许降级为 HTTP（阻断 sslstrip 式降级）。
- 每跳结束清空客户端 cookie jar：对象存储下发的 Cookie 不得跨跳/跨文件传播。
- 流式读取时以声明 size 为上界，超过即截断报错（防御无穷响应），
  结束时字节数不符即失败；声明了 oid 时逐 chunk 校验 SHA-256。
- 网络层异常统一映射为业务异常且 ``from None``：原始 httpx 异常可能携带
  完整请求（含签名 URL、Authorization 头），不能外泄。
"""

from __future__ import annotations

import hashlib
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
from .rules import MAX_REDIRECT_HOPS, REDIRECT_STATUSES, http_url, origin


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
) -> None:
    """把 ``url`` 的字节流写入 ``destination``，全部完整性校验通过后才返回。

    参数
    ----
    client:
        共享的 httpx 异步客户端（cookie jar 会被本函数按跳清空）。
    destination:
        正式文件路径；写入期间使用同目录 ``.part`` 后缀的临时文件。
    path:
        仓库相对路径，仅用于错误归属，不参与任何 URL/文件拼接。
    size:
        期望的精确字节数；下载超过或不足都视为失败。
    headers:
        首跳请求头。LFS 重定向跨源时会被替换为最小头集合。
    oid:
        声明的 SHA-256（LFS 对象）。传入时逐 chunk 校验；普通文件传 None。
    lfs:
        True 表示 LFS 实体下载（允许重定向）；False 表示 REST raw 下载（禁止）。
    lfs_user_agent:
        LFS 请求统一使用的 User-Agent（git-lfs 伪装，对象存储按此识别）。
    chunk_size:
        流式读取的块大小（字节）。
    on_bytes:
        每收到一个非空 chunk 时同步调用（参数为字节数），用于进度上报；
        在事件循环线程上执行，不得阻塞。不携带 URL、请求头或凭证。
    """
    partial = destination.with_suffix('.part')
    digest = hashlib.sha256() if oid else None
    downloaded = 0
    try:
        # REST 下载禁止跳转；LFS action 可跳转，逐跳验证并控制凭证传播。
        # 循环变量即"当前跳"的 url/headers，重定向时整体替换。
        for hop in range(MAX_REDIRECT_HOPS + 1):
            try:
                async with client.stream('GET', url, headers=headers) as response:
                    if lfs and response.status_code in REDIRECT_STATUSES:
                        url, headers = _next_hop(response, hop, url, path, lfs_user_agent, headers)
                        continue
                    _check_status(response, path, lfs)
                    with open(partial, 'wb') as output:
                        async for chunk in response.aiter_bytes(chunk_size):
                            if not chunk:
                                continue
                            downloaded += len(chunk)
                            # 超过声明长度立即停止，避免无穷响应；这是完整性校验，不是额外配额。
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
                    # 文件句柄先关闭再替换，兼容 Windows；下载结果此时才可供后续解析。
                    partial.replace(destination)
                    return
            except httpx.HTTPError:
                # 原始异常可能携带签名 URL 或凭证头，统一映射且不携带原文。
                raise GiteaDownloadError('文件下载连接失败或超时', path=path) from None
            finally:
                # 对象存储的 Cookie 也不能跨文件或重定向传播。
                client.cookies.clear()
    finally:
        partial.unlink(missing_ok=True)


def _next_hop(
    response: httpx.Response,
    hop: int,
    url: str,
    path: str,
    lfs_user_agent: str,
    headers: dict[str, str],
) -> tuple[str, dict[str, str]]:
    """处理一跳 LFS 重定向：校验 Location、必要时收窄凭证，返回下一跳 (url, headers)。

    凭证收窄规则：仅当本跳与下一跳同源（scheme/host/port）时保留 action 头；
    跨源时重置为 ``Accept-Encoding: identity + LFS UA`` 的最小集合——
    签名 URL 或 action header 自己负责对象授权，SDK 绝不自动外带 Gitea Token。
    """
    location = response.headers.get('Location')
    if not location or hop == MAX_REDIRECT_HOPS:
        raise GiteaLfsDownloadError('Git LFS 下载重定向无效', path=path)
    target = http_url(urljoin(url, location), path)
    if urlsplit(url).scheme == 'https' and urlsplit(target).scheme != 'https':
        raise GiteaLfsDownloadError('Git LFS 下载不允许降级为 HTTP', path=path)
    if origin(url) != origin(target):
        return target, {'Accept-Encoding': 'identity', 'User-Agent': lfs_user_agent}
    return target, headers


def _check_status(response: httpx.Response, path: str, lfs: bool) -> None:
    """把非 200 状态映射为对应业务异常（401/403 单独区分以便调用方提示）。"""
    if response.status_code == 401:
        raise GiteaAuthenticationError(path=path)
    if response.status_code == 403:
        raise GiteaPermissionDenied(path=path)
    if response.status_code != 200:
        if lfs:
            raise GiteaLfsDownloadError('文件下载失败', path=path)
        raise GiteaDownloadError('文件下载失败', path=path)
