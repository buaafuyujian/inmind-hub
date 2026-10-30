"""inmind_hub：面向 InMind 平台的数据集上传/下载 SDK。

包级提供函数式 API 与复用配置的 Client；下载按分支选择快照，上传必须显式
声明 mode='replace'，避免误把完整文件树替换当成增量上传。
"""

from .aio import download_async, upload_async, upload_directory_async
from .api import download, upload, upload_directory
from .client import Client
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
    'Client',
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
    'upload_directory',
    'upload_directory_async',
]
