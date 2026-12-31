"""错误码体系。

平移 Label Studio ``data_import/inmind`` 与 ``data_export/inmind`` 的传输层错误码
（GITEA_* 及上传编排相关的 INMIND_*），并新增 INMIND_HUB_RETRY_EXHAUSTED。
异常类名以后端中立的仓库/传输语义为主，旧 Gitea 名称保留为兼容别名。

安全约束（与原实现一致）：异常只携带固定文案、错误码与仓库相对路径，
绝不携带下载 URL、token、Authorization 头等凭证；``str()`` / ``repr()`` /
``to_dict()`` 均不会泄露外部响应正文。

可重试约定（C12）：``retryable`` 是传输调度提示，None 表示由 status_code 推导
（429/5xx 可重试），False 为显式不可重试的永久性错误（大小/哈希校验失败、
响应格式错误、提交构造失败等）；该属性不参与 ``to_dict()`` 序列化。

未平移的代码（属于 Label Studio 业务层，留在调用方）：
- InMind 平台后端错误：INMIND_BACKEND_*、INVALID_INMIND_TOKEN、
  INMIND_SESSION_TOKEN_MISSING（backend_client.py 直连 InMind 平台而非 Gitea）。
- 导入导出业务错误：INMIND_IMPORT_*、INMIND_NO_IMPORTABLE_FILES、
  INMIND_EXPORT_INVALID_ARGUMENT、INMIND_EXPORT_NO_TASKS、
  INMIND_EXPORT_FORMAT_UNSUPPORTED、INMIND_EXPORT_CONVERSION_FAILED、
  INMIND_EXPORT_FAILED、INMIND_NO_TASKS、INMIND_DATASET_NOT_OWNED、
  INVALID_QUERY_PARAMETERS、INMIND_GIT_UNAVAILABLE（SDK 无 git 二进制）。
"""

from __future__ import annotations


class InmindHubError(Exception):
    """SDK 异常基类：带 code / message / status_code，可附带仓库相对 path。"""

    status_code = 502
    code = 'INMIND_HUB_ERROR'
    message = 'InMind Hub 操作失败'
    # None 表示"由 status_code 推导"；False 为显式不可重试（永久性错误）。
    retryable: bool | None = None
    # 传输层命中 429 Retry-After 时挂载的秒数（retry.py 据此优先于指数退避）。
    retry_after: float | None = None
    # 传输层内部标记：请求可能已到达服务端但没有确定 HTTP 结果，供上传编排决定是否重询 Batch。
    _transport_outcome_unknown: bool = False
    # 内部标记：协议/动作结构错误，容错上传仍须作为全局错误抛出，不得归属为单文件失败。
    _protocol_fatal: bool = False

    # 注意：首个位置参数是展示文案 message（与全部调用点一致），code 只能关键字传入。
    def __init__(
        self,
        message: str | None = None,
        code: str | None = None,
        *,
        path: str | None = None,
        status_code: int | None = None,
        retryable: bool | None = None,
    ):
        if code is not None:
            self.code = code
        if message is not None:
            self.message = message
        if status_code is not None:
            self.status_code = status_code
        if retryable is not None:
            self.retryable = retryable
        self.path = path
        super().__init__(self.message)

    def __str__(self) -> str:
        # 只输出固定文案，绝不携带外部响应正文或凭证
        return self.message

    def __repr__(self) -> str:
        # 调试友好：类名 + code + path，同样不含凭证
        return f'{type(self).__name__}(code={self.code!r}, path={self.path!r})'

    def to_dict(self) -> dict[str, object]:
        """跨 API 边界序列化：字段白名单，调用方不得自行拼接其他属性。"""
        return {
            'code': self.code,
            'message': self.message,
            'path': self.path,
            'status_code': self.status_code,
        }


class RepositoryError(InmindHubError):
    """Gitea 仓库访问与传输错误（gitea_client / downloader / lfs_client / git_client 平移）。"""

    status_code = 502
    code = 'GITEA_UNAVAILABLE'
    message = '仓库服务暂时不可用，请稍后重试'


class CredentialMissingError(RepositoryError):
    status_code = 401
    code = 'GITEA_CREDENTIAL_MISSING'
    message = '未绑定仓库账号或凭证不可用，请重新登录'


class RepositoryAuthenticationError(RepositoryError):
    status_code = 401
    code = 'GITEA_AUTHENTICATION_ERROR'
    message = '仓库凭证无效或已过期，请重新登录'


class RepositoryPermissionDenied(RepositoryError):
    status_code = 403
    code = 'GITEA_PERMISSION_DENIED'
    message = '当前用户没有仓库访问权限'


class RepositoryNotFound(RepositoryError):
    status_code = 404
    code = 'DATASET_REPOSITORY_NOT_FOUND'
    message = '仓库不存在或对当前用户不可见'


