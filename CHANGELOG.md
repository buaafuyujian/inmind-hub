# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 约定。
如有破坏性变更，会在此显式标注并给出迁移说明。

## [0.1] - 2026-12-31

首个版本。行为契约以 docs/ 系列文档为准。

### 破坏性变更

- **上传模式直接改名并新增 `orphan`**：`UploadMode.REPLACE`（`'replace'`，默认）改为
  `UploadMode.COMMIT`（`'commit'`），`UploadMode.MERGE`（`'merge'`）改为 `UploadMode.OVERLAY`
  （`'overlay'`）；旧字符串和旧枚举成员不再接受，分别迁移为 `commit`、`overlay`。同步/异步函数、
  Client、`UploadRequest`、`UploadBuilder` 与 CLI `--mode` 使用同一组名称。
- 新增 `UploadMode.ORPHAN`（`'orphan'`）：把上传清单作为完整新树和无父新根发布，适用于包括默认分支
  在内的任意分支；成功后目标任务分支不再可达旧历史。仍以快照旧分支头比较更新，并发改动或服务端
  分支保护拒绝时失败；不复用相同树的旧提交，也不读取旧树作为基础。`UploadOutcome.base_commit`
  因此为 `None`，`branch_created` 仍表示目标分支是否本次新建。仅内置 Gitea + Dulwich 默认支持；
  自定义提交器必须通过 `supports_mode('orphan')` 显式声明。与
  `hf_checkpointed_upload_optimization=True` 互斥并在写入前拒绝。旧对象由服务端按回收策略处理。
- **LFS 批次配置按上传、下载方向拆分**：删除 `HubConfig.lfs_batch_size` 与
  `INMIND_HUB_LFS_BATCH_SIZE`，不保留旧字段或环境变量别名。迁移为
  `lfs_upload_batch_size`／`INMIND_HUB_LFS_UPLOAD_BATCH_SIZE`（上传）和
  `lfs_download_batch_size`／`INMIND_HUB_LFS_DOWNLOAD_BATCH_SIZE`（下载）；两者默认均为 `50`，
  最小 `1`。仍使用旧构造参数会报 `TypeError`，旧环境变量不再生效，请改用对应方向的新名称。

### 新增

- **下载/上传文件级容错 `continue_on_file_error`**：每次调用可选参数（默认 `False`，不进入
  `HubConfig`、不读环境变量），覆盖全部同步/异步 SDK 入口、Client/AsyncClient、Builder、请求对象，
  以及 CLI download/upload 的 `--continue-on-file-error`。开启后，单文件在原有重试走完仍失败或
  判定不可重试时只记录为 `FileFailure(path, error)` 并跳过，其余文件继续完成，整次调用按正常流程
  发布/提交且不抛文件级异常（全部失败也一样）；取消、参数/认证/权限、LFS Batch 结构协议、下载发布
  事务与上传提交/推送/核验等全局错误仍抛出。新增公开 `DownloadResult`（`list[DownloadedFile]`
  子类，额外只读 `failures`）与 `FileFailure`；`UploadOutcome` 末尾增加默认空元组 `failures`，
  原有字段与关闭开关时的行为/输出不变。全量下载将失败文件视为不存在，成功项照常事务发布并清理旧内容，
  全部失败得到仅含 `.inmind_hub` 空 manifest 的正常空仓库结果；指定路径下载保留失败路径原文件、
  成功项合并写回 manifest；LFS 对象级错误/共享 Batch 临时重试耗尽按已确认归属继续。上传失败项不进提交，
  `commit`/`orphan` 以成功项（零成功为空树且不生成 `.gitattributes`）正常提交，`overlay` 0 成功仍走
  正常无变动新提交/空树根提交，`reuse_identical_commit` 既有语义不变；与分批检查点上传组合时最终树
  与非分批成功子集一致，提交/推送失败保留较早成功批次。兼容扩展、非破坏性变更。
