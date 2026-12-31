# inmind-hub

面向 InMind 平台（Gitea 后端）的数据集上传/下载 Python SDK。
设计参考 `huggingface_hub` 与 `modelscope` 的传输层模式：传输协议坚持标准 git + Git LFS，下载元数据保留 per-provider REST 适配。
上传提交由 dulwich 实现，仓库快照与提交结果核对仍使用 Gitea REST 能力。

> 当前版本为 0.x，公开 API 与行为细节以 README 和 docs/ 契约文档为准。

## 特性

- **同步与异步双 API**：异步为核心实现（httpx AsyncClient + asyncio），同步为薄外观（自动检测运行中事件循环并给出明确错误）。
- **标准协议传输**：git smart HTTP（dulwich 纯 Python 实现提交）+ Git LFS Batch basic transfer，无私有传输协议。
- **零系统二进制依赖**：不依赖 git / git-lfs 可执行文件，pip 安装即用。
- **传输性能与恢复**：有界并行扫描、文件级并发、下载流式重试按有效落盘进展续期（总重试有上限）、Range 断点续传、LFS 服务端去重；可选 `cache_dir` 下复用不可变提交树元数据。
- **可选 HF 风格分批上传**：默认关闭的 `hf_checkpointed_upload_optimization` 让内置提交器逐批扫描、上传并直接提交到目标分支，支持 `commit`/`overlay`，失败保留已成功批次，重跑按远端内容跳过；不与 `orphan` 混用。
- **可选文件级容错**：默认关闭的 `continue_on_file_error=True` 让单文件在原有重试耗尽后只记入结果 `failures` 并跳过，其他文件继续完成下载/上传；支持全部 SDK 入口、请求对象与 CLI `--continue-on-file-error`。默认仍快速失败。
- **安全约束内建**：禁跳/逐跳重定向验证、跨源不携带凭证、SHA-256 强制校验、凭证不落盘。
- **多后端边界**：`HubBackend` 组合仓库元数据、LFS 端点、Git 传输和提交核对能力；目前仅内置 `GiteaBackend`，传输层不依赖 Gitea REST 路径。

## 安装

```bash
pip install inmind-hub
```

源码开发安装：

```bash
pip install -e ".[dev]"
```

要求 Python >= 3.10。

## CLI

安装后提供 `inmind` 命令。Token 从 `INMIND_HUB_TOKEN` 读取，服务地址可用
`INMIND_HUB_BASE_URL` 或 `--base-url` 配置。

```bash
inmind download owner/dataset --revision main --local-dir ./dataset

inmind upload owner/dataset ./upload_data \
  --revision import-task-42 \
  --message 'import: task 42' \
  --author-name Alice \
  --author-email alice@example.com \
  --dry-run
```

上传支持重复的 `--include` / `--exclude` pattern 和 `--json`。实际执行完整替换时，
交互终端需要输入 `yes`，非交互环境必须显式传 `--yes`。`--dry-run` 不访问网络，也不生成
或修改 `.gitignore`。退出码：0 成功、1 一般失败/取消、2 参数错误、3 认证/权限、4 资源不存在、
5 传输失败、130 中断。

## 快速开始

