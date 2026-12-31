"""下载与上传请求对象的链式构建器。

Builder 只收集参数并创建不可变请求对象，不执行网络操作。链式方法返回当前
Builder；必填字段、互斥参数和上传模式在 build() 时统一校验。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from .committer import Committer, GitattributesPolicy
from .config import HubConfig
from .directory import collect_directory_files
from .progress import TransferHandle
from .providers import HubBackend, RepoBackend
from .requests import (
    DownloadRequest,
    UploadMode,
    UploadRequest,
    _require_bool_flag,
    coerce_upload_request,
)


def _require_fields(kind: str, fields: dict[str, object]) -> None:
    missing = [name for name, value in fields.items() if value is None]
    if missing:
        raise TypeError(f'{kind} 缺少必填参数: {", ".join(missing)}')


class DownloadBuilder:
    """链式创建 DownloadRequest。"""

    def __init__(self, config: HubConfig | None = None):
        self._config = config
        self._repo: str | None = None
        self._branch: str | None = None
        self._commit: str | None = None
        self._directory: str | Path | None = None
        self._paths: Iterable[str] | None = None
        self._progress: TransferHandle | None = None
        self._provider: RepoBackend | None = None
        self._continue_on_file_error = False

    def config(self, config: HubConfig) -> DownloadBuilder:
        self._config = config
        return self

    def repo(self, repo: str) -> DownloadBuilder:
        self._repo = repo
        return self

    def branch(self, branch: str) -> DownloadBuilder:
        self._branch = branch
        return self

    def commit(self, commit: str) -> DownloadBuilder:
        self._commit = commit
        return self

    def directory(self, directory: str | Path) -> DownloadBuilder:
        self._directory = directory
        return self

    def paths(self, paths: Iterable[str]) -> DownloadBuilder:
        self._paths = paths
        return self

    def progress(self, progress: TransferHandle) -> DownloadBuilder:
        self._progress = progress
        return self

    def provider(self, provider: RepoBackend) -> DownloadBuilder:
        self._provider = provider
        return self

    def continue_on_file_error(self, enabled: bool = True) -> DownloadBuilder:
        self._continue_on_file_error = _require_bool_flag(enabled)
        return self

    def build(self) -> DownloadRequest:
        _require_fields(
            'download',
            {'config': self._config, 'repo': self._repo, 'directory': self._directory},
        )
        if self._branch is not None and self._commit is not None:
            raise ValueError('branch 与 commit 只能指定一个')
        assert self._config is not None and self._repo is not None
        assert self._directory is not None
        return DownloadRequest(
            config=self._config,
            repo=self._repo,
            branch=self._branch,
            commit=self._commit,
            directory=self._directory,
            paths=self._paths,
            progress=self._progress,
            provider=self._provider,
            continue_on_file_error=self._continue_on_file_error,
        )


class UploadBuilder:
    """链式创建 UploadRequest；files 与 directory 二选一。"""

    def __init__(self, config: HubConfig | None = None):
        self._config = config
        self._repo: str | None = None
        self._branch: str | None = None
        self._files: Mapping[str, Path] | Iterable[tuple[str, Path]] | None = None
        self._directory: str | Path | None = None
        self._message: str | None = None
        self._author_name: str | None = None
        self._author_email: str | None = None
        self._mode: str | UploadMode = UploadMode.COMMIT
        self._policy = GitattributesPolicy.AUTO
        self._gitattributes_content: bytes | None = None
        self._gitignore_content: str | bytes | None = None
        self._committer: Committer | None = None
        self._progress: TransferHandle | None = None
        self._backend: HubBackend | None = None
        self._continue_on_file_error = False

    def config(self, config: HubConfig) -> UploadBuilder:
        self._config = config
        return self

    def repo(self, repo: str) -> UploadBuilder:
        self._repo = repo
        return self

    def branch(self, branch: str) -> UploadBuilder:
        self._branch = branch
        return self

    def files(self, files: Mapping[str, Path] | Iterable[tuple[str, Path]]) -> UploadBuilder:
        self._files = files
        return self

    def directory(self, directory: str | Path) -> UploadBuilder:
        self._directory = directory
        return self

    def message(self, message: str) -> UploadBuilder:
        self._message = message
        return self

    def author(self, author_name: str, author_email: str) -> UploadBuilder:
        self._author_name = author_name
        self._author_email = author_email
        return self

    def mode(self, mode: str | UploadMode) -> UploadBuilder:
        self._mode = mode
        return self

    def policy(self, policy: GitattributesPolicy) -> UploadBuilder:
        self._policy = policy
        return self

    def gitattributes_content(self, content: bytes) -> UploadBuilder:
        self._gitattributes_content = content
        return self

    def gitignore_content(self, content: str | bytes) -> UploadBuilder:
        self._gitignore_content = content
        return self

    def committer(self, committer: Committer) -> UploadBuilder:
        self._committer = committer
        return self

    def progress(self, progress: TransferHandle) -> UploadBuilder:
        self._progress = progress
        return self

    def backend(self, backend: HubBackend) -> UploadBuilder:
        self._backend = backend
        return self

    def continue_on_file_error(self, enabled: bool = True) -> UploadBuilder:
        self._continue_on_file_error = _require_bool_flag(enabled)
        return self

    def build(self) -> UploadRequest:
        if self._files is not None and self._directory is not None:
            raise ValueError('files 与 directory 不能同时设置')
        files = self._files
        if files is None and self._directory is not None:
            files = collect_directory_files(self._directory, gitignore_content=self._gitignore_content)
        _require_fields(
            'upload',
            {
                'config': self._config,
                'repo': self._repo,
                'branch': self._branch,
                'files': files,
                'message': self._message,
                'author_name': self._author_name,
                'author_email': self._author_email,
            },
        )
        assert self._config is not None and self._repo is not None and self._branch is not None
        assert files is not None and self._message is not None
        assert self._author_name is not None and self._author_email is not None
        return coerce_upload_request(
            self._config,
            self._repo,
            self._branch,
            files,
            self._message,
            self._author_name,
            self._author_email,
            self._mode,
            policy=self._policy,
            gitattributes_content=self._gitattributes_content,
            committer=self._committer,
            progress=self._progress,
            backend=self._backend,
            continue_on_file_error=self._continue_on_file_error,
        )
