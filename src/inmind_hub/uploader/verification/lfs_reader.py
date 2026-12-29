"""FULL 专用：重新取回唯一 LFS OID 到临时位置并校验，不复用共享缓存。"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Protocol

from ...config import DEFAULT_CHUNK_SIZE, DEFAULT_LFS_USER_AGENT, HubConfig
from ...downloader.batch import LfsBatchRequester
from ...downloader.rules import MAX_REDIRECT_HOPS
from ...downloader.transfer import stream_file_to_disk
from ...errors import LfsDownloadError
from ...http import create_async_client
from ...retry import RetryPolicy


class LfsEndpointProvider(Protocol):
    def lfs_batch_url(self, repo: str) -> str: ...

    def lfs_auth_headers(self) -> dict[str, str]: ...


class LfsEntityChecker:
    """实现 LfsObjectProvider.verify_lfs_object；依赖后端只提供标准 LFS 端点/认证。"""

    def __init__(self, config: HubConfig, provider: LfsEndpointProvider):
        self._config = config
        self._provider = provider

    async def verify_lfs_object(self, repo: str, oid: str, size: int) -> None:
        config = self._config
        policy = RetryPolicy.from_config(config)
        user_agent = config.lfs_user_agent or DEFAULT_LFS_USER_AGENT
        client = create_async_client(config)
        try:
            requester = LfsBatchRequester(
                client,
                token=config.token,
                lfs_user_agent=user_agent,
                url=self._provider.lfs_batch_url(repo),
                auth_headers=self._provider.lfs_auth_headers(),
                retry=policy,
            )
            href, headers = await requester.request_download_action({'oid': oid, 'size': size}, path=oid)
            follow = True if config.lfs_follow_redirects is None else config.lfs_follow_redirects
            try:
                with tempfile.TemporaryDirectory(prefix='inmind-hub-verify-', ignore_cleanup_errors=True) as tmp:
                    await stream_file_to_disk(
                        client,
                        href,
                        Path(tmp) / 'object.lfs',
                        path=oid,
                        size=size,
                        headers=headers,
                        oid=oid,
                        lfs=True,
                        lfs_user_agent=user_agent,
                        chunk_size=config.chunk_size or DEFAULT_CHUNK_SIZE,
                        retry=policy,
                        follow_lfs_redirects=follow,
                        max_redirect_hops=config.max_redirect_hops or MAX_REDIRECT_HOPS,
                    )
            except OSError:
                raise LfsDownloadError('Git LFS 对象下载失败', path=oid) from None
        finally:
            await client.aclose()