- **LFS 下载多对象批量协商**：串行和并发下载先在有界窗口内完成普通文件或 pointer 校验，再把窗口内
  不同 LFS OID 去重后按 `lfs_download_batch_size` 分批申请 download action。响应按 OID 乱序关联，
  整批严格核对 OID 集合、大小、action、URL 与请求头；网络/超时/429/5xx 只重试该共享 Batch 请求，
  对象级 `error` 与结构错误不可重试并按既有规则脱敏。每个 OID 的实体仍由独立 owner 下载、续传和
  重试，只有预算耗尽后才触发快速失败取消其他在途任务；同 OID 路径继续等待复用，缓存仍在取得
  action 后按既有 OID 锁复核。不新增公开 API、异常、错误码或依赖，也不改为返回部分成功结果。
- **下载最终替换有界重试**：新增可选配置 `HubConfig.download_replace_retry_timeout`
  （环境变量 `INMIND_HUB_DOWNLOAD_REPLACE_RETRY_TIMEOUT`，默认 `1.0` 秒，`0` 关闭）。
  普通文件、LFS 实体、续传收尾及共享缓存复制后的最终 `os.replace` 失败时，在独立于网络重试的
  总预算内等待后重试同一替换动作；成功路径仍只调用一次，耗尽原样抛出最后异常后再沿用原有
  `OSError` 备份恢复。等待不先删除目标或复制文件；异步下载不阻塞事件循环且可被取消，缓存复制
  在线程内同步等待。不改变上传或网络重试配置。
- **单文件下载落盘隔离模式与可靠替换**：新增公开枚举 `SingleFileDownloadMode`
  （`RESUMABLE`／`ISOLATED`，包根导出）与可选配置 `HubConfig.single_file_download_mode`
  （环境变量 `INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE`，默认解析为 `RESUMABLE`）。
  默认模式保持固定 `.part`、同调用重试和跨调用续传；`ISOLATED` 为每次逻辑下载使用同目录独享随机碎片，
  调用内仍续写自己的进度，最终失败或取消只清理自己的碎片和续传记录，下次重新下载该文件，
  不读取、不删除其他调用的碎片。两种模式校验通过后共用可靠替换：正常直接原子替换，目标已存在且
  直接覆盖报 `OSError` 时备份旧目标、移入新文件，失败则恢复旧文件；恢复也失败时保留备份并抛
  `OSError`，不新增公开异常或固定错误文案。多文件精确发布的暂存与恢复事务不变。
- **不可变提交树元数据缓存**：显式配置 `cache_dir` 时自动启用，无新增公开配置或函数签名。
  完整列树后按服务地址、仓库与 commit 隔离，将文件路径、大小、Git blob 身份原子写入
  `trees/<隔离摘要>/<commit>.json`；同一 commit 的后续完整下载及已缓存时的显式 `paths` 下载复用元数据，
  跳过远端列树／逐目录枚举，内容仍正常下载并校验。损坏、旧格式、越界条目或写入失败安全降级，不保存
  内容、URL 或凭证；分支移动使用新键，未配置 `cache_dir` 行为不变。
- **HF 风格分批检查点上传优化（可选，默认关闭）**：新增 `HubConfig.hf_checkpointed_upload_optimization`／
  `INMIND_HUB_HF_CHECKPOINTED_UPLOAD_OPTIMIZATION`，沿用宽松布尔解析。开启后所有上传入口经
  私有 `UploadWorkflow` 策略选择 `BatchedUpload`：有界批次依次扫描、上传 LFS 实体并直接提交到目标分支，
  普通文件按批推送，后续提交说明追加 `(part N)`；支持 `replace`/`merge`，重跑按远端树内容跳过已完成路径。
  已成功批次留在正式历史中，失败不回滚；不创建临时引用或任务标识，最终仍返回 `UploadOutcome`。
  自定义提交器或开关关闭时继续原 `SingleCommitUpload`；公开函数签名与默认单提交行为不变。
