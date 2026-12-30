"""单对象传输（上传方向）：PUT 实体到对象存储 + verify 二次确认。

与下载侧 ``downloader/transfer.py`` 对位，是上传链路中唯一与对象存储直接
打交道的地方。核心不变量：

- S1 禁跳 action 重定向：不盲目把敏感头转发到新地址，也不让 PUT 被改写成
  GET（客户端 follow_redirects=False，3xx 落入成功码白名单外即失败）；
- S4 响应按成功码白名单 + text/html 拒绝（Gitea 错误页可能伪装成 200/201）：
  PUT 接受 (200, 201, 202, 204)，verify 只接受 200（允许空响应）；
- S5 网络异常统一映射且 ``from None``：原始 httpx 异常可能携带完整请求
  （含签名 URL、Authorization 头），不能外泄；
- 实体按 chunk 流式发送并显式 Content-Length（对象存储要求）；文件读取
  通过工作线程执行，避免阻塞事件循环；同时计算实际交给传输层的内容哈希，
  防止扫描后源文件变化导致 pointer 与实体不一致；
- Cookie 每个 action 结束清空：Batch 的 Cookie 不传入对象存储，对象存储
  下发的 Cookie 不跨对象传播。

进度与异常映射的关系：本模块只负责"把字节发出去 + 映射网络异常"，
``on_bytes`` 逐 chunk 上报由编排层接线，进度事件的 start/done/failed
生命周期由 core 维护，与下载侧一致。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx

from .._http_rules import is_html_media_type
from ..errors import (
    LfsUploadError,
    LfsVerifyError,
    PublishTimeout,
)
from ..retry import parse_retry_after

# PUT 成功码白名单（git-lfs basic transfer 规定）；verify 只接受 200。
_PUT_OK = (200, 201, 202, 204)


def _action_error(
    error_type: type[LfsUploadError] | type[LfsVerifyError],
    message: str,
    response: httpx.Response,
    *,
    path: str,
) -> LfsUploadError | LfsVerifyError:
    """按既有类别构造失败异常，并挂载可用的 Retry-After。"""
    error = error_type(message, path=path, status_code=response.status_code)
    retry_after = parse_retry_after(response.headers.get('Retry-After'))
    if retry_after is not None:
        error.retry_after = retry_after
    return error


async def put_entity(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    local_path: Path,
    size: int,
    oid: str | None = None,
    path: str,
    chunk_size: int,
    on_bytes: Callable[[int], None] | None = None,
) -> int:
    """PUT 实体到对象存储；全部校验通过才返回，返回值为发送字节数。

    参数
    ----
    client:
        共享的 httpx 异步客户端（cookie jar 会被本函数按 action 清空）。
    url / headers:
        已由 ``rules.decide_action`` 校验并决定好凭证的地址与请求头。
    local_path / size:
        本地实体文件与扫描阶段的精确字节数；Content-Length 显式取 size。
    oid:
        扫描阶段计算的 SHA-256。提供时同时校验实际交给 HTTP 传输层的内容；
        这里证明的是请求体未被本地改写，不替代服务端的接收确认。
    path:
        仓库相对路径，仅用于错误归属。
    on_bytes:
        每读出一个非空 chunk 时同步调用（参数为字节数），用于进度上报；
        不携带 URL、请求头或凭证。
    """
    request_headers = {**headers, 'content-length': str(size)}
    response: httpx.Response | None = None
    sent = 0
    digest = hashlib.sha256() if oid is not None else None

    def track_bytes(count: int) -> None:
        nonlocal sent
        sent += count
        if on_bytes is not None:
            on_bytes(count)

    try:
        # S1：客户端 follow_redirects=False；3xx 落白名单外即失败。
        response = await client.put(
            url,
            headers=request_headers,
            content=_file_chunks(local_path, chunk_size, track_bytes, digest=digest),
        )
        # S4：成功码白名单 + text/html 拒绝（错误页可能伪装 200）。
        if response.status_code not in _PUT_OK or is_html_media_type(response.headers.get('Content-Type', '')):
            # 携带真实状态码：4xx/3xx 不烧重试预算立即上抛（C15 重试分类依据）。
            raise _action_error(LfsUploadError, 'Git LFS 实体上传失败', response, path=path)
        # 即使服务端返回成功，也不能让扫描后的本地改写悄悄进入发布流程。
        # 对象存储可能已留下孤立对象，但后续 verify 和 Git 提交必须在这里停止。
        if sent != size or (digest is not None and digest.hexdigest() != oid):
            raise LfsUploadError('本地文件在扫描后发生变化，已停止发布', path=path, retryable=False)
    except httpx.TimeoutException:
        timeout_error = PublishTimeout('Git LFS 实体上传超时，尚未发布分支')
        timeout_error._transport_outcome_unknown = True
        raise timeout_error from None
    except httpx.HTTPError:
        # S5：原始异常可能携带签名 URL / 凭证头，统一映射且不携带原文。
        transport_error = LfsUploadError('Git LFS 实体上传失败', path=path)
        transport_error._transport_outcome_unknown = True
        raise transport_error from None
    finally:
        if response is not None:
            await response.aclose()
        client.cookies.clear()  # S2：每个 action 结束清 Cookie
    return sent


async def verify_object(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    *,
    oid: str,
    size: int,
    path: str,
) -> None:
    """verify：POST {oid, size} 二次确认，仅 200 算成功（允许空响应）。

    部分对象存储要求上传后显式确认实体已就位；Gitea 不一定返回 verify
    action，没有就不调用（编排层决定）。成功无需进度事件——done 已由
    PUT 阶段发出。
    """
    response: httpx.Response | None = None
    try:
        response = await client.post(url, headers=headers, json={'oid': oid, 'size': size})
        if response.status_code != 200 or is_html_media_type(response.headers.get('Content-Type', '')):
            # 携带真实状态码：4xx/3xx 不烧重试预算立即上抛（C15 重试分类依据）。
            raise _action_error(LfsVerifyError, 'Git LFS 实体验证失败', response, path=path)
    except httpx.TimeoutException:
        raise PublishTimeout('Git LFS 实体校验超时，尚未发布分支') from None
    except httpx.HTTPError:
        raise LfsVerifyError('Git LFS 实体验证失败', path=path) from None
    finally:
        if response is not None:
            await response.aclose()
        client.cookies.clear()  # S2：每个 action 结束清 Cookie


async def _file_chunks(
    path: Path,
    chunk_size: int,
    on_bytes: Callable[[int], None] | None,
    *,
    digest: hashlib._Hash | None = None,
) -> AsyncIterator[bytes]:
    """按块读取文件用于上传；读取在工作线程执行，回调和哈希更新在事件循环执行。"""
    # open/close 由上下文管理器统一负责，避免取消发生在工作线程 open 期间时泄漏句柄。
    with path.open('rb') as stream:
        while chunk := await asyncio.to_thread(stream.read, chunk_size):
            # 哈希覆盖实际交给 httpx 的每一个 chunk，而不是上传后重新读原路径。
            if digest is not None:
                digest.update(chunk)
            if on_bytes is not None:
                on_bytes(len(chunk))
            yield chunk
