# 公开 API 参考

本文档说明 `inmind_hub` 包级公开接口、参数用途、返回值和常见约束。示例中的 `Path` 来自
`pathlib.Path`。当前版本为 0.x，接口以本文件和实际函数签名为准。

## 1. 接口总览

### 函数式 API

| 接口 | 作用 | 返回类型 |
| --- | --- | --- |
| `download()` | 同步下载分支的完整文件树或指定文件 | `DownloadResult`（`list[DownloadedFile]` 子类） |
| `download_async()` | 异步下载分支的完整文件树或指定文件 | `DownloadResult`（`list[DownloadedFile]` 子类） |
| `upload()` | 同步上传文件映射，支持 commit、overlay 与 orphan | `UploadOutcome` |
| `upload_async()` | 异步上传文件映射，支持 commit、overlay 与 orphan | `UploadOutcome` |
| `upload_directory()` | 同步递归上传本地目录 | `UploadOutcome` |
| `upload_directory_async()` | 异步递归上传本地目录 | `UploadOutcome` |

### Client API

`Client` 保存一个默认 `HubConfig`，提供与上述函数对应的六个方法。普通参数形态使用 Client 配置；
请求对象形态使用请求对象中的配置。

### Builder API

| 类型 | 作用 | `build()` 返回类型 |
| --- | --- | --- |
| `DownloadBuilder` | 链式设置下载参数 | `DownloadRequest` |
| `UploadBuilder` | 链式设置文件映射或目录上传参数 | `UploadRequest` |

Builder 只创建请求对象，不执行网络操作；将 `.build()` 的结果传给 Client 或包级函数执行。

### 重要约定

- `repo` 使用 `owner/name` 格式，例如 `owner/dataset`。
- 下载的 `branch` 是分支名称。SDK 会先固定分支当前 HEAD，再下载同一提交快照。
- `mode='commit'`（默认）把上传清单作为完整新文件树发布，未包含的旧文件从当前版本删除，历史保留；
  `mode='overlay'` 覆盖同名、增加新文件并保留未选择的旧文件与历史；`mode='orphan'` 把完整清单发布为
  无父新根，适用于任意分支，成功后目标任务分支不再可达旧历史。三种模式都保留快照旧头比对与并发冲突保护。
- 所有下载/上传入口都支持可选 `continue_on_file_error: bool = False`（Builder 为
  `.continue_on_file_error(enabled=True)`）。默认关闭保持快速失败；开启后单个文件在原有重试耗尽或判定为
  不可重试时只记入返回结果的 `failures` 并跳过，其余文件继续完成，整次调用按正常流程发布/提交，不抛文件级异常。
  全量下载与上传的 `commit`/`overlay`/`orphan` 在全部文件失败时仍分别执行正常空树/无变动提交语义。
- 同步函数不能在已经运行的事件循环中调用；Web 服务、notebook 等环境使用异步接口。
- 仓库路径使用 `/` 分隔，不使用本地操作系统的路径分隔符。
- 复杂调用优先使用请求对象；现有函数、Client 和 Builder 保持稳定，不再增加新的调用形态。

## 2. 配置：`HubConfig`

### 2.1 创建配置

```python
import inmind_hub

config = inmind_hub.HubConfig(
    base_url='https://gitea.example.com',
    token='<personal-access-token>',
    max_workers=4,
)
```

所有字段都可以先保持 `None`。上传或下载时，SDK 自动执行 `resolve()`，按以下优先级补全：

**显式参数 > `INMIND_HUB_*` 环境变量 > 默认值**。

也可以手动解析：

```python
resolved = config.resolve()
```

`resolve(env=None)` 的 `env` 是可选的键值映射，默认读取 `os.environ`；返回新的 `HubConfig`，不修改原对象。

### 2.2 配置参数

