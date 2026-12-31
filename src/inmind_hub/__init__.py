"""inmind_hub：面向 InMind 平台的数据集上传/下载 SDK。

包级提供函数式 API 与复用配置的 Client；下载按分支选择快照，上传默认使用
mode='commit'，调用方需注意上传清单代表完整文件树；overlay、orphan 按需显式选择。
"""

from .aio import download_async, upload_async, upload_directory_async
from .api import download, upload, upload_directory
from .async_client import AsyncClient
from .builders import DownloadBuilder, UploadBuilder
from .client import Client
from .committer import GitattributesPolicy
from .config import HubConfig, RemoteVerifyLevel, SingleFileDownloadMode
from .downloader import DownloadedFile, DownloadResult
from .errors import (
    BranchNotFound,
    CommitNotFound,
    DownloadError,
    DownloadLockTimeout,
    InmindExportResultUnknown,
    InmindHubError,
    InmindHubRetryExhausted,
    LfsUploadError,
    PublishResultUnknown,
    RemoteVerificationError,
    RepositoryAuthenticationError,
    RepositoryError,
    RepositoryFileNotFound,
    RepositoryNotFound,
    RepositoryPermissionDenied,
)
from .progress import TransferHandle
from .providers import GiteaBackend, HubBackend
from .repo_url import parse_repo_url
from .requests import DownloadRequest, UploadMode, UploadRequest
from .results import FileFailure
from .uploader import UploadOutcome

__all__ = [
    'AsyncClient',
    'BranchNotFound',
    'Client',
    'CommitNotFound',
    'DownloadBuilder',
    'DownloadRequest',
    'DownloadResult',
    'DownloadedFile',
    'DownloadError',
    'DownloadLockTimeout',
    'GitattributesPolicy',
    'GiteaBackend',
    'HubBackend',
    'HubConfig',
    'InmindExportResultUnknown',
    'InmindHubError',
    'InmindHubRetryExhausted',
    'FileFailure',
    'LfsUploadError',
    'PublishResultUnknown',
    'RemoteVerificationError',
    'RemoteVerifyLevel',
    'RepositoryAuthenticationError',
    'RepositoryError',
    'RepositoryFileNotFound',
    'RepositoryNotFound',
    'RepositoryPermissionDenied',
    'SingleFileDownloadMode',
    'TransferHandle',
    'UploadBuilder',
    'UploadMode',
    'UploadOutcome',
    'UploadRequest',
    'download',
    'download_async',
    'parse_repo_url',
    'upload',
    'upload_async',
    'upload_directory',
    'upload_directory_async',
]