class BranchNotFound(RepositoryError):
    status_code = 404
    code = 'GITEA_BRANCH_NOT_FOUND'
    message = '所选分支不存在'


class CommitNotFound(RepositoryError):
    """完整提交格式合法，但目标仓库中不存在或不可见。"""

    status_code = 404
    code = 'INMIND_COMMIT_NOT_FOUND'
    message = '所选提交不存在'


class RepositoryFileNotFound(RepositoryError):
    status_code = 404
    code = 'GITEA_FILE_NOT_FOUND'
    message = '所选目录或文件不存在，请刷新后重试'


class RepositoryFileTypeMismatch(RepositoryError):
    status_code = 400
    code = 'GITEA_FILE_TYPE_MISMATCH'
    message = '所选路径的实际类型不匹配'


class InvalidProviderResponse(RepositoryError):
    retryable = False  # 响应格式错误是确定性故障，重试不会变好

    code = 'GITEA_INVALID_RESPONSE'
    message = 'Gitea 返回的仓库信息格式错误'


class RepositoryNotDirectory(RepositoryError):
    status_code = 400
    code = 'GITEA_NOT_DIRECTORY'
    message = '请求路径不是普通目录'


class DownloadError(RepositoryError):
    """下载连接失败或超时（downloader.py 平移）。"""

    code = 'GITEA_DOWNLOAD_ERROR'
    message = '文件下载连接失败或超时'


class DownloadLockTimeout(RepositoryError):
    """等待同目录下载锁超时；是否重试由调用方决定。"""

    status_code = 503
    code = 'INMIND_DOWNLOAD_LOCK_TIMEOUT'
    message = '等待下载目录锁超时，请稍后重试'


class DownloadSizeMismatch(RepositoryError):
    retryable = False  # 内容损坏是永久性错误，重试只会再失败

    code = 'GITEA_DOWNLOAD_SIZE_MISMATCH'
    message = '下载文件大小不匹配'


class DownloadHashMismatch(RepositoryError):
    retryable = False  # 内容损坏是永久性错误，重试只会再失败

    code = 'GITEA_DOWNLOAD_HASH_MISMATCH'
    message = '下载文件 Git 哈希校验失败'


class LfsBatchError(RepositoryError):
    code = 'GITEA_LFS_BATCH_ERROR'
    message = 'Git LFS 对象查询失败'


class LfsInvalidPointer(RepositoryError):
    retryable = False  # pointer 格式错误是确定性故障

    code = 'GITEA_LFS_INVALID_POINTER'
    message = 'Git LFS 指针格式无效或包含尚不支持的扩展'


class LfsInvalidResponse(RepositoryError):
    retryable = False  # 响应格式错误是确定性故障，重试不会变好

    code = 'GITEA_LFS_INVALID_RESPONSE'
    message = 'Git LFS 响应无效'


class LfsObjectError(RepositoryError):
    retryable = False  # 对象缺失/不可下载是确定性状态

    code = 'GITEA_LFS_OBJECT_ERROR'
    message = 'Git LFS 对象不存在或不可下载'


class LfsHashMismatch(RepositoryError):
    retryable = False  # 内容损坏是永久性错误，重试只会再失败

    code = 'GITEA_LFS_HASH_MISMATCH'
    message = 'Git LFS 文件 SHA-256 校验失败'


class LfsDownloadError(RepositoryError):
    code = 'GITEA_LFS_DOWNLOAD_ERROR'
    message = 'Git LFS 对象下载失败'


class LfsUploadError(RepositoryError):
    code = 'GITEA_LFS_UPLOAD_ERROR'
    message = 'Git LFS 对象上传失败'


class LfsVerifyError(RepositoryError):
    code = 'GITEA_LFS_VERIFY_ERROR'
    message = 'Git LFS 对象校验失败'


class DefaultBranchUnavailable(RepositoryError):
    """默认分支没有有效提交（git_client.py 平移）。"""

    status_code = 409
    code = 'GITEA_DEFAULT_BRANCH_UNAVAILABLE'
    message = '默认分支没有有效提交'


class DefaultBranchChanged(RepositoryError):
    status_code = 409
    code = 'GITEA_DEFAULT_BRANCH_CHANGED'
    message = '默认分支已变化，请重试'


class BranchChanged(RepositoryError):
    status_code = 409
    code = 'GITEA_BASE_BRANCH_CHANGED'
    message = '基础分支持续变化，请重试'


class PushRejected(RepositoryError):
    status_code = 502
    code = 'GITEA_PUSH_REJECTED'
    message = 'Git 服务拒绝更新目标分支'


class InmindDefaultBranchOverwriteForbidden(RepositoryError):
    status_code = 400
    code = 'INMIND_DEFAULT_BRANCH_OVERWRITE_FORBIDDEN'
    message = '不能将仓库默认分支作为上传目标'


