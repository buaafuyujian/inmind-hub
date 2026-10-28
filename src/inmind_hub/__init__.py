"""inmind_hub：面向 Gitea 的 datasets 上传/下载 SDK。

公开面（C16 冻结，只做加法演进）：包级入口在上传/下载两个方向各提供
同步 / 异步一对——

- 同步 ``upload`` / ``download``：asyncio.run 驱动，禁止在运行中的
  事件循环里调用（会抛 RuntimeError 引导改用异步入口）；
- 异步 ``upload_async`` / ``download_async``：供已有事件循环的调用方
  （Web 服务、notebook）使用。

每个入口支持位置参数或单个请求对象（``DownloadRequest`` /
``UploadRequest``，见 requests.py）两种等价调用形态。

更底层的构件（uploader.LfsUploader、downloader.Downloader、
uploader.upload_files、committer.DulwichCommitter 等）仍在各自子包
导出；包级不重复导出，避免公开面漂移。
"""

from .aio import download_async, upload_async
from .api import download, upload
from .committer import GitattributesPolicy
from .config import HubConfig
from .downloader import DownloadedFile
from .errors import (
    InmindExportResultUnknown,
    InmindHubError,
    InmindHubRetryExhausted,
    PublishResultUnknown,
    RepositoryError,
)
from .progress import TransferHandle
from .providers import GiteaBackend, HubBackend
from .requests import DownloadRequest, UploadRequest
from .uploader import UploadOutcome

__all__ = [
    'DownloadRequest',
    'DownloadedFile',
    'GitattributesPolicy',
    'GiteaBackend',
    'HubBackend',
    'HubConfig',
    'InmindExportResultUnknown',
    'InmindHubError',
    'InmindHubRetryExhausted',
    'PublishResultUnknown',
    'RepositoryError',
    'TransferHandle',
    'UploadOutcome',
    'UploadRequest',
    'download',
    'download_async',
    'upload',
    'upload_async',
]