- **流式下载按有效进展续期重试**：默认启用，无新增公开签名或配置。raw 与 LFS 实体
  共用流式传输规则：只按成功写入 `.part` 且超过此前最高已写位置的净新增字节累计，
  自最近一次续期达到至少一个 `chunk_size` 的可重试失败可把剩余额度补回
  `max_retries`；累计重试最多 `2 * max_retries`，退避指数按累计重试次数递增。
  `max_retries=0` 仍不自动重试；旧检查点、回退重放、永久校验失败及上传/元数据
  重试不触发续期，既有续传校验、错误包装、清理与发布语义不变。
- **下载版本选择**：下载 API、请求对象与 Builder 新增可选 `commit`（完整 Git SHA），可直接下载
  历史不可变提交；`branch` 与 `commit` 均省略时通过新增公开可选协议 `DefaultBranchProvider`
  解析默认分支并固定 HEAD。新增 `CommitLookupProvider` 和 `CommitNotFound` 错误，分支下载原
  行为、缓存/核验/返回结构不变。
- **普通文件共享缓存**：新增 `cache_lfs_dir`（`INMIND_HUB_CACHE_LFS_DIR`）与
  `cache_size_threshold`（`INMIND_HUB_CACHE_SIZE_THRESHOLD`，默认 1 MiB）。`cache_lfs_dir`
  可单独开启 LFS 缓存；`cache_dir` 是普通大文件缓存目录并保留 LFS 旧回退。仅严格大于阈值的
  非 LFS 普通文件按 Git blob 身份逐文件缓存，跨任务/提交复用，命中及复制后复核；缓存布局为
  原 `objects/`、`locks/` 继续专供 LFS，普通缓存隔离在 `regular/` 下。
- **相同最终树复用提交**：新增 `HubConfig.reuse_identical_commit`（默认 `False`，
  `INMIND_HUB_REUSE_IDENTICAL_COMMIT`）。内置提交器开启后比较完整树身份，与目标 HEAD 相同则返回
  `commit_sha == base_commit` 的已有提交，不创建提交、不推送并跳过核验；内容/模式/属性不同或
  新分支照常提交。仅内置 Dulwich 支持，自定义提交器开启会在写入前被拒绝，返回结构不变。
- **远端核验分级**：`verify_remote` 新增 `RemoteVerifyLevel` 枚举
  `OFF/METADATA/BLOB_CONTENT/FULL`，兼容旧布尔输入。恢复和最终核验统一按真实提交可达性判断，
  后续提交不再误判已发布候选提交；`BLOB_CONTENT` 实际读取 Git blob，`FULL` 对本次上传清单的
  全部唯一 LFS OID 做一次推送后回读校验。新增公开可选后端能力协议
  `CommitGraphProvider`、`GitObjectProvider`、`LfsObjectProvider`，内置 Gitea 实现全部能力。
- **双方向 API**：`upload` / `download`（同步外观）与 `upload_async` / `download_async`
  （异步核心），均支持位置参数与请求对象（`DownloadRequest` / `UploadRequest`）两种形态。
- **标准协议传输**：git smart HTTP（dulwich 纯 Python 提交，零系统二进制依赖）+
  Git LFS Batch basic transfer。
- **传输性能**：文件级并发（`max_workers`）、指数退避重试、Range 断点续传（下载）、
  LFS 服务端去重（上传）、并发客户端连接池。
- **进度观测**：`TransferHandle` 快照查询 + 事件回调，线程/协程安全。
- **安全约束内建**：逐跳重定向验证、跨源不携带凭证、SHA-256 强制校验、
  凭证不落盘、错误信息脱敏（异常不携带 URL/token/响应正文）。
- **可观测性扩展点**：HTTP 观察型过滤器链（`HttpFilter`）与改写型中间件链，
  内建脱敏日志（`http_log` 配置开启）。
- **多后端契约**：`RepoProvider`、`TransportProvider` 与 `HubBackend` 分层组合，
  当前内置完整 `GiteaBackend`。
