# 01 架构设计

## 分层

```
调用方（Label Studio / CLI / 其他服务）
        │
┌───────▼────────────────────────────────┐
│ 公开 API 层  inmind_hub                │
│   同步 upload / download               │
│   异步 upload_async / download_async   │
│   位置参数或请求对象两种调用形态        │
└───────┬────────────────────────────────┘
        │
┌───────▼─────────────┐  ┌──────────────▼─────────────┐
│ 传输与提交层         │  │ Provider 层（宿主适配）     │
│  downloader/        │  │  providers/base.py  接口    │
│  uploader/          │  │  providers/gitea/           │
│  lfs.py             │  │  providers/gitlab/（骨架）  │
│  committer/         │  │                             │
│   └ dulwich_git.py  │  │                             │
└─────────────────────┘  └─────────────────────────────┘
        │
┌───────▼────────────────────────────────┐
│ 公共层  config / errors / retry /      │
│         http(httpx) / paths / pool /   │
│         progress / requests /          │
│         filters / middlewares（脱敏）   │
└────────────────────────────────────────┘
```

原则：`RepoProvider` 适配分支列表、单级文件树与单文件下载 URL，`TransportProvider` 提供 LFS Batch 端点、认证头与 Git 传输。
`HubBackend` 再组合 `RepoApi` 和 `CommitProbe`，形成上传/下载完整后端契约。目前仅内置 `GiteaBackend`，其内部组合
`GiteaProvider` 与 `GiteaCommitBackend`；通用传输层不依赖 Gitea REST 路径。内置 Dulwich 的
`overlay` 另通过 `MergeRepoApi` 获取 base tree 和必要的远端文本，`commit`、`orphan` 不引入这部分读取。
Gitea 专属实现按厂商归入 `providers/gitea/` 子包，`providers/base.py` 保持跨厂商协议。
HTTP 方向规则仍由 `downloader/rules.py` 与 `uploader/rules.py` 各自持有策略与业务异常；同源判断、
无凭据 URL/请求头语法与媒体类型解析等私有原语集中在 `_http_rules.py`，不构成公开导出。
默认 `GiteaBackend`、内置 `DulwichCommitter` 及其默认 Gitea RepoApi 的装配和内置实现判断集中在
私有 `_composition.py`；门面与编排不再直接装配具体默认实现，该模块不构成公开导出。

## 同步与异步（D4 修订）

- HTTP 客户端采用 **httpx**（同步/异步同一 API），不再使用 requests。
- 核心传输逻辑用 async 实现：`httpx.AsyncClient` + `ClientPool` 控制文件级并发。
- 同步外观：同名函数薄包装（内部 `asyncio.run`；检测到已在运行的事件循环时抛出明确错误，提示改用 async 版本）。
- Label Studio（Django 同步视图）用同步外观；高并发调用方用 `inmind_hub.aio` 下的原生异步 API。
- 注意：httpx 的流式接口、重定向逐跳处理与 requests 有差异，M0 平移时逐条对照现有安全约束写契约测试。

## 包结构