```python
from pathlib import Path

import inmind_hub

config = inmind_hub.HubConfig(
    base_url='https://gitea.example.com',
    token='<personal-access-token>',
)

# 下载整个仓库到本地目录（同步外观）
# 已有事件循环的环境（Web 服务、notebook）请改用 inmind_hub.download_async
files = inmind_hub.download(
    config,
    repo='owner/dataset',
    branch='main',
    directory='./dataset',  # 自动创建，并按仓库目录树恢复 images/a.jpg 等路径
)
for f in files:
    print(f.path, f.local)

> **全量下载是强制精确镜像**：未传 `paths`（`paths=None`）时，除 `.inmind_hub` 元数据目录外，
> 目标目录中远端没有的一切内容都会被删除或替换，包括未跟踪文件、本地修改、残留碎片、空目录和
> `.git`。请只对专用下载目录使用全量下载。传入显式 `paths=[...]` 才是增量更新，不清理其他文件。
> 强制同步范围是当前 Provider 可下载的普通文件，不包含符号链接、子模块或空目录本身。

下载目录中的 `.inmind_hub/manifest.json` 记录 commit、文件大小和内容 SHA-256；LFS 文件
还记录已核验 pointer 原文，用于分别核对实体大小/OID 与 Provider 给出的 Git blob SHA。
重复下载会先校验本地文件并跳过未变化的产物；本地内容被修改、manifest 损坏或 commit
变化时会自动重新下载。当前 manifest 版本为 3；版本 1/2 的旧清单缺少当前身份证明，
升级后会重新校验或下载一次。清单按目标目录和 commit 累积；只下载部分 `paths` 时只更新
本次成功路径，不删除其他路径已有的有效记录。该目录名为 SDK 保留路径，不会保存下载服务
地址、签名 URL/查询参数或凭证；LFS 的 `pointer` 字段只保存已核验的 pointer 协议原文。

同一目录的完整本地下载事务通过 `.inmind_hub/download.lock` 跨进程互斥，覆盖碎片、正式文件和
manifest；不同目录仍可并行。`download_lock_timeout` 只限制等待锁的时间，不限制已开始的下载时长。

全量下载先复用已核验且身份未变的正式文件，只把缺失、变更或类型冲突的文件下载到
`.inmind_hub/sync/staging` 并校验；全部就绪后才写入内部恢复日志并发布，发布包含原子移动
暂存产物、清理非远端内容、最后写 manifest。传输或校验失败不会清理旧目录；发布阶段中断时，
下一次任意下载会先在同一目录锁内恢复未完成的全量事务。强制同步遇到系统拒绝删除、占用或
权限错误时不会伪造成功。Windows 清理只读文件时会先清除只读属性再重试，短暂占用按有限
退避重试；Linux/POSIX 不修改权限，最终失败仍如实报错。

需要跨目录、跨进程复用 LFS 大文件时，可设置 `cache_dir`。SDK 按 OID 校验并复用缓存实体，缓存
未命中只下载一次，复制到目标后再次校验；默认不启用，不自动清理缓存，也不使用硬链接。

Gitea Provider 会提供文件的 Git blob SHA，普通文件在替换正式文件前按 Git 格式校验内容；
自定义 Provider 未提供 `git_sha` 时保留原有大小校验行为。

# 上传：默认 commit，把上传清单作为完整新版本发布（默认分支也允许写入）
# commit、overlay 在已存在分支保留目标 HEAD 为父提交；新分支以及 orphan 创建无父根提交
outcome = inmind_hub.upload(
    config,
    repo='owner/dataset',
    branch='import-task-42',
    files={'images/a.jpg': Path('local/a.jpg')},  # {仓库相对路径: 本地路径}
    message='import: task 42',
    author_name='Alice',
    author_email='alice@example.com',
    # 省略时默认 commit；overlay 保留未选远端文件；orphan 只保留本次完整快照
    mode='commit',  # 也可写 UploadMode.COMMIT
)
print(outcome.commit_sha)
```

LFS PUT 会同步统计实际交给 HTTP 传输层的字节数和 SHA-256，并与扫描阶段的 size、OID 比较。
不一致时停止后续 verify 和 Git 提交；上传期间应保持本地文件不变。对象存储已经接收的孤立
对象不由 SDK 回滚。

需要交付确认时可设置 `verify_remote`：`METADATA` 核对候选提交已进入目标分支历史且远端树元数据
一致；`BLOB_CONTENT` 再读取候选提交的真实 Git blob；`FULL` 再回读本次清单的全部唯一 LFS 实体。
默认 `OFF`；兼容 `True`（等同 `METADATA`）。后续提交不否定已发布候选提交。

需要幂等发布时可设 `reuse_identical_commit=True`：最终树与已有 HEAD 完全相同时直接返回该 HEAD
（`commit_sha == base_commit`），不创建提交、不推送、不核验；默认关闭。

下载可按分支（原行为）、完整提交 SHA（`commit=...`）或省略两者使用仓库默认分支；显式提交须为
完整的 40/64 位十六进制，分支与提交互斥。不存在的历史提交抛 `CommitNotFound`。

### 更简洁的 Client 与目录上传

```python
client = inmind_hub.Client(config)

# 只下载指定文件；省略 paths 则下载完整文件树
files = client.download(
    'owner/dataset',
    'main',
    './dataset',
    paths=['images/a.jpg', 'annotations/result.json'],
)

# 递归上传目录，远程路径自动使用目录相对路径
outcome = client.upload_directory(
    'owner/dataset',
    'import-task-42',
    './upload_data',
    message='import: task 42',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)
```
上传语义：