- **CLI 与异步复用**：`inmind download/upload`、dry-run、JSON 和安全确认；
  `AsyncClient` 跨操作复用 Backend 与连接池。
- **目录与重复传输优化**：目录上传支持可覆盖的 `.gitignore` 规则；下载通过 commit、
  大小和 SHA-256 manifest 复用已完成文件；Gitea 使用单分支查询。
- **配置**：`HubConfig` 显式参数 > `INMIND_HUB_*` 环境变量 > 默认值；
  LFS pattern 模板为 HF ∪ ModelScope 并集，支持阈值兜底字面声明。

### 修复

- **正常提前结束响应的可续传恢复**：普通 Git 文件和 LFS 实体经首次 `200` 或续传 `206` 读取时，
  若响应流正常结束但实际写入量小于声明区间（含零字节），不再一律按内容损坏清理。抛出前先
  `flush`＋`fsync` 已写碎片并原子保存含实际字节数、前缀哈希的 sidecar，再归入现有
  `DownloadError` 连接类按既有退避、预算和有效进展续期重试，下一次从实际偏移发 `Range`；
  仍须完整大小及 Git blob／LFS 哈希通过才发布。耗尽仍抛 `InmindHubRetryExhausted`，默认
  `RESUMABLE` 保留可验证前缀，`ISOLATED` 最终失败仍仅清理自己的状态。正文超额、响应头／范围／
  版本错误、内容哈希不符及不完整碎片的 `416` 语义不变；不新增公开 API、错误码或配置。

- LFS 实体 PUT 已交出内容但连接中断或超时、无法确定服务端是否保存时，先按同一 OID/大小重询 upload
  Batch，再决定免重发或使用刷新后的 action 重试；刷新后的 verify action 同次生效，重询失败不盲目重发。
  公开 API、配置、错误码及既有重试次数/退避不变。
- `AUTO` 上传新增纯 Python 的最终属性校正：按本次实际 pointer/普通 blob 存储形态，
  在已有根或最近目录 `.gitattributes` 中安全整理同文件旧精确规则并追加精确覆盖，
  避免继承的 LFS/文本规则让普通 Git 客户端误解释；不新建目录级属性文件，`CUSTOM`/
  `NONE`、公开签名、扫描与传输流程不变。
- LFS 实体上传与 verify 保留服务端 action 显式给出的 `Content-Type`，仅在缺省时补协议默认值，
  兼容将请求类型纳入上传签名的对象存储；`User-Agent` 仍由 SDK 统一为 LFS 客户端标识。
- 下载器本地清理统一经单一私有删除入口：Windows 对非链接条目的只读属性及短暂共享/锁冲突
  做有限恢复，Linux/POSIX 保持原生权限语义；发布、缓存、续传元数据与传输碎片清理不再各自
  直接删除路径，最终失败仍如实抛出，不改变公开 API、事务顺序或链接安全边界；目录递归删除
  须调用方显式许可。
- 下载 manifest 升级为版本 3：分别核对 LFS 实体的 SHA-256/OID 与仓库 pointer 的 Git
  blob 身份，修复 Gitea 提供 pointer blob SHA 时已完成的 LFS 文件无法命中清单、重复
  下载整个实体的问题；旧版本清单安全失效并重新校验。
- 同目录同 commit 的 manifest 改为累积更新：部分 `paths` 下载只更新本次成功路径，
  保留其他路径记录，避免再次完整下载时重复传输未选择文件。

### 工程化

- 新增版本化 [AI 与维护者工程开发规范](docs/dev/engineering-guidelines.md)：固化审批边界、目录/组合根职责、反过度设计、
  Python/类型/测试/验证门禁、错误/日志/凭证安全、文档与中文提交规则；同步填充 `.trellis/spec/` 与 `AGENTS.md` 强制入口。
- GitLab 适配器骨架：`providers/gitlab/` 预留 `GitLabProvider`、`GitLabCommitBackend`、
  `GitLabBackend` 三个占位类，所有方法直接抛 `NotImplementedError`，不访问网络或配置；
  不加入 `providers` 公共导出，当前仍只有 Gitea 可用。