```
inmind_hub/
├── pyproject.toml              # name=inmind-hub，requires-python>=3.10，依赖 httpx、dulwich
├── src/inmind_hub/
│   ├── __init__.py             # 包级公开 API 与公开类型导出
│   ├── aio.py                  # 异步公开门面与上传/下载组装
│   ├── api.py                  # 同步门面：薄包装 aio
│   ├── sync.py                 # 旧同步导入路径的兼容 shim
│   ├── config.py               # HubConfig、环境变量加载与 LFS pattern 配置
│   ├── gitattributes.py        # gitattributes 子集匹配与 LFS 字面模式生成
│   ├── git_object_reader.py    # 厂商无关 Dulwich 真实远端提交/树/blob 只读读取
│   ├── errors.py               # 异常与错误码体系
│   ├── retry.py                # 异步指数退避
│   ├── results.py              # 公开传输结果模型：FileFailure（失败路径与原始异常）
│   ├── http.py                 # httpx Client 工厂：trust_env=False、UA、超时
│   ├── _composition.py         # 私有组合根：默认 Backend/Committer/RepoApi、核验策略与能力装配
│   ├── _http_rules.py          # 私有 HTTP 语法/安全原语：同源、URL/请求头校验、媒体类型
│   ├── git_transport.py        # Dulwich 传输工厂：认证、连接/读取超时
│   ├── filters.py              # 观察型 HTTP 过滤链与内建脱敏日志
│   ├── middlewares.py          # 改写型 HTTP transport 中间件与异常脱敏日志
│   ├── paths.py                # 仓库相对路径、分支名与完整提交 SHA 校验
│   ├── pool.py                 # 下载/上传共享的并发客户端工作池
│   ├── builders.py             # DownloadBuilder / UploadBuilder 链式请求构建
│   ├── client.py               # 复用配置的同步/异步 Client
│   ├── directory.py            # 目录上传文件收集
│   ├── requests.py             # DownloadRequest / UploadRequest 与参数归一化
│   ├── progress.py             # TransferHandle：快照查询与事件订阅
│   ├── lfs.py                  # Git LFS pointer 解析与生成
│   ├── py.typed                # PEP 561 类型信息标记
│   ├── downloader/
│   │   ├── __init__.py         # 下载器公开导出
│   │   ├── artifacts.py        # 不可变传输请求、核验产物与下载结果模型
│   │   ├── core.py             # Downloader：只负责下载、核验、并发与 LFS 去重
│   │   ├── cache.py            # LFS OID 共享缓存 + regular/ 普通 Git blob 逐文件缓存
│   │   ├── tree_cache.py       # 可选按不可变提交缓存完整文件树元数据（显式 cache_dir）
│   │   ├── policy.py           # DownloadSyncPolicy 接口、共享缺失文件流水线与增量/强制全量实现
│   │   ├── publication.py      # 全量暂存目录事务、幂等发布与恢复，不接触网络
│   │   ├── cleanup.py          # 本地路径统一删除：Windows 只读/短暂占用恢复，POSIX 保持权限语义
│   │   ├── manifest.py         # 版本 3 清单与元数据目录名/保留路径谓词
│   │   ├── transfer.py         # raw/LFS 单文件传输、重定向、固定/独享碎片选择与可靠落盘接入
│   │   ├── replacement.py      # 单文件最终替换：直接原子替换失败时备份旧文件、切换与恢复
│   │   ├── batch.py            # 下载方向 LFS Batch 协议
│   │   ├── registry.py         # LFS oid 并发去重
│   │   ├── resume.py           # .part 续传元数据
│   │   ├── rules.py            # 下载 URL、请求头与重定向安全规则
│   │   └── pool.py             # 包级 ClientPool 的兼容 re-export
│   ├── uploader/
│   │   ├── __init__.py         # 上传器公开导出
│   │   ├── workflows.py        # 上传策略接口 UploadWorkflow、调用上下文与默认单提交实现
│   │   ├── batched.py          # 可选 HF 风格分批检查点上传（内置提交器逐批直提交）
│   │   ├── orchestrate.py      # 发布级编排（LFS、建树、提交、恢复与远端核验），扫描委托 scanning
│   │   ├── scanning.py         # 包内私有本地扫描：清单规整、LFS 判定/哈希、有界并发与阈值字面模式
│   │   ├── core.py             # LFS 实体去重、分批与并发上传，装配传输与进度回调
│   │   ├── recovery.py         # 包内私有：单对象 PUT 对账恢复重试，组合通用 with_retry
│   │   ├── transfer.py         # 单对象 PUT 与 verify
│   │   ├── batch.py            # 上传方向 LFS Batch 协议
│   │   ├── rules.py            # 上传输入、URL、请求头与动作安全规则
│   │   └── verification/       # 包内私有远端核验
│   │       ├── base.py         # RemoteVerifier 抽象类、VerificationContext、期望文件模型
│   │       ├── off.py          # OffVerifier：无额外核验
│   │       ├── metadata.py     # MetadataVerifier：落地 + 候选树元数据
│   │       ├── blob_content.py # BlobContentVerifier：真实 Git blob/pointer 字节
│   │       ├── full.py         # FullVerifier：组合真实 Git 内容与 LFS 实体回读
│   │       ├── landing.py      # 公共可达性判定/错误归类，恢复与核验共用
│   │       └── lfs_reader.py   # FULL 专用 LFS 实体回读编排
│   ├── committer/
│   │   ├── __init__.py         # 提交器公开导出
│   │   ├── base.py             # 提交请求/结果、RepoApi/MergeRepoApi/CommitProbe/Committer 协议
│   │   ├── gitattributes_overrides.py  # 包内私有 AUTO 属性校正：最终值解析、精确覆盖与旧规则整理
│   │   └── dulwich_git.py      # 纯 Python git 树构造、提交与推送
│   └── providers/
│       ├── __init__.py         # Provider 公开导出
│       ├── base.py             # RepoProvider/TransportProvider/HubBackend + 可选核验能力协议
│       ├── gitea/
│       │   ├── __init__.py     # 重导出 GiteaProvider / GiteaCommitBackend / GiteaBackend
│       │   ├── provider.py     # Gitea 下载元数据 REST 适配
│       │   ├── commit.py       # Gitea 仓库快照、可达提交分页与提交结果核对
│       │   └── backend.py      # Gitea 完整后端组合 + 真实对象/LFS 回读能力
│       └── gitlab/
│           ├── __init__.py     # 骨架类型重导出（不加入 providers 公开导出）
│           ├── provider.py     # GitLabProvider 占位，方法直接抛 NotImplementedError
│           ├── commit.py       # GitLabCommitBackend 占位，方法直接抛 NotImplementedError
│           └── backend.py      # GitLabBackend 骨架，仅转发到未实现占位
└── tests/
    ├── concurrency.py          # 测试共享并发计量器
    ├── conftest.py             # 公共测试夹具（含临时 HTTP 服务工厂）
    ├── test_config.py          # 配置与默认值
    ├── test_gitattributes.py   # gitattributes 匹配与字面模式
    ├── test_errors.py          # 异常与错误码
    ├── test_facade.py          # 包级门面
    ├── test_filters.py         # HTTP 过滤链
    ├── test_http.py            # HTTP 客户端
    ├── test_lfs.py             # LFS pointer
    ├── test_middlewares.py     # HTTP 中间件
    ├── test_progress.py        # 进度快照与事件
    ├── test_redirect_config.py # 重定向配置
    ├── test_requests.py        # 请求对象与参数归一化
    ├── test_retry.py           # 重试策略
    ├── test_smoke.py           # 公开面冒烟测试
    ├── test_sync_api.py        # 同步 API
    ├── test_tree_cache.py      # 不可变提交树缓存的原子读写、损坏回退与下载复用
    ├── committer/
    │   ├── test_gitattributes_overrides.py  # 上传属性校正、规则整理与保守边界
    │   └── test_dulwich_git.py # git 提交与推送契约
    ├── downloader/
    │   ├── support.py          # 下载测试辅助
    │   ├── test_isolated.py    # 独享碎片并发、同调用续写、失败/取消清理与回退接线
    │   ├── test_replacement.py # 单文件替换、备份恢复与清理告警
    │   ├── test_core.py        # 下载核心与安全规则
    │   ├── test_serial.py      # 串行下载
    │   ├── test_concurrent.py  # 并发下载
    │   ├── test_resume.py      # 断点续传
    │   └── test_retry.py       # 下载重试
    ├── uploader/
    │   ├── support.py          # 上传测试辅助
    │   ├── test_core.py        # LFS 上传核心与规则
    │   ├── test_orchestrate.py # 上传完整编排
    │   ├── test_concurrent.py  # 并发上传
    │   ├── test_batched.py     # HF 风格分批上传的策略、预算、续传与失败恢复
    │   └── test_retry.py       # 上传重试
    ├── providers/
    │   ├── test_gitea.py       # Gitea 下载 Provider 契约
    │   ├── test_gitea_commit.py # Gitea 上传提交后端契约
    │   └── test_gitlab.py      # GitLab 占位行为
    └── e2e/
        ├── support.py            # 真实环境 e2e REST/清理辅助
        ├── test_committer_e2e.py # 真实 Gitea 提交联调
        ├── test_download_e2e.py  # 真实 Gitea 强制全量/增量/LFS 下载联调
        ├── test_checkpointed_upload_e2e.py # 真实分批检查点上传、默认阈值与 LFS 验收
        ├── test_progress_retry_e2e.py # 真实下载中断续期验收
        └── test_upload_e2e.py    # 真实 Gitea 上传联调
```