- `commit`（默认）：上传清单是目标分支的完整新文件树，未列出的旧文件从当前版本删除；目标分支已存在（含默认分支）时以其当前 HEAD 为父提交并保留历史，新分支或空仓库创建无父根提交。
- `overlay`：只新增或覆盖清单中的路径，保留未选中的远端文件，并在已有历史后追加新提交。
- `orphan`：上传清单是完整新文件树，始终创建无父新根；可用于包括默认分支在内的任意分支，成功后目标任务分支不再可达旧版本。旧对象由服务端以后回收，不保证立即释放；目标分支在推送前被其他人改动仍会失败。

目录上传按 `.gitignore` 过滤文件：优先使用目录中已有的 `.gitignore`；不存在时，
使用 `gitignore_content` 生成；两者都没有时生成内置默认规则。生成或已有的
`.gitignore` 也会随目录上传。Builder 提供同名 `.gitignore_content(...)` 方法。

需要“单文件出错也继续其余文件”时，在单次调用传 `continue_on_file_error=True`（默认 `False`）：

```python
result = inmind_hub.download(
    config,
    'owner/dataset',
    'main',
    './dataset',
    continue_on_file_error=True,
)
for failure in result.failures:  # FileFailure(path, error)，error 为最终原始异常
    print(failure.path, failure.error)

outcome = inmind_hub.upload(
    config,
    'owner/dataset',
    'main',
    files,
    message='import',
    author_name='Alice',
    author_email='alice@example.com',
    continue_on_file_error=True,
)
print(outcome.commit_sha, outcome.failures)
```

`download()` 返回 `DownloadResult`（仍可当 `list[DownloadedFile]` 使用）并带只读 `failures`；
`UploadOutcome` 带 `failures`。开启后全量下载把失败文件视为不存在并照常完成精确镜像清理，
指定路径下载保留失败路径原有本地文件；上传只提交成功项（`commit`/`orphan` 全失败仍提交空树，
`overlay` 已存在分支全失败产生树不变的新提交）。CLI 在两个子命令加 `--continue-on-file-error`，
开启且仅文件级失败时退出码仍为 `0` 并在 JSON/文本报告失败；参数、认证、发布事务和最终提交等全局错误仍抛出。
不传开关时输出与行为保持原样。


进度观测（轮询快照或事件回调二选一）：

```python
handle = inmind_hub.TransferHandle()
handle.on_event(lambda e: print(e.kind, e.path, e.bytes_done, '/', e.bytes_total))

inmind_hub.download(
    config,
    'owner/dataset',
    'main',
    './dataset',
    progress=handle,
)
print(handle.snapshot())  # 不可变快照，适合 UI 轮询
```

两个入口也支持单请求对象形态（`DownloadRequest` / `UploadRequest`），与位置参数形态等价。

上传的 `mode` 支持 `'commit'`、`'overlay'`、`'orphan'`（或对应 `UploadMode` 枚举），省略时默认为 `commit`。旧值 `'replace'`、`'merge'` 不再接受。
CLI 可通过 `--mode overlay` 使用局部叠加，或 `--mode orphan` 丢弃旧历史；`orphan` 开箱即用仅支持内置 Gitea + Dulwich，不能与分批检查点上传同时开启。

### 使用 Builder 链式创建请求

```python
request = (
    inmind_hub.DownloadBuilder(config)
    .repo('owner/dataset')
    .branch('main')
    .directory('./dataset')
    .paths(['README.md'])
    .build()
)
files = client.download(request)

upload_request = (
    inmind_hub.UploadBuilder(config)
    .repo('owner/dataset')
    .branch('import-task-42')
    .directory('./upload_data')
    .message('import: task 42')
    .author('Alice', 'alice@example.com')
    .build()
)
outcome = client.upload(upload_request)
```

Builder 只创建 `DownloadRequest` / `UploadRequest`，不执行网络操作；Client 接收 `.build()` 的结果，并使用请求对象中的配置。

异步服务需要连续执行多个操作时，可用 `AsyncClient` 复用 Backend 和连接池：

```python
async with inmind_hub.AsyncClient(config) as async_client:
    first = await async_client.download_async('owner/dataset', 'main', './first')
    second = await async_client.download_async('owner/other-dataset', 'main', './second')
```