class GitCommitFailed(RepositoryError):
    """提交生成 / 提交树校验失败（纯 Python 提交器共用）。"""

    retryable = False  # 本地提交构造错误，重试无意义

    code = 'INMIND_GIT_COMMIT_FAILED'
    message = 'Git 提交失败'


class RemoteVerificationError(RepositoryError):
    """候选提交已定位，但远端树与构树时的内容身份不一致。"""

    retryable = False
    code = 'INMIND_REMOTE_VERIFICATION_FAILED'
    message = '远端提交内容核验失败'


class PublishTimeout(RepositoryError):
    """传输请求超时且结果未知。错误码沿用语义，文案去除导出业务措辞。"""

    status_code = 504
    code = 'INMIND_EXPORT_TIMEOUT'
    message = '请求超时，发布结果未知'

    def __init__(
        self,
        *args,
        candidate_commit: str | None = None,
        expected_blobs: tuple[tuple[str, str], ...] = (),
        **kwargs,
    ):
        self.candidate_commit = candidate_commit
        # 内部恢复元数据；to_dict 白名单故意不包含整棵树。
        self.expected_blobs = expected_blobs
        super().__init__(*args, **kwargs)

    def to_dict(self) -> dict[str, object]:
        data = super().to_dict()
        data['candidate_commit'] = self.candidate_commit
        return data


class PublishResultUnknown(RepositoryError):
    """提交结果不确定：可能已成功，调用方凭 candidate_commit 核对。"""

    retryable = False  # 结果未知时盲目重试可能产生副作用

    code = 'INMIND_EXPORT_RESULT_UNKNOWN'
    message = '无法确认发布结果，请核对目标分支'

    def __init__(
        self,
        *args,
        candidate_commit: str | None = None,
        expected_blobs: tuple[tuple[str, str], ...] = (),
        **kwargs,
    ):
        self.candidate_commit = candidate_commit
        self.expected_blobs = expected_blobs
        super().__init__(*args, **kwargs)

    def to_dict(self) -> dict[str, object]:
        data = super().to_dict()
        data['candidate_commit'] = self.candidate_commit
        return data


class InmindHubRetryExhausted(InmindHubError):
    """重试次数耗尽：包装原始错误码并保留 path（02 文档新增）。"""

    code = 'INMIND_HUB_RETRY_EXHAUSTED'
    message = '传输重试次数已耗尽，请稍后重试'

    def __init__(
        self,
        *args,
        original_code: str | None = None,
        attempts: int | None = None,
        cause: InmindHubError | None = None,
        **kwargs,
    ):
        if cause is not None:
            original_code = original_code or getattr(cause, 'code', None)
            if 'path' not in kwargs or kwargs['path'] is None:
                kwargs['path'] = getattr(cause, 'path', None)
            if 'status_code' not in kwargs or kwargs['status_code'] is None:
                kwargs['status_code'] = getattr(cause, 'status_code', None)
        self.original_code = original_code
        self.attempts = attempts
        self.cause = cause
        super().__init__(*args, **kwargs)

    def to_dict(self) -> dict[str, object]:
        data = super().to_dict()
        data['original_code'] = self.original_code
        data['attempts'] = self.attempts
        return data


# 兼容旧导入路径与异常捕获；新代码应使用后端中立名称。
GiteaError = RepositoryError
GiteaCredentialMissing = CredentialMissingError
GiteaAuthenticationError = RepositoryAuthenticationError
GiteaPermissionDenied = RepositoryPermissionDenied
DatasetRepositoryNotFound = RepositoryNotFound
GiteaBranchNotFound = BranchNotFound
GiteaFileNotFound = RepositoryFileNotFound
GiteaFileTypeMismatch = RepositoryFileTypeMismatch
GiteaInvalidResponse = InvalidProviderResponse
GiteaNotDirectory = RepositoryNotDirectory
GiteaDownloadError = DownloadError
GiteaDownloadSizeMismatch = DownloadSizeMismatch
GiteaDownloadHashMismatch = DownloadHashMismatch
GiteaLfsBatchError = LfsBatchError
GiteaLfsInvalidPointer = LfsInvalidPointer
GiteaLfsInvalidResponse = LfsInvalidResponse
GiteaLfsObjectError = LfsObjectError
GiteaLfsHashMismatch = LfsHashMismatch
GiteaLfsDownloadError = LfsDownloadError
GiteaLfsUploadError = LfsUploadError
GiteaLfsVerifyError = LfsVerifyError
GiteaDefaultBranchUnavailable = DefaultBranchUnavailable
GiteaDefaultBranchChanged = DefaultBranchChanged
GiteaBaseBranchChanged = BranchChanged
GiteaPushRejected = PushRejected
InmindGitCommitFailed = GitCommitFailed
InmindExportTimeout = PublishTimeout
InmindExportResultUnknown = PublishResultUnknown