各测试包还包含 `__init__.py`；目录树不列出生成的 `__pycache__`。

## 配置（D7：支持环境变量）

优先级：显式参数 > 环境变量 > 默认值。完整字段、环境变量与默认值统一见
[README 配置表](../README.md#配置)，本文不重复维护字段清单。

凭证为 base_url / token（username 已移除：Gitea 1.24.3 实测 `Authorization: token` 头在 API、
LFS batch、LFS 对象传输全链路可用），支持环境变量默认值（INMIND_HUB_BASE_URL / INMIND_HUB_TOKEN），
显式参数优先覆盖（D7 二次修订）；环境变量对同机其他进程可见，生产建议显式传参。

## 进度上报（D10：主动查询 + 回调）

```python
handle = TransferHandle()
unsubscribe = handle.on_event(lambda event: print(event.kind, event.path, event.bytes_done, event.bytes_total))

snapshot = handle.snapshot()  # 不可变快照：文件与字节的完成数/总数，适合 UI 轮询
unsubscribe()  # 不再需要事件时取消订阅
```

调用方通过 `progress=handle` 将句柄传给上传或下载入口。事件类型为 `file_start`、`file_bytes`、
`file_done`、`file_failed`；`on_event()` 返回取消订阅函数，回调在锁外同步执行。
`upload` / `upload_async` 返回 `UploadOutcome`，`download` / `download_async` 返回
`list[DownloadedFile]`，二者都不返回 `TransferHandle`。

## 公开 API

`DownloadBuilder` / `UploadBuilder` 通过链式方法创建不可变请求对象，Builder 不执行网络操作。
Client 与包级函数接收 `.build()` 生成的请求对象，请求对象中的配置优先于 Client 默认配置。

包级提供 `upload` / `download` 同步入口和 `upload_async` / `download_async` 异步入口，
并提供 `upload_directory` / `upload_directory_async` 目录上传入口。`Client` 保存公共配置，
避免连续操作时重复传入 `HubConfig`。上传支持 `'commit'`（默认）、`'overlay'`、`'orphan'` 及对应枚举；
`overlay`、`orphan` 由 Committer 的 `supports_mode()` 显式声明能力，内置 DulwichCommitter 支持三种模式。

```python
from pathlib import Path

import inmind_hub

client = inmind_hub.Client(config)

# 下载分支当前快照；内部先固定分支 HEAD，避免下载期间分支移动
# paths 省略时下载完整文件树
downloaded = client.download(
    'owner/dataset',
    'main',
    './dataset',
    paths=['images/a.jpg'],
)

# 上传文件映射；提交参数使用关键字形态
outcome = client.upload(
    'owner/dataset',
    'import-task-42',
    {'images/a.jpg': Path('local/a.jpg')},
    message='import: task 42',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)

# 目录上传自动递归生成仓库相对路径
outcome = client.upload_directory(
    'owner/dataset',
    'import-task-42',
    './upload_data',
    message='import: task 42',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)

# 函数式入口和请求对象仍然可用；异步入口也接受相同请求对象
download_request = inmind_hub.DownloadRequest(
    config=config,
    repo='owner/dataset',
    branch='main',
    directory='./dataset',
)
downloaded = await inmind_hub.download_async(download_request)
```

- `repo` 固定为 `owner/name`；下载的 `branch` 是分支名称，不再要求调用方提供 commit SHA。
- `paths=None` 表示递归下载完整文件树；显式路径列表只下载对应普通文件。
- `commit` 的上传 `files` 或目录内容是完整文件树；已存在分支以目标 HEAD 为父提交，新分支与空仓库创建无父根提交。
  `overlay` 只写入所选路径并保留其他远端文件；`orphan` 始终创建无父新根，旧分支历史不再可达。
- `upload_directory` 要求目录存在且至少包含一个文件，防止把空目录误操作为清空分支。
- 返回值、进度快照与异常不包含 base_url 凭证段、token 或 LFS 授权头。

## Provider 接口

```python
class RepoProvider(Protocol):
    async def get_branch(self, repo: str, branch: str) -> BranchInfo: ...
    async def list_branches(self, repo: str) -> list[BranchInfo]: ...
    async def list_files(self, repo: str, ref: str, path: str = '') -> list[FileEntry]: ...
    def file_download_url(self, repo: str, commit: str, path: str) -> tuple[str, dict[str, str]]: ...
```

该协议仅抽象下载所需的元数据。上传另有两个契约：`committer.base.RepoApi` 同步读取仓库快照，
`committer.base.CommitProbe` 异步核对分支头与提交父；`overlay` 还通过 `MergeRepoApi` 读取 base tree
和必要的远端文本，不要求 `commit`、`orphan` 后端实现。`GiteaCommitBackend` 同时实现这些能力，并保留
`inmind_hub.uploader.CommitProbe` 兼容导出。当前 `GiteaProvider` 已实现，`GitLabProvider` 仍为占位，
调用会抛 `NotImplementedError`；仅实现上述下载方法不会让 GitLab 上传自动可用。

## 与 Label Studio 的关系

- M0-M3：inmind_hub 独立开发独立测试，Label Studio 不动。
- M4：Label Studio 以依赖引入，`data_import/inmind/downloader.py`、`data_export/inmind/lfs_client.py`、`git_client.py` 改为薄适配；原实现注释保留并注明迁移与回滚方法（项目约定）。
- Django settings 在适配层映射为 HubConfig，SDK 不读 Django。