- 私有组合根（无公开 API/行为变更）：默认 Gitea Backend、内置 DulwichCommitter 与其默认
  Gitea RepoApi 的装配及内置 Committer 判断集中到 `_composition.py`，门面与上传编排不再直接
  装配具体默认实现。
- CI：GitHub Actions 流水线（ruff check + mypy + pytest 矩阵：ubuntu/windows × py3.10/3.12，
  e2e 默认不跑）。
- 打包：PEP 561 `py.typed` 标记、PEP 639 SPDX license 表达式。
- 测试：tests/ 按 src 结构分子目录（downloader/uploader/committer/providers），
  共享设施收口于各子包 support、根 `conftest.py`/`concurrency.py` 与 `e2e/support.py`。
- 传输与编排职责整理（行为等价，无公开 API 变更）：上传本地扫描下沉到包内私有 `uploader/scanning.py`；
  下载两种落地策略共用缺失文件流水线，元数据目录名与保留路径谓词统一来源；重试默认值由
  `config.py` 私有常量统一提供；库内异常引用改用规范中立名（旧名兼容别名保留）；HTTP 方向规则
  复用私有 `_http_rules.py` 的语法/安全原语。
- 适配与测试支撑整理：Gitea 适配器与上传支撑层的认证、探测、失败装饰重复收口为私有 helper；
  测试共享临时 HTTP 服务工厂、并发计量器与 e2e REST/清理辅助，不改变断言或清理语义。
### 变更

- **Provider 模块路径调整（破坏性，面向多 Provider 扩展）**：Gitea 专属实现归入
  `inmind_hub.providers.gitea` 子包，内部对应 `provider`、`commit`、`backend` 子模块。
  `GiteaProvider`、`GiteaCommitBackend`（`inmind_hub.providers`）与 `GiteaBackend`
  （`inmind_hub` / `inmind_hub.providers`）的稳定导入不变；旧深层模块
  `inmind_hub.providers.gitea_commit`、`inmind_hub.providers.gitea_backend` 已移除且不保留兼容 shim，
  请分别迁移至 `inmind_hub.providers.gitea.commit`、`inmind_hub.providers.gitea.backend`。
- 全量下载（`paths=None`）改为强制精确镜像：先下载并校验缺失内容到内部暂存，再通过
  可恢复的发布事务使目标目录仅保留当前 commit 的可下载普通文件与 `.inmind_hub`
  元数据；显式 `paths` 继续增量保留。传输、同步策略与目录事务分为独立模块，为后续
  其他落地方式保留内部接口。全量会删除未跟踪/修改过的本地内容且无危险目录保护，
  只应用于专用下载目录。
- 下载公开入口改用 `branch`，内部固定分支 HEAD；新增 `paths` 部分下载参数。
- 上传参数改为文件映射在前、提交信息使用关键字参数；`mode` 支持字符串与 `UploadMode` 枚举，默认 `replace`。
- 新增 `upload_directory` / `upload_directory_async`、复用配置的 `Client`，以及链式创建请求对象的 `DownloadBuilder` / `UploadBuilder`。
- 新增 `parse_repo_url()`，从 Git HTTP(S) 仓库 URL 提取 `HubConfig` 与 `owner/repo`。

- 下载产物改为仓库目录树，重复 LFS 对象仅传输一次但分别落盘。
- 默认分支允许写入；已存在分支保留目标 HEAD 为父提交，新分支与空仓库使用无父根提交。
- 异常类改为后端中立命名，旧 Gitea 名称保留兼容别名；网络探测不再吞掉编程错误。
- 分支冲突默认失败；candidate 核对区分已落地、确定未落地与无法确认，push 超时也进入核对流程。
- 下载续传 sidecar 不再保存原始 URL；Gitea 优先使用递归 Tree 清单，上传客户端池跨 Batch 复用，非 LFS 文件跳过预扫描哈希。