`AsyncClient` 会关闭自己创建的 Backend；通过 `backend=` 注入的 Backend 仍由调用方管理。

## 配置

### 从仓库 URL 解析配置

```python
config, repo = inmind_hub.parse_repo_url('http://admin:<token>@gitea.example.com/owner/dataset.git')

# repo == 'owner/dataset'
# config.base_url == 'http://gitea.example.com'
# config.token 来自 URL；也可用显式 token 参数覆盖
files = inmind_hub.download(config, repo, 'main', './dataset')
```

也支持不带凭证的 `http(s)://host/owner/repo.git` URL。原始 URL 不会保存在解析结果或错误信息中。

优先级：显式参数 > `INMIND_HUB_*` 环境变量 > 默认值。凭证（base_url / token）也支持环境变量默认值，
显式参数优先覆盖；注意环境变量对同机其他进程可见，生产环境建议显式传参。

| 环境变量 | 字段 | 默认值 |
|---|---|---|
| `INMIND_HUB_BASE_URL` | base_url | 无 |
| `INMIND_HUB_TOKEN` | token | 无 |
| `INMIND_HUB_MAX_WORKERS` | max_workers | 4 |
| `INMIND_HUB_CONNECT_TIMEOUT` | connect_timeout | 10 |
| `INMIND_HUB_READ_TIMEOUT` | read_timeout | 60 |
| `INMIND_HUB_DOWNLOAD_LOCK_TIMEOUT` | download_lock_timeout | 60（仅等待同目录下载锁） |
| `INMIND_HUB_MAX_RETRIES` | max_retries | 5 |
| `INMIND_HUB_BACKOFF_BASE` | backoff_base | 0.5 |
| `INMIND_HUB_BACKOFF_CAP` | backoff_cap | 8 |
| `INMIND_HUB_CHUNK_SIZE` | chunk_size | 262144 |
| `INMIND_HUB_LFS_UPLOAD_BATCH_SIZE` | lfs_upload_batch_size | 50（上传 Batch 对象数） |
| `INMIND_HUB_LFS_DOWNLOAD_BATCH_SIZE` | lfs_download_batch_size | 50（下载 Batch 对象数） |
| `INMIND_HUB_LFS_THRESHOLD` | lfs_threshold | 10485760（10 MiB） |
| `INMIND_HUB_LFS_USER_AGENT` | lfs_user_agent | `git-lfs/3.7.0 (inmind-hub basic transfer)` |
| `INMIND_HUB_RAW_USER_AGENT` | raw_user_agent | `git/2.40.0 (inmind-hub)` |
| `INMIND_HUB_LFS_FOLLOW_REDIRECTS` | lfs_follow_redirects | `true`（仅影响 LFS 实体下载；上传 PUT 禁跳是安全不变量，不可配置） |
| `INMIND_HUB_MAX_REDIRECT_HOPS` | max_redirect_hops | 5（上限 10） |
| `INMIND_HUB_HTTP_LOG` | http_log | `false`（开启内建脱敏 HTTP 日志：请求/响应 filter + 传输异常中间件，DEBUG 级） |
| `INMIND_HUB_VERIFY_REMOTE` | verify_remote | `off`（可选 `metadata/blob_content/full`；旧 `true→metadata`） |
| `INMIND_HUB_REUSE_IDENTICAL_COMMIT` | reuse_identical_commit | `false`（相同最终树复用已有 HEAD，不建提交/不推送/不核验） |
| `INMIND_HUB_HF_CHECKPOINTED_UPLOAD_OPTIMIZATION` | hf_checkpointed_upload_optimization | `false`（借鉴 Hugging Face 的可选分批检查点上传优化；仅内置 Gitea/Dulwich 生效） |
| `INMIND_HUB_CACHE_DIR` | cache_dir | 无（共享缓存根：普通大文件、按不可变提交缓存的文件树元数据，也是未指定 LFS 目录时的兼容回退） |
| `INMIND_HUB_CACHE_LFS_DIR` | cache_lfs_dir | 无（显式 LFS 对象缓存目录；只填写它时仅开启 LFS 缓存） |
| `INMIND_HUB_CACHE_SIZE_THRESHOLD` | cache_size_threshold | 1048576（1 MiB；只缓存严格大于该值的普通非 LFS 文件，须有 cache_dir） |
| `INMIND_HUB_HOSTS` | hosts | 无（格式：`域名=IP,...`） |