| 参数 | 类型 | 默认值 | 环境变量 | 用途 |
| --- | --- | --- | --- | --- |
| `base_url` | `str \| None` | `None` | `INMIND_HUB_BASE_URL` | Gitea 服务根地址，例如 `https://gitea.example.com`；实际使用时必须提供 |
| `token` | `str \| None` | `None` | `INMIND_HUB_TOKEN` | 仓库访问令牌；公开仓库匿名访问时可为 `None`，私有仓库或上传通常必须提供 |
| `max_workers` | `int \| None` | `4` | `INMIND_HUB_MAX_WORKERS` | 文件级并发数；`1` 为串行，大于 `1` 为并发，最小为 `1` |
| `connect_timeout` | `float \| None` | `10.0` | `INMIND_HUB_CONNECT_TIMEOUT` | 建立连接的超时时间，单位秒，最小 `0.001` |
| `read_timeout` | `float \| None` | `60.0` | `INMIND_HUB_READ_TIMEOUT` | 读取响应的超时时间，单位秒，最小 `0.001` |
| `download_replace_retry_timeout` | `float \| None` | `1.0` | `INMIND_HUB_DOWNLOAD_REPLACE_RETRY_TIMEOUT` | 下载最终 `os.replace` 的总重试预算，单位秒，最小 `0.0`；`0` 只尝试一次。捕获 `Exception`、耗尽原样上抛；成功路径只调用一次，等待不删除旧目标或重做下载，之后仍沿用原有备份恢复。独立于网络 `max_retries`，对普通文件、LFS 实体、续传收尾及缓存复制后的最终替换生效 |
| `max_retries` | `int \| None` | `5` | `INMIND_HUB_MAX_RETRIES` | 可重试失败的基础重试次数；`0` 表示不自动重试。仅流式 raw/LFS 下载有合格落盘进展时可补满基础额度，累计重试最多 `2 * max_retries`，详见[下载重试说明](02-download.md#m1-新增重试) |
| `backoff_base` | `float \| None` | `0.5` | `INMIND_HUB_BACKOFF_BASE` | 指数退避的基础秒数，最小 `0.0` |
| `backoff_cap` | `float \| None` | `8.0` | `INMIND_HUB_BACKOFF_CAP` | 单次退避等待的上限秒数，最小 `0.001` |
| `chunk_size` | `int \| None` | `262144` | `INMIND_HUB_CHUNK_SIZE` | 流式读取和写入的块大小，也是流式下载按净新增进展续期的累计门槛，单位字节，最小 `1` |
| `lfs_upload_batch_size` | `int \| None` | `50` | `INMIND_HUB_LFS_UPLOAD_BATCH_SIZE` | 上传方向每次 Git LFS upload Batch 包含的对象数，最小 `1` |
| `lfs_download_batch_size` | `int \| None` | `50` | `INMIND_HUB_LFS_DOWNLOAD_BATCH_SIZE` | 下载方向每次 Git LFS download Batch 包含的不同 OID 数，最小 `1` |
| `lfs_threshold` | `int \| None` | `10485760` | `INMIND_HUB_LFS_THRESHOLD` | 未命中 LFS pattern 时，达到该字节数的文件也按 LFS 处理；默认 10 MiB |
| `lfs_user_agent` | `str \| None` | `git-lfs/3.7.0 (inmind-hub basic transfer)` | `INMIND_HUB_LFS_USER_AGENT` | LFS 请求的 User-Agent；不能为空 |
| `raw_user_agent` | `str \| None` | `git/2.40.0 (inmind-hub)` | `INMIND_HUB_RAW_USER_AGENT` | 普通文件 raw 下载请求的 User-Agent；不能为空 |
| `lfs_follow_redirects` | `bool \| None` | `True` | `INMIND_HUB_LFS_FOLLOW_REDIRECTS` | 是否允许 LFS 实体下载按安全规则跟随重定向；上传 PUT 始终禁止跟随 |
| `max_redirect_hops` | `int \| None` | `5` | `INMIND_HUB_MAX_REDIRECT_HOPS` | LFS 下载最多跟随的重定向跳数，范围 `1` 到 `10` |
| `http_log` | `bool \| None` | `False` | `INMIND_HUB_HTTP_LOG` | 是否启用 DEBUG 级脱敏 HTTP 日志；不会记录 token 或敏感请求头 |
| `verify_remote` | `bool \| RemoteVerifyLevel \| None` | `OFF` | `INMIND_HUB_VERIFY_REMOTE` | 上传后核验深度；`resolve()` 后为枚举，旧 `True→METADATA`、`False→OFF` |
| `single_file_download_mode` | `SingleFileDownloadMode \| None` | `RESUMABLE` | `INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE` | 单个未完成文件的落盘模式：`RESUMABLE` 保留固定碎片以支持跨调用续传；`ISOLATED` 每次下载调用使用独享临时文件，同调用重试仍续写，最终失败或取消清理，不再跨调用续传。两种模式校验通过后的最终替换都在直接覆盖失败时尝试备份恢复 |
| `reuse_identical_commit` | `bool \| None` | `False` | `INMIND_HUB_REUSE_IDENTICAL_COMMIT` | 开启后，内置提交器发现最终完整树与目标 HEAD 相同则复用已有提交，不建提交/不推送/不核验 |
| `hf_checkpointed_upload_optimization` | `bool \| None` | `False` | `INMIND_HUB_HF_CHECKPOINTED_UPLOAD_OPTIMIZATION` | 借鉴 Hugging Face 的可选分批检查点上传优化。开启后所有上传入口在内置 Gitea/Dulwich 提交器下逐批扫描、上传并直接提交到目标分支；支持 `commit`/`overlay`，`orphan` 与该开关互斥并在写入前拒绝。失败保留已成功批次，重跑按远端内容跳过已完成文件。自定义提交器自动回退单提交。无临时引用或任务标识 |
| `cache_dir` | `str \| Path \| None` | `None` | `INMIND_HUB_CACHE_DIR` | 共享缓存根：普通大文件目录，同时保存按仓库／提交隔离的完整文件树元数据（完整列树后原子写入；损坏视为未命中，不保存 URL/凭证，不替代内容哈希校验）；也是 `cache_lfs_dir` 未设置时的 LFS 兼容回退目录。None=不启用磁盘列树缓存与普通缓存（仅设 `cache_lfs_dir` 时只开 LFS） |
| `cache_lfs_dir` | `str \| Path \| None` | `None` | `INMIND_HUB_CACHE_LFS_DIR` | 显式 LFS 对象缓存目录；只填写它不启用普通文件缓存 |
| `cache_size_threshold` | `int \| None` | `1048576` | `INMIND_HUB_CACHE_SIZE_THRESHOLD` | 普通非 LFS 文件的缓存阈值（字节），严格 `size > threshold`；`0` 缓存所有非空普通文件。显式设置非默认值但无 `cache_dir` 报错 |
| `lfs_patterns` | `tuple[str, ...] \| None` | `None` | 无 | 追加的 Git LFS 路径模式；`None` 只用内置模板，提供元组时追加在内置模板之后 |

布尔环境变量接受 `1/true/yes/on` 和 `0/false/no/off`，不区分大小写。`INMIND_HUB_VERIFY_REMOTE`
另接受 `metadata/blob_content/full`，旧 `true` 映射 `METADATA`、`false` 映射 `OFF`；空白视为未设置。
`INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE` 接受 `resumable`／`isolated`，忽略大小写和首尾空白；
代码中传 `inmind_hub.SingleFileDownloadMode.RESUMABLE` 或 `.ISOLATED`，不把原始字符串作为正式 Python 用法。
显式参数优先于环境变量，具体行为见[单文件落盘模式与可靠替换](02-download.md#单文件落盘模式与可靠替换)。

### 2.3 配置相关属性

```python
patterns = config.effective_lfs_patterns
```

`effective_lfs_patterns` 返回实际生效的 LFS pattern 元组，即内置模板加上 `lfs_patterns` 中的追加项。

### 2.4 从仓库 URL 解析：`parse_repo_url`

```python
config, repo = inmind_hub.parse_repo_url('http://admin:<token>@gitea.example.com/owner/dataset.git')
```

| 参数 | 类型 | 必填 | 默认值 | 用途 |
| --- | --- | --- | --- | --- |
| `url` | `str` | 是 | 无 | Git HTTP(S) 仓库地址；最后两个路径段必须是 `owner/repo`，`.git` 后缀可选 |
| `token` | `str \| None` | 否 | `None` | 显式访问令牌；提供时覆盖 URL userinfo 中的密码 |

返回 `tuple[HubConfig, str]`，分别为配置和 `owner/repo`。URL 中的用户名被忽略，密码作为
Token；服务子路径会保留在 `base_url` 中，例如 `https://host/root/owner/repo.git` 对应
`base_url='https://host/root'`。

```python
# 无内嵌凭证时，可单独传入 Token
config, repo = inmind_hub.parse_repo_url(
    'https://gitea.example.com/owner/dataset.git',
    token='<personal-access-token>',
)

files = inmind_hub.download(config, repo, 'main', './dataset')
```

仅支持 `http` 和 `https`，不允许 query 或 fragment。原始 URL 不会保存在返回值中，解析错误
也不会回显 URL 或其中的凭证。

## 3. 下载 API

### 3.1 `download`

```python
download(
    config,
    repo=None,
    branch=None,
    directory=None,
    paths=None,
    progress=None,
    *,
    provider=None,
) -> list[DownloadedFile]
```

同步下载指定分支。`config` 既可以传 `HubConfig`，也可以单独传一个 `DownloadRequest`。

```python
files = inmind_hub.download(
    config,
    repo='owner/dataset',
    branch='main',
    directory='./dataset',
)
```

### 3.2 `download_async`

参数和返回值与 `download()` 相同，区别在于需要 `await`：

```python
files = await inmind_hub.download_async(
    config,
    repo='owner/dataset',
    branch='main',
    directory='./dataset',
)
```

### 全量精确同步与部分增量更新

- **`paths=None`（默认）是强制全量**：目标目录是当前 commit 可下载普通文件树的镜像。新内容先
  校验到 `.inmind_hub/sync/staging`，发布时以远端为准覆盖类型冲突、删除远端已不存在的内容及
  其他非远端项，只保留顶层 `.inmind_hub`；远端可下载树为空时清掉全部仓库内容并写入空清单。
- **全量会删除未跟踪文件、用户修改过的旧文件、符号链接、空目录、残留碎片和 `.git` 等全部
  非远端内容，不提供冲突停止或危险目录保护。** 调用方必须只把专用数据目录作为目标；该破坏性
  行为是默认契约，不依赖 `cache_dir` 或 manifest 是否启用。
- **显式 `paths=[...]` 是增量保留**：只写选中普通文件并更新/累积当前 commit 清单，不删除
  未选择文件或其他本地内容；`paths=[]` 不下载也不清理。
- 开启 `continue_on_file_error=True` 后，显式路径中失败的路径保留原有本地文件、不写入新清单记录，
  其他成功路径照常落盘并合并写回清单；路径不存在也作为该路径失败继续其余路径。全量 `paths=None`
  的文件级失败视为该文件不存在：其他成功项照常经暂存事务发布并清理失败路径旧内容及非期望内容，
  清单只记录成功项；全部失败时正式目录只保留 `.inmind_hub` 与空清单。参数/认证/发布事务等非文件级
  全局错误仍直接抛出，见 [02 下载设计](02-download.md#文件级容错-continue_on_file_error)。
- 全量对同 commit 已核验且类型、内容未变的正式文件不重复下载；只暂存缺失或需替换的文件。
  传输/校验失败或下载阶段取消时正式目录不变。进入发布后使用内部恢复日志向前完成；日志或
  暂存损坏、系统拒绝删除等情况会报错，不把不完整目录视为成功。
- `download`、`download_async`、Client、Builder 与 CLI 共用上述语义；当前不暴露额外模式参数。

下载成功后会在目标目录写入 `.inmind_hub/manifest.json`。同一 commit 的后续下载会逐个
校验已有文件，匹配时跳过网络传输；校验失败会正常重下。当前清单版本为 3：普通文件核对
大小、SHA-256 与 Git blob 身份；LFS 文件分别核对本地实体大小/SHA-256（等于 OID）和
pointer 原文相对当前 Provider Git blob SHA 的身份。清单不保存下载服务地址、签名 URL/
查询参数或凭证，只保存 LFS pointer 协议原文作为身份证明。`.inmind_hub/` 是元数据保留
目录，manifest 损坏时忽略并重建。版本 1/2 不会因本地文件仍在而继续复用，升级后需要
重新校验或下载一次。清单按同目录、同 commit 累积：`paths` 只选择部分文件时只更新
本次成功路径，不删除其他路径已有记录；保留下来的记录下次仍重新校验，本次失败不写回。

Gitea Provider 会提供 Git blob SHA，普通文件在落盘前按 Git blob 格式校验 SHA-1/SHA-256。
续传使用完整 Content-Range 校验；Content-Length 若存在必须等于本次剩余字节数，内容编码必须
为 identity 或省略。保存了强 ETag 的碎片只有在 206 返回相同 ETag 时才继续拼接，弱 ETag 不用于
`If-Range`。

### 3.3 下载参数

| 参数 | 类型 | 必填 | 默认值 | 用途 |
| --- | --- | --- | --- | --- |
| `config` | `HubConfig \| DownloadRequest` | 是 | 无 | 传输配置，或包含全部下载参数的请求对象 |
| `repo` | `str` | 使用 `HubConfig` 时必填 | `None` | 仓库全名，格式为 `owner/name` |
| `branch` | `str` | 使用 `HubConfig` 时必填 | `None` | 要下载的分支名称；不需要调用方提供 commit SHA |
| `directory` | `str \| Path` | 使用 `HubConfig` 时必填 | `None` | 本地下载目录；不存在时自动创建，仓库目录树在该目录下恢复 |
| `paths` | `Iterable[str] \| None` | 否 | `None` | 只下载指定仓库相对路径；`None` 下载完整文件树，空列表不下载文件 |
| `continue_on_file_error` | `bool` | 否 | `False` | 文件级最终失败记录到返回结果并跳过；非 bool 抛 `TypeError` |
| `progress` | `TransferHandle \| None` | 否 | `None` | 进度观测句柄；`None` 时使用下载器内部私有句柄，不向调用方暴露 |
| `provider` | `RepoBackend \| None` | 否 | `None` | 高级后端注入点；`None` 时自动创建 `GiteaBackend`，自定义后端需实现下载所需协议 |

`paths` 示例：

```python
files = inmind_hub.download(
    config,
    'owner/dataset',
    'main',
    './dataset',
    paths=['README.md', 'images/a.jpg'],
)
```

注意事项：

- `paths` 中必须是仓库内的普通文件相对路径，不能是目录、绝对路径或包含 `..` 的路径。
- 重复路径只下载一次；结果顺序与首次出现的路径顺序一致。
- 文件不存在或路径指向目录时抛出仓库文件错误。
- `paths=None` 按强制全量精确镜像处理且会删除非远端内容；只需更新部分文件时使用显式 `paths`。
- 传入自定义 `provider` 后，其生命周期由调用方管理；默认创建的 Provider 由 SDK 自动关闭。

## 4. 文件映射上传 API

### 4.1 `upload`

```python
upload(
    config,
    repo=None,
    branch=None,
    files=None,
    *,
    message=None,
    author_name=None,
    author_email=None,
    mode=None,
    policy=None,
    gitattributes_content=None,
    gitignore_content=None,
    committer=None,
    progress=None,
    backend=None,
    continue_on_file_error=False,
) -> UploadOutcome
```

同步上传 `{仓库相对路径: 本地文件}` 映射。`config` 也可以是单独的 `UploadRequest`。

```python
from pathlib import Path

outcome = inmind_hub.upload(
    config,
    repo='owner/dataset',
    branch='import-task-42',
    files={
        'README.md': Path('./local/README.md'),
        'images/a.jpg': Path('./local/a.jpg'),
    },
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)
```

### 4.2 `upload_async`

参数和返回值与 `upload()` 相同，使用时需要 `await`：

```python
outcome = await inmind_hub.upload_async(
    config,
    'owner/dataset',
    'import-task-42',
    {'README.md': Path('./local/README.md')},
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)
```

### 4.3 上传参数

| 参数 | 类型 | 必填 | 默认值 | 用途 |
| --- | --- | --- | --- | --- |
| `config` | `HubConfig \| UploadRequest` | 是 | 无 | 传输配置，或包含全部上传参数的请求对象 |
| `repo` | `str` | 使用 `HubConfig` 时必填 | `None` | 目标仓库全名，格式为 `owner/name` |
| `branch` | `str` | 使用 `HubConfig` 时必填 | `None` | 目标分支；分支不存在时创建新分支 |
| `files` | `Mapping[str, Path] \| Iterable[tuple[str, Path]]` | 使用 `HubConfig` 时必填 | `None` | 上传文件清单；键或元组首项是仓库相对路径，另一项是本地文件路径 |
| `message` | `str` | 是 | `None` | Git 提交信息 |
| `author_name` | `str` | 是 | `None` | Git 提交作者名称 |
| `author_email` | `str` | 是 | `None` | Git 提交作者邮箱 |
| `mode` | `str \| UploadMode` | 否 | `UploadMode.COMMIT`（`'commit'`） | 支持 `'commit'`、`'overlay'`、`'orphan'` 及对应枚举；省略时发布完整新版本并保留历史 |
| `policy` | `GitattributesPolicy \| None` | 否 | `None`，实际按 `AUTO` | `.gitattributes` 生成策略，详见第 10 节 |
| `gitattributes_content` | `bytes \| None` | `CUSTOM` 策略时必填 | `None` | 自定义 `.gitattributes` 的完整字节内容；仅 `CUSTOM` 策略使用 |
| `committer` | `Committer \| None` | 否 | `None` | 高级提交器注入点；`None` 时使用默认 Dulwich 提交器 |
| `progress` | `TransferHandle \| None` | 否 | `None` | LFS 实体上传进度句柄；普通非 LFS 文件不产生网络上传进度事件 |
| `backend` | `HubBackend \| None` | 否 | `None` | 高级完整后端注入点；`None` 时自动创建 `GiteaBackend` |
| `continue_on_file_error` | `bool` | 否 | `False` | 文件级最终失败记入 `UploadOutcome.failures` 并跳过，其他成功项按正常模式提交；非 bool 抛 `TypeError` |

`files` 也接受元组列表：

```python
files = [
    ('README.md', Path('./local/README.md')),
    ('images/a.jpg', Path('./local/a.jpg')),
]
```

注意事项：

- 文件清单不能为空，本地路径必须是存在的普通文件。
- 仓库路径必须是合法的相对路径，不允许路径逃逸、重复路径或 `.git` 路径段。
- `mode='commit'` 不删除仓库历史：已有分支仍以当前 HEAD 为父提交，只是清单外旧文件不再出现在当前版本。
- `mode='overlay'` 通过 base tree 引用旧对象，不要求下载整个仓库。Gitea 递归 tree 被截断时
  会显式失败；AUTO 属性策略保留旧 `.gitattributes` 行并追加缺失规则。自定义 Committer
  必须通过 `supports_mode('overlay')` 明确声明支持，否则在上传前报错。
- `mode='orphan'` 在上传清单之外不读取旧树、不继承旧属性、不复用相同树的旧提交；已有分支也创建无父新根。
  写入前需由 Committer 通过 `supports_mode('orphan')` 声明支持，内置 Dulwich 已支持。服务端必须允许
  对该分支做非快进更新，分支保护仍可拒绝；旧对象何时回收由服务端决定。它不能与
  `hf_checkpointed_upload_optimization=True` 同时使用。
- 目标分支不存在或仓库为空时，`commit`、`overlay`、`orphan` 都从无父根提交开始；默认分支允许使用三种模式。
- `UploadOutcome.commit_sha` 是本次新提交；`orphan` 没有父提交，所以 `base_commit` 为 `None`，即使目标分支
  原本已存在，`branch_created` 仍为 `False`。
- 自定义 `backend` 的生命周期由调用方管理。
- `continue_on_file_error=True` 时，扫描/读取失败、单对象 PUT/verify 最终失败、共享上传 Batch 临时错误
  重试耗尽均只影响对应文件并继续其余文件；失败项视为没上传，不进入本次提交，`commit`/`orphan` 仍以成功项
  作为正常完整新树（全失败提交空树且不生成 `.gitattributes`），`overlay` 已存在分支全失败产生树不变的新提交，
  目标分支不存在时创建空树根提交；`reuse_identical_commit=True` 按既有选项复用旧 HEAD。提交/推送、
  认证权限、Batch 结构协议与最终核验等全局错误仍照常抛出。详见 [03 上传设计](03-upload.md#文件级容错-continue_on_file_error)。

### 4.4 `UploadMode`

`UploadMode` 是字符串枚举，成员及语义：

| 枚举 | 字符串 | 文件范围 | 历史 |
| --- | --- | --- | --- |
| `UploadMode.COMMIT`（默认） | `'commit'` | 上传清单是完整新树，未列出的旧文件从当前版本删除 | 已存在分支保留历史，新提交以目标 HEAD 为父 |
| `UploadMode.OVERLAY` | `'overlay'` | 只新增或覆盖清单路径，保留其他远端文件 | 已存在分支保留历史，新提交以目标 HEAD 为父 |
| `UploadMode.ORPHAN` | `'orphan'` | 上传清单是完整新树 | 始终创建无父新根，目标任务分支旧历史不再可达 |

旧字符串 `'replace'`、`'merge'` 及旧枚举成员已被直接移除，不再接受；分别改用 `commit`、`overlay`。

以下三种写法等价：

```python
# 省略 mode：默认 commit，发布完整新版本并保留历史
outcome = inmind_hub.upload(
    config,
    'owner/dataset',
    'import-task-42',
    files,
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
)

# 字符串形式
outcome = inmind_hub.upload(
    config,
    'owner/dataset',
    'import-task-42',
    files,
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)

# 枚举形式（也可显式选择 UploadMode.OVERLAY 或 UploadMode.ORPHAN）
outcome = inmind_hub.upload(
    config,
    'owner/dataset',
    'import-task-42',
    files,
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
    mode=inmind_hub.UploadMode.COMMIT,
)
```

## 5. 目录上传 API

### 5.1 `upload_directory`

```python
upload_directory(
    config,
    repo,
    branch,
    directory,
    *,
    message,
    author_name,
    author_email,
    mode=UploadMode.COMMIT,
    policy=None,
    gitattributes_content=None,
    committer=None,
    progress=None,
    backend=None,
    continue_on_file_error=False,
) -> UploadOutcome
```

递归收集 `directory` 中未被 `.gitignore` 忽略的文件，并以其相对 `directory` 的 POSIX 路径作为仓库路径。
优先使用目录已有的 `.gitignore`；不存在时根据 `gitignore_content` 生成，未提供参数时生成内置默认规则。

```python
outcome = inmind_hub.upload_directory(
    config,
    'owner/dataset',
    'import-task-42',
    './upload_data',
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)
```

例如本地文件 `./upload_data/images/a.jpg` 会写入仓库的 `images/a.jpg`。

### 5.2 `upload_directory_async`

参数与 `upload_directory()` 相同，使用时需要 `await`：

```python
outcome = await inmind_hub.upload_directory_async(
    config,
    'owner/dataset',
    'import-task-42',
    './upload_data',
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)
```

### 5.3 目录上传参数

| 参数 | 类型 | 必填 | 默认值 | 用途 |
| --- | --- | --- | --- | --- |
| `config` | `HubConfig` | 是 | 无 | 传输配置；目录上传入口不接收 `UploadRequest` |
| `repo` | `str` | 是 | 无 | 目标仓库全名 |
| `branch` | `str` | 是 | 无 | 目标分支名称 |
| `directory` | `str \| Path` | 是 | 无 | 待上传的本地目录；递归收集其中的普通文件 |
| `message` | `str` | 是 | 无 | Git 提交信息 |
| `author_name` | `str` | 是 | 无 | Git 提交作者名称 |
| `author_email` | `str` | 是 | 无 | Git 提交作者邮箱 |
| `mode` | `str \| UploadMode` | 否 | `UploadMode.COMMIT`（`'commit'`） | 上传模式；字符串和枚举均可，省略时按 commit 处理 |
| `policy` | `GitattributesPolicy \| None` | 否 | `None`，实际按 `AUTO` | `.gitattributes` 生成策略 |
| `gitattributes_content` | `bytes \| None` | `CUSTOM` 时必填 | `None` | 自定义 `.gitattributes` 内容 |
| `gitignore_content` | `str \| bytes \| None` | 否 | `None` | 目录无 `.gitignore` 时生成的自定义内容；已有文件优先 |
| `committer` | `Committer \| None` | 否 | `None` | 自定义提交器 |
| `progress` | `TransferHandle \| None` | 否 | `None` | LFS 上传进度句柄 |
| `backend` | `HubBackend \| None` | 否 | `None` | 自定义完整后端 |
| `continue_on_file_error` | `bool` | 否 | `False` | 单文件最终失败记入结果并跳过，成功项正常提交 |

`directory` 不存在、不是目录或不包含任何文件时抛出 `ValueError`。空目录不会被用于清空分支。

## 6. `Client`

### 6.1 构造方法

```python
client = inmind_hub.Client(config)
```

| 参数 | 类型 | 必填 | 用途 |
| --- | --- | --- | --- |
| `config` | `HubConfig` | 是 | 后续所有方法复用的配置，可通过 `client.config` 读取 |

### 6.2 方法列表

| 方法 | 对应包级函数 | 参数差异 |
| --- | --- | --- |
| `client.download(...)` | `download(...)` | 普通参数形态不传 `config`；也可传 `DownloadRequest` |
| `client.download_async(...)` | `download_async(...)` | 同上，需要 `await` |
| `client.upload(...)` | `upload(...)` | 普通参数形态不传 `config`；也可传 `UploadRequest` |
| `client.upload_async(...)` | `upload_async(...)` | 同上，需要 `await` |
| `client.upload_directory(...)` | `upload_directory(...)` | 不传 `config`，其余参数相同 |
| `client.upload_directory_async(...)` | `upload_directory_async(...)` | 不传 `config`，其余参数相同，需要 `await` |

Client 普通参数形态的必填项和默认值与上述函数表一致。请求对象形态直接调用
`client.download(download_request)`、`client.upload(upload_request)` 及对应异步方法。

传入请求对象时，`request.config` 覆盖 `client.config`，且不得再传 `repo`、`branch`、`files`
等其他参数。Client 不直接接收 Builder，只接收 Builder 调用 `.build()` 后生成的请求对象。

```python
client = inmind_hub.Client(config)

# 部分下载
files = client.download(
    'owner/dataset',
    'main',
    './dataset',
    paths=['README.md'],
)

# 目录上传
outcome = client.upload_directory(
    'owner/dataset',
    'import-task-42',
    './upload_data',
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)
```

### 6.3 `AsyncClient`：跨操作复用连接

```python
async with inmind_hub.AsyncClient(config) as client:
    files = await client.download_async('owner/dataset', 'main', './dataset')
```

`AsyncClient` 提供 `download_async()`、`upload_async()` 和 `upload_directory_async()`，参数与
包级异步函数一致，但普通参数形态不传 `config`。首次普通操作懒创建并复用 `GiteaBackend`，
退出上下文时关闭。也可通过 `AsyncClient(config, backend=backend)` 注入 Backend；此时 Backend
由调用方关闭。请求对象形态继续使用请求中的独立配置，不强制复用客户端 Backend。

## 7. 请求对象

请求对象是不可变 dataclass，适合在任务队列、服务层或复杂调用中集中保存参数。

### 7.1 `DownloadRequest`

```python
request = inmind_hub.DownloadRequest(
    config=config,
    repo='owner/dataset',
    branch='main',
    directory='./dataset',
    paths=['README.md'],
)
files = inmind_hub.download(request)
# 或：files = await inmind_hub.download_async(request)
```

| 字段 | 类型 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `config` | `HubConfig` | 必填 | 下载配置 |
| `repo` | `str` | 必填 | 仓库全名 |
| `branch` | `str` | 必填 | 下载分支 |
| `directory` | `str \| Path` | 必填 | 本地下载目录 |
| `paths` | `Iterable[str] \| None` | `None` | 部分下载路径；`None` 下载完整文件树 |
| `progress` | `TransferHandle \| None` | `None` | 下载进度句柄 |
| `provider` | `RepoBackend \| None` | `None` | 自定义下载后端 |
| `continue_on_file_error` | `bool` | `False` | 文件级失败记录并跳过；通过请求对象调用时不得再作为额外参数传入 |

### 7.2 `UploadRequest`

```python
request = inmind_hub.UploadRequest(
    config=config,
    repo='owner/dataset',
    branch='import-task-42',
    files={'README.md': Path('./local/README.md')},
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
)
outcome = inmind_hub.upload(request)
# 或：outcome = await inmind_hub.upload_async(request)
```

| 字段 | 类型 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `config` | `HubConfig` | 必填 | 上传配置 |
| `repo` | `str` | 必填 | 目标仓库全名 |
| `branch` | `str` | 必填 | 目标分支 |
| `files` | `Mapping[str, Path] \| Iterable[tuple[str, Path]]` | 必填 | 完整上传文件清单 |
| `message` | `str` | 必填 | Git 提交信息 |
| `author_name` | `str` | 必填 | Git 提交作者名称 |
| `author_email` | `str` | 必填 | Git 提交作者邮箱 |
| `mode` | `str \| UploadMode` | `UploadMode.COMMIT` | 支持 `'commit'`、`'overlay'`、`'orphan'` 及对应枚举 |
| `policy` | `GitattributesPolicy` | `GitattributesPolicy.AUTO` | `.gitattributes` 生成策略 |
| `gitattributes_content` | `bytes \| None` | `None` | 自定义 `.gitattributes` 内容 |
| `committer` | `Committer \| None` | `None` | 自定义提交器 |
| `progress` | `TransferHandle \| None` | `None` | LFS 上传进度句柄 |
| `backend` | `HubBackend \| None` | `None` | 自定义完整后端 |
| `continue_on_file_error` | `bool` | `False` | 文件级失败记录并跳过；通过请求对象调用时不得再作为额外参数传入 |

向包级函数或 Client 传入请求对象后，不得再传 `repo`、`branch`、`progress` 等其他参数，否则抛出
`TypeError`。Client 使用请求对象内的 `config`，而不是 `client.config`。

## 8. 链式构建：Builder

Builder 是可变的参数收集器，每个链式方法返回当前 Builder；`.build()` 创建不可变请求对象。
Builder 不执行上传、下载或其他网络操作。

### 8.1 `DownloadBuilder`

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
# 或：files = inmind_hub.download(request)
# 或：files = await client.download_async(request)
```

构造参数 `config: HubConfig | None = None` 可在创建时提供，也可通过 `.config()` 设置。
`.build()` 时必须已经提供配置。

| 方法 | 参数 | 用途 |
| --- | --- | --- |
| `config(config)` | `HubConfig` | 设置请求使用的配置；重复调用时后设置的值覆盖先前值 |
| `repo(repo)` | `str` | 设置 `owner/name` 格式的仓库全名 |
| `branch(branch)` | `str` | 设置下载分支 |
| `directory(directory)` | `str \| Path` | 设置本地下载目录 |
| `paths(paths)` | `Iterable[str]` | 设置部分下载路径；不调用时下载完整文件树 |
| `progress(progress)` | `TransferHandle` | 设置下载进度句柄 |
| `provider(provider)` | `RepoBackend` | 设置自定义下载后端 |
| `continue_on_file_error(enabled=True)` | `bool` | 设置文件级容错开关；不调用为 `False` |
| `build()` | 无 | 校验必填字段并返回 `DownloadRequest` |

### 8.2 `UploadBuilder`：文件映射

```python
request = (
    inmind_hub.UploadBuilder(config)
    .repo('owner/dataset')
    .branch('import-task-42')
    .files({'README.md': Path('./local/README.md')})
    .message('Import dataset')
    .author('Alice', 'alice@example.com')
    .mode(inmind_hub.UploadMode.COMMIT)  # 可省略，默认 commit
    .build()
)

outcome = client.upload(request)
# 或：outcome = inmind_hub.upload(request)
# 或：outcome = await client.upload_async(request)
```

### 8.3 `UploadBuilder`：目录上传

```python
request = (
    inmind_hub.UploadBuilder(config)
    .repo('owner/dataset')
    .branch('import-task-42')
    .directory('./upload_data')
    .message('Import dataset')
    .author('Alice', 'alice@example.com')
    .build()
)

outcome = client.upload(request)
```

`.directory()` 在 `.build()` 时递归收集目录内容并写入 `UploadRequest.files`，不会调用
`upload_directory()`。生成请求后，包级 `upload()` 和 Client 的上传方法都可以直接使用。

### 8.4 `UploadBuilder` 方法

| 方法 | 参数 | 默认值 | 用途 |
| --- | --- | --- | --- |
| `config(config)` | `HubConfig` | 构造时可给 | 设置请求配置 |
| `repo(repo)` | `str` | 必填 | 设置目标仓库全名 |
| `branch(branch)` | `str` | 必填 | 设置目标分支 |
| `files(files)` | `Mapping[str, Path] \| Iterable[tuple[str, Path]]` | 与目录二选一 | 设置完整上传文件映射 |
| `directory(directory)` | `str \| Path` | 与文件映射二选一 | 设置待递归收集的本地目录 |
| `message(message)` | `str` | 必填 | 设置 Git 提交信息 |
| `author(author_name, author_email)` | 两个 `str` | 必填 | 一次设置提交作者名称和邮箱 |
| `mode(mode)` | `str \| UploadMode` | `UploadMode.COMMIT` | 设置上传模式，接受 `'commit'`、`'overlay'`、`'orphan'` 或对应枚举 |
| `policy(policy)` | `GitattributesPolicy` | `AUTO` | 设置 `.gitattributes` 策略 |
| `gitattributes_content(content)` | `bytes` | `None` | 设置 `CUSTOM` 策略使用的完整内容 |
| `committer(committer)` | `Committer` | `None` | 设置自定义提交器 |
| `progress(progress)` | `TransferHandle` | `None` | 设置 LFS 上传进度句柄 |
| `backend(backend)` | `HubBackend` | `None` | 设置自定义完整后端 |
| `continue_on_file_error(enabled=True)` | `bool` | 设置文件级容错开关；不调用为 `False` |
| `build()` | 无 | 无 | 校验并返回 `UploadRequest` |

### 8.5 Builder 校验规则

链式 setter 只保存参数，以下检查统一在 `.build()` 时执行：

- 缺少 `config`、`repo`、`branch` 等必填参数时抛出 `TypeError`；
- 上传未设置 `.files()` 或 `.directory()` 中任一种来源时抛出 `TypeError`；
- 同时设置 `.files()` 与 `.directory()` 时抛出 `ValueError`；
- 上传目录不存在、不是目录或为空时抛出 `ValueError`；
- 非法上传模式抛出 `ValueError`；
- Builder 重复使用时，后设置的同名字段覆盖先前值。

Client 不直接接收 Builder；以下写法不符合接口约定：

```python
# 错误：应先调用 .build()
client.download(download_builder)
client.upload(upload_builder)
```

## 9. 返回值

### 9.1 `DownloadedFile`

`download()` 和 `download_async()` 返回 `DownloadResult`，它是 `list[DownloadedFile]` 的子类，
可继续按列表迭代、取长度和下标访问；额外提供只读 `failures: tuple[FileFailure, ...]`，
按原始输入顺序列出本次文件级最终失败。默认关闭开关或全部成功时 `failures` 为空元组。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `path` | `str` | 文件在仓库中的相对路径 |
| `local` | `Path` | 文件写入本地后的完整路径 |
| `size` | `int` | 下载文件的字节数；LFS 文件对应实体大小 |

```python
for file in files:
    print(file.path, file.local, file.size)
```

### 9.2 `UploadOutcome`

上传接口返回 `UploadOutcome`。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `commit_sha` | `str` | 新创建的 Git 提交 SHA |
| `base_commit` | `str \| None` | 新提交的父提交 SHA；根提交为 `None` |
| `branch_created` | `bool` | 是否通过本次上传创建了新分支 |
| `uploaded` | `int` | 实际执行 PUT 上传的 LFS 实体数量 |
| `skipped` | `int` | 因服务端已有相同对象而跳过的 LFS 实体数量 |
| `bytes_sent` | `int` | 实际通过 LFS PUT 发送的总字节数 |
| `failures` | `tuple[FileFailure, ...]` | 本次文件级最终失败，按输入清单顺序；只统计成功项的 `uploaded`/`skipped`/`bytes_sent` |

`uploaded + skipped` 不等于上传清单文件总数，因为普通非 LFS 文件不经过 LFS 实体上传。

### 9.3 `FileFailure`

`FileFailure` 是包根导出的冻结 dataclass：`path: str` 为仓库相对路径，`error: Exception` 为最终原始异常
（如 `InmindHubRetryExhausted` 及其 `cause`，或本地扫描/读取的 `OSError`/`ValueError`）。同一失败文件只出现一条；
上传同一 LFS OID 被多条仓库路径依赖而上传失败时，每个依赖路径各有一条失败记录。

## 10. `.gitattributes` 策略

`GitattributesPolicy` 是上传高级参数 `policy` 的枚举类型。

| 值 | 含义 |
| --- | --- |
| `GitattributesPolicy.AUTO` | 默认值；根据内置及追加的 LFS pattern 自动生成 `.gitattributes`，并覆盖上传清单中的同名文件 |
| `GitattributesPolicy.CUSTOM` | 使用 `gitattributes_content` 作为完整 `.gitattributes`，并覆盖上传清单中的同名文件 |
| `GitattributesPolicy.NONE` | SDK 不生成或注入 `.gitattributes`；上传清单中自带该文件时原样保留 |

```python
outcome = inmind_hub.upload(
    config,
    'owner/dataset',
    'import-task-42',
    files,
    message='Import dataset',
    author_name='Alice',
    author_email='alice@example.com',
    mode='commit',
    policy=inmind_hub.GitattributesPolicy.CUSTOM,
    gitattributes_content=b'*.bin filter=lfs diff=lfs merge=lfs -text\n',
)
```

使用 `CUSTOM` 时未提供 `gitattributes_content` 会抛出 `ValueError`。

## 11. 进度观测：`TransferHandle`

### 11.1 创建并传入

```python
handle = inmind_hub.TransferHandle()

files = inmind_hub.download(
    config,
    'owner/dataset',
    'main',
    './dataset',
    progress=handle,
)
```

`TransferHandle()` 没有构造参数。每个实例保存独立进度，可在事件循环和其他线程中安全查询。

### 11.2 `on_event(callback)`

订阅进度事件，返回无参数的取消订阅函数。

```python
unsubscribe = handle.on_event(lambda event: print(event.kind, event.path, event.bytes_done, event.bytes_total))

# 不再需要时：
unsubscribe()
```

| 参数 | 类型 | 用途 |
| --- | --- | --- |
| `callback` | `Callable[[ProgressEvent], None]` | 每次进度变化时同步调用的回调；回调异常不会中断传输 |

`ProgressEvent` 字段：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `kind` | `str` | `file_start`、`file_bytes`、`file_done` 或 `file_failed` |
| `repo` | `str` | 事件所属仓库 |
| `path` | `str` | 事件所属仓库文件路径 |
| `bytes_done` | `int` | 该文件已传输字节数 |
| `bytes_total` | `int` | 该文件声明的总字节数 |
| `files_done` | `int` | 句柄中已完成文件数 |
| `files_total` | `int` | 句柄中当前文件总数 |

### 11.3 `snapshot()`

无参数，返回某一时刻的不可变 `ProgressSnapshot`：

```python
snapshot = handle.snapshot()
print(snapshot.files_done, snapshot.files_total)
print(snapshot.bytes_done, snapshot.bytes_total)
```

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `files` | `tuple[FileProgress, ...]` | 各文件的进度快照 |
| `bytes_done` | `int` | 当前累计已传输字节数 |
| `bytes_total` | `int` | 当前累计声明总字节数 |
| `files_done` | `int` | 已完成文件数 |
| `files_total` | `int` | 当前文件总数 |

每个 `FileProgress` 包含 `path`、`bytes_done`、`bytes_total` 和 `finished`，其中 `finished` 为布尔完成标记。

### 11.4 `forget()`

无参数、无返回值，清空句柄中的全部文件和计数，适合长驻进程在新会话前复用句柄：

```python
handle.forget()
```

上传进度只统计实际经过网络的 LFS 实体；普通文件和命中服务端去重的 LFS 实体不会产生 PUT 流量。

## 12. 异常接口

### 12.1 主要异常类型

| 类型 | 用途 |
| --- | --- |
| `InmindHubError` | 所有 SDK 异常的基类，适合统一捕获 |
| `RepositoryError` | 仓库访问、认证、下载、LFS、提交等错误的基类 |
| `RepositoryAuthenticationError` | 仓库认证失败 |
| `RepositoryPermissionDenied` | 仓库权限不足 |
| `RepositoryNotFound` | 仓库不存在或不可见 |
| `BranchNotFound` | 分支不存在 |
| `CommitNotFound` | 完整提交号格式合法，但目标仓库中不存在或不可见；错误码 `INMIND_COMMIT_NOT_FOUND` |
| `RepositoryFileNotFound` | 仓库文件不存在 |
| `DownloadError` | 下载失败基类 |
| `DownloadHashMismatch` | 普通文件 Git blob 哈希校验失败；位于 `inmind_hub.errors`，兼容别名为 `GiteaDownloadHashMismatch` |
| `LfsUploadError` | LFS 实体上传失败，包括扫描后实际 PUT 内容与 OID 不一致 |
| `InmindHubRetryExhausted` | 自动重试预算耗尽 |
| `PublishResultUnknown` | 上传提交结果无法确认，可能已经成功；携带 `candidate_commit` 供核对 |
| `RemoteVerificationError` | 已确认候选提交落地后，远端树、真实 blob、pointer 或 LFS 实体回读/校验失败；不可重试，统一固定脱敏消息 |
| `InmindExportResultUnknown` | `PublishResultUnknown` 的兼容别名 |

```python
try:
    files = inmind_hub.download(config, 'owner/dataset', 'main', './dataset')
except inmind_hub.InmindHubRetryExhausted as exc:
    print('重试后仍失败', exc.to_dict())
except inmind_hub.RepositoryError as exc:
    print('仓库或传输失败', exc.to_dict())
except inmind_hub.InmindHubError as exc:
    print('SDK 操作失败', exc.to_dict())
```

### 12.2 异常公共属性和方法

| 成员 | 类型 | 含义 |
| --- | --- | --- |
| `code` | `str` | 稳定错误码 |
| `message` | `str` | 固定、脱敏的错误说明 |
| `status_code` | `int` | 适合跨 API 边界使用的 HTTP 风格状态码 |
| `path` | `str \| None` | 相关仓库路径；无路径上下文时为 `None` |
| `retryable` | `bool \| None` | 是否可重试；`None` 表示由状态码推导 |
| `retry_after` | `float \| None` | 服务端建议的重试等待秒数；未提供时为 `None` |
| `to_dict()` | `dict[str, object]` | 返回包含 `code`、`message`、`path`、`status_code` 的安全字典 |

`PublishResultUnknown` / `InmindExportResultUnknown` 还具有 `candidate_commit: str | None`，其
`to_dict()` 会额外包含 `candidate_commit`。遇到结果未知时不要直接重新上传，应先根据该提交核对分支状态。

## 13. 高级后端接口

### 13.1 `GiteaBackend`

```python
backend = inmind_hub.GiteaBackend(resolved_config)
```

| 参数 | 类型 | 用途 |
| --- | --- | --- |
| `config` | `HubConfig` | 已解析配置；应包含有效 `base_url`，通常先调用 `config.resolve()` |

它组合仓库元数据、Git/LFS 传输端点、上传快照和提交核对能力。普通调用无需手动创建；
当通过 `provider=` 或 `backend=` 注入时，调用方负责其生命周期，并在使用结束后调用：

```python
await backend.aclose()
```

`GiteaProvider`、`GiteaCommitBackend`、`GiteaBackend` 可从 `inmind_hub.providers` 导入，
`GiteaBackend` 也可从包根 `inmind_hub` 导入；厂商实现位于 `inmind_hub.providers.gitea` 子包，
分别对应 `provider`、`commit`、`backend` 子模块。原深层模块路径
`inmind_hub.providers.gitea_commit` 与 `inmind_hub.providers.gitea_backend` 已移除，
请改用 `inmind_hub.providers.gitea.commit`、`inmind_hub.providers.gitea.backend`
或优先使用 `inmind_hub.providers` 的稳定重导出。

### 13.2 `HubBackend`

`HubBackend` 是完整后端 Protocol，不是用于直接实例化的类。自定义后端需要实现：

| 方法 | 用途 |
| --- | --- |
| `get_branch(repo, branch)` | 直接读取目标分支及其固定提交 |
| `list_branches(repo)` | 列出分支及其固定提交 |
| `list_files(repo, ref, path='')` | 列出指定提交和目录下的条目 |
| `file_download_url(repo, commit, path)` | 生成普通文件下载 URL 和请求头 |
| `lfs_batch_url(repo)` | 返回 LFS Batch 端点 |
| `lfs_auth_headers()` | 返回 LFS Batch 认证请求头 |
| `git_transport(repo)` | 创建 Git smart HTTP 传输及仓库路径 |
| `snapshot(repo, branch)` | 同步读取上传前的仓库和分支快照 |
| `remote_tree(repo, commit)` | 内置 Dulwich 的 overlay 读取 base tree；开启 verify_remote 时读取 candidate 完整树 |
| `remote_file(repo, commit, path)` | 仅内置 Dulwich 的 overlay 需要：读取必要的远端文本；commit、orphan 不要求 |
| `head_equals(repo, branch, sha)` | 核对分支 HEAD 是否等于指定提交 |
| `commit_parent(repo, sha)` | 查询指定提交的父提交 |

下载方向还提供两个独立可选协议（`inmind_hub.providers` 导出，Gitea 已实现）：
`DefaultBranchProvider.get_default_branch(repo) -> BranchInfo` 读取仓库默认分支并固定完整提交；
`CommitLookupProvider.get_commit(repo, commit) -> str` 验证完整提交存在。缺少默认分支能力的旧
Provider 在 `branch`、`commit` 均未提供时明确报 `ValueError`，不会猜测常见分支名。

下载版本选择：`download(config, repo, directory=..., commit=完整SHA)` 或异步/Client/Builder 的
同名关键字；只传 `branch` 保持原语义；两者都不传使用默认分支；两者同时给报 `ValueError`。

下载的 `provider` 参数只要求下载相关的 `RepoBackend` 能力；上传的 `backend` 参数要求完整
`HubBackend` 能力。Provider 的详细分层设计见 [01-architecture.md](01-architecture.md)。

### 13.3 `FileEntry.git_sha`

`FileEntry` 的可选字段 `git_sha` 用于携带完整 Git blob SHA-1 或 SHA-256。内置 Gitea Provider
会严格校验并规范化该字段；普通文件下载在替换正式文件前据此校验内容。自定义 Provider 无法
提供时保留 `None` 即可，现有大小校验和 LFS OID 校验不变。

### 13.4 Committer 的模式能力声明

`CommitMode` 是 `Literal['commit', 'overlay', 'orphan']`。内置 DulwichCommitter 通过 `supports_mode()` 声明支持
三种模式。自定义 Committer 未实现该方法或返回非 `True` 时按仅支持默认 `commit` 处理；请求 `overlay`
或 `orphan` 会在 LFS 上传前失败，避免旧实现静默改变文件范围或历史关系。自定义 `overlay`、`orphan`
提交器不强制实现 Gitea 的 `MergeRepoApi`，其所需后端能力由实现者自行定义；`commit`、`orphan` 使用内置提交器时
都不读取旧树。`orphan` 的结果未知恢复仍须遵守 `CommitOutcome`/`CommitProbe` 的候选提交核对契约。

### 13.5 verify_remote 的能力边界

`RemoteVerifyLevel` 与 `HubConfig` 同处 `inmind_hub.config` 并从包根导出：

| 等级 | 额外请求/保证 |
| --- | --- |
| `OFF` | 正常路径无额外核验；只在推送结果未知时用真实提交关系恢复，避免重复提交 |
| `METADATA` | 候选提交已落地（当前 HEAD 等于或为其后代），再核对候选完整远端树元数据 |
| `BLOB_CONTENT` | 同上落地判定，并读取候选的真实 Git blob；普通文件核对实际字节，LFS 只核对 pointer |
| `FULL` | 在 `BLOB_CONTENT` 上，对本次上传清单的全部唯一 LFS OID 回读一次实体并核对大小/SHA-256；含服务端已有、零 PUT 的对象 |

成功只针对不可变候选提交 `C`，后来提交修改或删除文件不影响。无法判断落地抛 `PublishResultUnknown`，
确认不可达抛 `BranchChanged`，已落地后的核验失败统一抛 `RemoteVerificationError`。`UploadOutcome`
结构不变。

后端的 `HubBackend` 基础契约不变，新增以下公开可选 Protocol（`inmind_hub.providers` 导出），
核验层只依赖这些能力，不绑定 Gitea 或具体 Committer：

- `CommitGraphProvider.commit_is_reachable(repo, branch, candidate)`：True/False/None 分别表示可达、完整图确认不可达、无法判断。
- `GitObjectProvider.read_commit_blobs(repo, commit, paths)`：读取不可变提交的真实常规文件 blob 原文。
- `LfsObjectProvider.verify_lfs_object(repo, oid, size)`：重新取回并校验一个唯一 LFS 对象，不复用共享缓存。

`METADATA` 需要 `CommitGraphProvider` 与完整 `remote_tree`；`BLOB_CONTENT` 需要前两项中的图与对象能力；
`FULL` 还需要 `LfsObjectProvider`。能力缺失在 LFS 上传或推送前明确拒绝。内置 Gitea 实现全部能力；
其他后端可按需实现，未实现时 `OFF` 仍可使用。自定义 Committer 不再因类型被拒绝，但须遵守既有
`CommitOutcome.candidate_commit/expected_blobs` 契约。`OFF` 遇结果未知时，若后端具备真实提交图能力
则接受后代提交，否则保留显式 probe/旧精确探测边界。

### 13.6 `reuse_identical_commit`

默认关闭。仅内置 DulwichCommitter 支持，开启时须后端具备完整 `remote_tree`；自定义 Committer
或缺少能力会在任何上传写入前被拒绝。开启后树完全相同（含内容、模式、子模块和最终属性）时返回
`commit_sha == base_commit == 已有 HEAD`、`branch_created=False`，不创建/推送提交，并完全跳过
`verify_remote`；树有差异或新分支照常提交及核验。扫描、LFS 上传顺序不变，`UploadOutcome`
没有新增字段；正常新提交 SHA 不可能等于父提交，因此非空且两字段相等即复用。

## 14. 同步与异步选择

| 使用环境 | 推荐接口 |
| --- | --- |
| 普通命令行脚本、离线任务 | `download`、`upload`、`upload_directory` |
| FastAPI、异步 Web 服务 | `download_async`、`upload_async`、`upload_directory_async` |
| 已有运行中事件循环的 notebook | 异步接口 |
| 同一配置执行多次操作 | `Client` 的同步或异步方法 |

错误示例：

```python
async def handler():
    # 不推荐：会抛出 RuntimeError
    inmind_hub.download(config, 'owner/dataset', 'main', './dataset')
```

正确示例：

```python
async def handler():
    files = await inmind_hub.download_async(
        config,
        'owner/dataset',
        'main',
        './dataset',
    )
```
