"""下载编排：编号落位、pointer 识别、LFS 实体替换、结果汇总。

Downloader 不直接处理网络细节，它只做四件事：

1. 为每个 FileEntry 分配编号目标文件（``directory/<index>``）；
2. 先按 REST raw 地址下载（可能是普通文件，也可能只是 LFS pointer）；
3. 读到 pointer 时改用 LFS Batch 下载真实实体；同一 oid 只下载一次，
   重复出现的 pointer 复用首个产物（去重表 ``objects``）；
4. 汇总为 DownloadedFile 列表返回。

为什么要"先下 raw 再识别 pointer"：Gitea 的 raw 端点对 LFS 文件返回的是
pointer 文本而不是实体，pointer 只有 100+ 字节，这一跳成本很低；而是否
走 LFS 由仓库 .gitattributes 决定，SDK 无法也不应预先知道。

安全/可移植约定（对应 Label Studio 契约）：
- 仓库路径从不用于本地拼接（只用编号），避免 Windows 保留名/盘符/大小写碰撞；
- 返回值不含服务地址、Token 或 LFS 授权头；
- 串行版是 C10 文件级并发的正确性基线，修改时保持纯顺序语义。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from ..config import HubConfig
from ..errors import GiteaDownloadError, GiteaLfsInvalidPointer, GiteaLfsInvalidResponse
from ..http import create_async_client
from ..lfs import read_pointer
from ..paths import valid_commit, valid_relative_path
from ..progress import TransferHandle
from ..providers.base import FileEntry, RepoProvider
from .batch import LfsBatchRequester
from .transfer import stream_file_to_disk


@dataclass(frozen=True)
class DownloadedFile:
    """单个下载产物；local 为编号路径，path 为仓库相对路径。"""

    path: str
    local: Path
    size: int


def _raise_not_file(path: str) -> int:
    """FileEntry.size 缺失（目录条目）时给出明确错误，而不是隐式写空文件。"""
    raise GiteaDownloadError('所选条目不是可下载的普通文件', path=path)


class Downloader:
    """只读远程服务的串行下载器；构造后须用 async with 或手动 aclose() 释放。"""

    def __init__(
        self,
        config: HubConfig,
        provider: RepoProvider,
        repo: str,
        commit: str,
        directory: str | Path,
        progress: TransferHandle | None = None,
    ):
        # 入参先于网络使用校验，错误尽早暴露且不带任何凭证。
        if not valid_relative_path(repo) or len(repo.split('/')) != 2:
            raise GiteaLfsInvalidResponse('仓库名必须是 owner/repo 形式')
        if not valid_commit(commit):
            raise GiteaLfsInvalidResponse('commit 必须是完整提交哈希')
        if not config.base_url:
            raise ValueError('config.base_url 不能为空（需先 resolve()）')
        self._provider = provider
        self._repo = repo
        self._repo_quoted = quote(repo, safe='/')
        self._commit = commit
        self.directory = Path(directory)
        self._base = config.base_url.rstrip('/')
        self._token = config.token
        self._lfs_ua = config.lfs_user_agent or 'git-lfs/3.7.0 (inmind-hub basic transfer)'
        self._chunk_size = config.chunk_size or 262144
        # progress=None 时创建私有句柄（默认隔离，多下载器并发互不干扰）；
        # 显式传入同一句柄则是调用方主动要求的聚合视图。
        self.progress = progress if progress is not None else TransferHandle()
        self._client = create_async_client(config)
        self._batch = LfsBatchRequester(
            self._client,
            base=self._base,
            repo_quoted=self._repo_quoted,
            token=self._token,
            lfs_user_agent=self._lfs_ua,
        )

    async def __aenter__(self) -> Downloader:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _stream(
        self,
        url: str,
        destination: Path,
        path: str,
        size: int,
        *,
        headers: dict[str, str],
        oid: str | None = None,
        lfs: bool = False,
        on_bytes: Callable[[int], None] | None = None,
    ) -> None:
        """委托 transfer.stream_file_to_disk；保留方法以兼容既有契约测试。"""
        await stream_file_to_disk(
            self._client,
            url,
            destination,
            path=path,
            size=size,
            headers=headers,
            oid=oid,
            lfs=lfs,
            lfs_user_agent=self._lfs_ua,
            chunk_size=self._chunk_size,
            on_bytes=on_bytes,
        )

    async def _lfs_action(self, pointer: dict, path: str) -> tuple[str, dict[str, str]]:
        """委托 LfsBatchRequester；保留方法以兼容既有契约测试。"""
        return await self._batch.request_download_action(pointer, path=path)

    async def download(self, files: Iterable[FileEntry]) -> list[DownloadedFile]:
        """完整下载所有文件后才返回；返回值不包含服务地址、Token 或 LFS 授权头。"""
        results: list[DownloadedFile] = []
        objects: dict[str, tuple[Path, int]] = {}
        for index, entry in enumerate(files):
            results.append(await self._download_one(index, entry, objects))
        return results

    async def _download_one(
        self,
        index: int,
        entry: FileEntry,
        objects: dict[str, tuple[Path, int]],
    ) -> DownloadedFile:
        """下载单个条目：raw 落盘 → pointer 识别 → LFS 实体替换（或复用）。"""
        path = entry.path
        size = entry.size if type(entry.size) is int else _raise_not_file(path)
        self.progress.file_start(self._repo, path, size)
        try:
            # 仓库路径从不用于本地拼接：使用编号，避免 Windows 保留名、盘符及大小写碰撞。
            destination = self.directory / str(index)
            url, headers = self._provider.file_download_url(self._repo, self._commit, path)
            await self._stream(
                url,
                destination,
                path,
                size,
                headers={**headers, 'Accept-Encoding': 'identity'},
                on_bytes=lambda count: self.progress.file_bytes(self._repo, path, count),
            )
            pointer = await read_pointer(destination, path=path)
            if pointer:
                destination = await self._materialize_lfs(pointer, destination, objects, path)
        except Exception:
            # 观测与传输解耦：进度条坏了不该影响下载结果，反之亦然。
            self.progress.file_failed(self._repo, path)
            raise
        self.progress.file_done(self._repo, path)
        return DownloadedFile(path=path, local=destination, size=destination.stat().st_size)

    async def _materialize_lfs(
        self,
        pointer: dict,
        destination: Path,
        objects: dict[str, tuple[Path, int]],
        path: str,
    ) -> Path:
        """把 pointer 文件替换为真实 LFS 实体；同一 oid 只下载一次。

        已下载过的 oid 直接复用首个产物并删除本 entry 的 pointer 占位文件；
        大小声明不一致说明 pointer 被篡改，拒绝复用。
        """
        oid = pointer['oid']
        if oid in objects:
            real_file, size = objects[oid]
            if size != pointer['size']:
                raise GiteaLfsInvalidPointer('同一 LFS 对象的大小声明不一致', path=path)
            # 重复对象零流量完成：注销进度条目，实体字节只由首个文件统计一次。
            self.progress.file_skip(self._repo, path)
            destination.unlink()
            return real_file
        # pointer 阶段只是探路（131 字节左右）：进度目标切换为实体大小，已收
        # 的 pointer 字节不计入（可忽略开销），让 UI 显示"实体下载进度"。
        self.progress.file_resize(self._repo, path, pointer['size'])
        href, action_headers = await self._lfs_action(pointer, path)
        await self._stream(
            href,
            destination,
            path,
            pointer['size'],
            headers=action_headers,
            oid=oid,
            lfs=True,
            on_bytes=lambda count: self.progress.file_bytes(self._repo, path, count),
        )
        objects[oid] = (destination, pointer['size'])
        return destination