布尔环境变量接受 `1/true/yes/on` 与 `0/false/no/off`（大小写不敏感），其余取值报错；空白值视为未设置。

`max_retries` 是基础重试额度。流式 raw/LFS 下载仅将本次真实写入 `.part` 新最高位置的
净新增按 `chunk_size` 累计；自上次续期达到一个块的可重试失败可补满基础额度，累计重试
最多为 `2 * max_retries`，退避仍按累计次数递增。固定预算调用、`max_retries=0` 与上传重试
不受进展续期影响，详见[下载设计](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/02-download.md#m1-新增重试)。

### 内置 hosts

内网环境可将 Base URL 或 LFS `href` 中的域名固定映射到内网 IP，避免请求绕到外网：

```python
config = inmind_hub.HubConfig(
    base_url='https://inmind-ai.com',
    token='<personal-access-token>',
    hosts={'inmind-ai.com': '172.19.70.30'},
)
```

映射对 REST、Raw、Git、LFS 上传/下载及重定向统一生效。只替换 TCP 连接地址，URL、Host、HTTPS SNI 和证书校验仍使用原域名；
HTTP/HTTPS 分别沿用默认 80/443 或 URL 显式端口。命中映射后不查询系统 DNS，连接失败也不回退外网 DNS；未命中的域名保持原行为。

## 错误处理

所有 SDK 异常继承自 `inmind_hub.InmindHubError`；异常类以后端中立名称为主，旧 Gitea 名称保留兼容别名，携带固定文案、错误码与仓库相对路径，
绝不携带 URL、token 或响应正文；`to_dict()` 可跨 API 边界安全序列化。
`retryable` 属性提示传输层是否可重试（None = 由 status_code 推导）。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/dev/implementation-plan.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/dev/implementation-plan.md) | 总体实施计划与决策记录（D1-D10） |
| [docs/01-architecture.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/01-architecture.md) | 分层、同步/异步模型、包结构、配置、Provider 接口 |
| [docs/02-download.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/02-download.md) | 下载流程、并发模型、续传与重试、进度上报 |
| [docs/03-upload.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/03-upload.md) | 上传流程、LFS 去重、并发 PUT、Committer 提交 |
| [docs/04-performance.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/04-performance.md) | 性能参数表、退避公式、与 hf/ms 对照 |
| [docs/05-portability.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/05-portability.md) | 标准/私有协议边界、GitLab 适配映射 |
| [docs/06-roadmap.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/06-roadmap.md) | M0-M4 里程碑、测试策略 |
| [docs/07-open-questions.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/07-open-questions.md) | 开放问题确认状态 |
| [docs/08-gitless-upload.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/08-gitless-upload.md) | 无 git 二进制上传方案评估（dulwich vs ChangeFiles API） |
| [docs/dev/commit-plan.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/dev/commit-plan.md) | 提交计划（C01-C20），当前进度以该文档为准 |
| [docs/10-release-checks.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/10-release-checks.md) | CI、覆盖率、构建安装检查与手动 e2e 发布门禁 |
| [docs/11-public-api.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/11-public-api.md) | 公开 API、全部参数、返回值、配置、进度与异常参考 |
| [docs/12-roadmap.md](https://github.com/buaafuyujian/inmind-hub/blob/main/docs/12-roadmap.md) | 当前实现边界、后续分阶段方案、收益代价与验收标准 |

版本变更记录见 [CHANGELOG.md](https://github.com/buaafuyujian/inmind-hub/blob/main/CHANGELOG.md)。

## 路线图

- **M0 骨架抽离**：包结构 + httpx 异步核心平移 + 双入口，行为不变。
- **M1 下载性能**：文件级并发、指数退避重试、Range 断点续传、TransferHandle。
- **M2 上传性能 + 无 git 提交**：dulwich spike、并发 PUT、Committer。
- **M3 Provider 收口**：Gitea 收口，GitLab 适配验证接口设计。
- **M4 Label Studio 切换**：依赖引入 + 薄适配 + 回归。

## 许可证

[Apache-2.0](https://github.com/buaafuyujian/inmind-hub/blob/main/LICENSE)，版权所有 (c) 2026 buaafuyujian。
