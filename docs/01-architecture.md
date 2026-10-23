# 01 架构设计

## 分层

```
调用方（Label Studio / CLI / 其他服务）
        │
┌───────▼────────────────────────────────┐
│ 公开 API 层  inmind_hub.api            │
│   同步外观 + 原生异步 API（同一实现）    │
│   snapshot_download / download_files   │
│   upload_files / list_branches / list_files │
└───────┬────────────────────────────────┘
        │
┌───────▼─────────────┐  ┌──────────────▼─────────────┐
│ 传输层（标准协议）   │  │ Provider 层（per-host 适配）│
│  downloader.py      │  │  providers/base.py  接口    │
│  lfs.py             │  │  providers/gitea.py         │
│  committer/         │  │  providers/gitlab.py (M3)   │
│   ├ dulwich_git.py  │  │                             │
│   └ gitea_http.py   │  │                             │
└─────────────────────┘  └─────────────────────────────┘
        │
┌───────▼────────────────────────────────┐
│ 公共层  config / errors / retry /      │
│         http(httpx) / progress /       │
│         logging(脱敏)                   │
└────────────────────────────────────────┘
```

原则：传输层只讲 git/LFS 标准协议，不出现 host 私有端点；Provider 层只做"列分支、列文件树、单文件下载 URL"三件 git 协议做不到的事。提交器（Committer）经 spike 选型，默认 dulwich 纯 Python 实现（见 08 文档）。

## 同步与异步（D4 修订）

- HTTP 客户端采用 **httpx**（同步/异步同一 API），不再使用 requests。
- 核心传输逻辑用 async 实现：`httpx.AsyncClient` + `asyncio.Semaphore` 控制文件级并发。
- 同步外观：同名函数薄包装（内部 `asyncio.run`；检测到已在运行的事件循环时抛出明确错误，提示改用 async 版本）。
- Label Studio（Django 同步视图）用同步外观；高并发调用方用 `inmind_hub.aio` 下的原生异步 API。
- 注意：httpx 的流式接口、重定向逐跳处理与 requests 有差异，M0 平移时逐条对照现有安全约束写契约测试。

## 包结构

```
inmind_hub/
├── pyproject.toml              # name=inmind-hub, requires-python>=3.10, deps=httpx, dulwich
├── src/inmind_hub/
│   ├── __init__.py             # 同步公开 API 与异常
│   ├── aio.py                  # 异步公开 API（核心实现所在）
│   ├── api.py                  # 同步外观：薄包装 aio
│   ├── config.py               # HubConfig + 环境变量加载
│   ├── errors.py               # 错误码体系（沿用 Label Studio 现有码）
│   ├── retry.py                # 异步指数退避（参考 hf http_backoff 模式自实现）
│   ├── http.py                 # httpx Client 工厂：trust_env=False、UA、超时
│   ├── filters.py              # HTTP 过滤链（观察型）：HttpFilter 协议 + FilterChain 有序链 + 内建脱敏日志
│   ├── middlewares.py          # HTTP transport 中间件（改写型）：Async/SyncHttpMiddleware 协议 + 内建异常脱敏日志
│   ├── requests.py             # 请求对象（DownloadRequest/UploadRequest）+ coerce_* 归一化：公开面长参数列表的演进容器
│   ├── progress.py             # TransferHandle：主动查询快照 + 事件回调
│   ├── downloader.py           # 下载：流式、.part、Range 续传、SHA-256
│   ├── lfs.py                  # LFS Batch 协议、pointer 解析、oid 去重注册表
│   ├── uploader.py             # 上传：并发 PUT、verify、服务端去重
│   ├── committer/
│   │   ├── base.py             # Committer Protocol
│   │   ├── dulwich_git.py      # 方案 A：纯 Python git push（默认）
│   │   └── gitea_http.py       # 方案 B：ChangeFiles API（回退/可选）
│   └── providers/
│       ├── base.py             # RepoProvider Protocol
│       ├── gitea.py
│       └── gitlab.py           # M3
└── tests/
    ├── unit/                   # pointer、退避、路径安全、配置合并
    ├── contract/               # pytest-httpserver 模拟 Gitea/LFS 契约
    └── e2e/                    # Docker Gitea 1.24.2 真实联调（M2 起）
```

## 配置（D7：支持环境变量）

优先级：显式参数 > 环境变量 > 默认值。

| 环境变量 | 字段 | 默认 |
|---|---|---|
| INMIND_HUB_MAX_WORKERS | max_workers | 4 |
| INMIND_HUB_CONNECT_TIMEOUT | connect_timeout | 10 |
| INMIND_HUB_READ_TIMEOUT | read_timeout | 60 |
| INMIND_HUB_MAX_RETRIES | max_retries | 5 |
| INMIND_HUB_CHUNK_SIZE | chunk_size | 262144 |
| INMIND_HUB_LFS_USER_AGENT | lfs_user_agent | git-lfs/3.7.0 (inmind-hub basic transfer) |
| INMIND_HUB_RAW_USER_AGENT | raw_user_agent | git/2.40.0 (inmind-hub) |

凭证为 base_url / token（username 已移除：Gitea 1.24.3 实测 `Authorization: token` 头在 API、
LFS batch、LFS 对象传输全链路可用），支持环境变量默认值（INMIND_HUB_BASE_URL / INMIND_HUB_TOKEN），
显式参数优先覆盖（D7 二次修订）；环境变量对同机其他进程可见，生产建议显式传参。

## 进度上报（D10：主动查询 + 回调）

```python
class TransferHandle:
    def snapshot(self) -> ProgressSnapshot   # 主动查询：总量/完成/失败/当前文件，线程安全
    # 回调：构造时传入
    # on_file_start(path) / on_file_done(path, ok, error) / on_bytes(path, n)
```

同步与异步 API 返回同一 Handle 类型；Label Studio 同步 API 场景用 `snapshot()` 计数即可。

## 公开 API（签名草案）

```python
def list_branches(repo, config) -> list[BranchInfo]
def list_files(repo, ref, path="", config) -> list[FileEntry]
def download_files(repo, commit, items, dest_dir, config, on_event=None) -> TransferHandle
def snapshot_download(repo, commit, dest_dir, config, allow_patterns=None, on_event=None) -> TransferHandle
def upload_files(repo, branch, files, message, config, on_event=None) -> TransferHandle
# aio 模块下同签名 async 版本
```

- `repo` 固定 `owner/name`；`items` 为 `[{path, type}]`，目录由 Provider 层展开。
- 返回值、Handle 快照与异常绝不包含 base_url 凭证段、token、LFS 授权头。

## Provider 接口

```python
class RepoProvider(Protocol):
    def list_branches(self, repo) -> list[BranchInfo]: ...
    def list_files(self, repo, ref, path) -> list[FileEntry]: ...
    def file_download_url(self, repo, commit, path) -> tuple[str, dict]: ...
```

M0-M2 只有 GiteaProvider；M3 用 GitLabProvider 验证接口宽度（目标：新适配器 <= 200 行）。

## 与 Label Studio 的关系

- M0-M3：inmind_hub 独立开发独立测试，Label Studio 不动。
- M4：Label Studio 以依赖引入，`data_import/inmind/downloader.py`、`data_export/inmind/lfs_client.py`、`git_client.py` 改为薄适配；原实现注释保留并注明迁移与回滚方法（项目约定）。
- Django settings 在适配层映射为 HubConfig，SDK 不读 Django。
