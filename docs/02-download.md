# 02 下载设计

基线：Label Studio `data_import/inmind/downloader.py` 现有实现（串行、无重试、无续传）。本文档定义 M1 完成后的目标形态。实现技术栈按 D4 修订：httpx 异步核心 + 同步外观（见 01 文档）。

## 版本选择

- `branch` 保持原逻辑：解析分支当前 HEAD 为完整提交，并在本次下载固定。`branch` 与新增关键字参数 `commit` 互斥，同时提供抛 `ValueError`。
- `commit` 只接受完整 40/64 位十六进制提交号（大小写不敏感，规范化为小写）；直接按该不可变提交读树/raw，不查询分支，不存在的提交抛 `CommitNotFound`（`INMIND_COMMIT_NOT_FOUND`）。后端可选 `CommitLookupProvider.get_commit` 用于明确区分“提交不存在”与网络故障，旧 Provider 回退根树读取。
- `branch`、`commit` 都不填时调用可选 `DefaultBranchProvider.get_default_branch(repo)`：读取仓库默认分支并固定当前 HEAD。无此能力的旧自定义 Provider 明确抛 `ValueError`，不从分支列表猜测。
- 同步/异步包级 API、`Client`/`AsyncClient`、`DownloadRequest` 与 `DownloadBuilder.commit(sha)` 支持同样语义；参数、返回结构、缓存/核验/同步策略不变。默认分支或完整提交在进入 `Downloader` 前均固定为完整 SHA。

## 单文件流程

```
file_download_url (Provider)
  → GET 流式下载 raw 内容到 <dest>.part
  → 校验字节数；Provider 提供 git_sha 时另按 Git blob 格式校验 SHA-1/SHA-256
  → 读前 1KB 判断是否 LFS pointer
  → 是：LFS Batch 换 download action → 下载实体到 <dest>.lfs.part
  → 校验实体字节数与 SHA-256 == oid
  → 各阶段校验通过后经可靠替换发布为正式文件（正常为原子 replace）
```

沿用现有不变的安全约束：

- REST 下载禁止自动跳转；LFS 实体允许重定向但逐跳验证，最多 5 跳，禁止 https→http 降级。
- 跨源跳转时清空自定义凭证头，只保留 `Accept-Encoding: identity` 与 LFS UA。
- raw 下载请求携带 `raw_user_agent`（默认 git/ 前缀）：InMind 网关按 UA 分流，与 LFS 的 S3 同款约束。
- 外部 href 绝不自动附加 token；action 自带 Authorization 优先，同源才回退 Basic。
- 每个响应结束后清空客户端 Cookie，对象存储 Cookie 不跨文件传播。
- 超过声明长度立即停止（防无穷响应）。
- 最终 200/206 响应若携带 Content-Length，必须等于本次应接收字节数；允许分块传输省略该头。
- 内容编码必须为 identity 或省略，避免压缩/解压改变 Range 偏移和内容哈希的字节语义。
- Gitea 元数据必须带合法 Git blob SHA；自定义 Provider 的 `FileEntry.git_sha` 为可选兼容扩展点。

注意：httpx 与 requests 在 Cookie 处理、重定向钩子、流式 API 上有差异，M0 平移时逐条写契约测试对照现有行为。

## 批量 LFS 下载协商

- 串行与并发都先在有界窗口内取得普通文件或 LFS pointer；普通文件不进入 LFS Batch。窗口内按 OID
  合并待物化路径，同 OID 不同 size 直接按非法 pointer 拒绝；不同 OID 再按
  `lfs_download_batch_size`（默认 50，最小 1）分块申请 download action。`max_workers` 只决定准备与
  实体阶段的并发度，不关闭批量协商。
- 每个共享 Batch 请求的每次尝试只发一个 POST（可包含多个对象），响应允许任意顺序但必须与请求 OID 集合完全相等；遗漏、重复、
  未知 OID、非整数或错误大小、非法 download action、URL 或请求头使整批不可用。服务端明确返回
  对象级 `error` 属于该 OID 的不可重试最终失败；结构错误与对象错误均按现有固定中文异常脱敏，
  不开始本窗口实体下载，并按现有 fail-fast 取消其他在途任务、选择最小输入序号错误。
- 网络错误、超时、429、5xx 只在协议层重试该共享 Batch 请求，其他文件或实体任务不被它取消。
  实体阶段沿用每 OID 一个 owner：同一 OID 的其他路径等待复用，不同 OID 独立下载；可重试实体失败
  只重试自己的 Range/退避，成功后发布，预算耗尽后才触发整次调用的 fail-fast。
- 第一版仍在取得 action 后进入既有 OID 锁做 LFS 缓存复核、复制或下载，不增加协商前全量哈希预筛。
  串行、并发、进度 owner/waiter、取消与 `RESUMABLE`／`ISOLATED` 清理边界不变。

## 落地策略与强制全量事务

传输层只把远端条目下载并核验到调用方指定的位置，返回实体大小与 manifest 记录；本地复用、
目录更新和清理由独立的同步策略负责。当前内部接口 `DownloadSyncPolicy` 有两个实现：

- `IncrementalSyncPolicy`：显式 `paths` 使用。直接写正式目录，只更新选中路径并合并 manifest
  记录；不删除未选择文件、未跟踪内容或空目录。
- `ExactSyncPolicy`：`paths=None` 使用。强制把目标目录与当前 commit 的可下载普通文件树同步；
  公共入口自动选择，不增加公开模式参数。未来新的落地语义实现同一 `run` 生命周期即可复用
  目录锁、遗留事务恢复和传输服务。

全量的阶段与失败边界：

1. 在目录锁内先调用 `PublicationTransaction.recover`：存在发布日志时向前完成，不存在日志
   时清除上次异常残留的暂存；日志或暂存损坏时失败关闭，不清理正式目录。
2. 同 commit 的 manifest 只在本地路径为不经过链接分量的普通文件且身份核验通过时复用；
   缺失、变更或本地类型冲突的文件下载到 `.inmind_hub/sync/staging/<仓库路径>` 并完成
   既有大小、Git blob、pointer 和 LFS SHA-256 校验。此阶段不修改正式目录。
3. 全部产物就绪后写入 `.inmind_hub/sync/journal.json`（内部版本 1，只含目标 commit 与
   manifest 文档，不含下载 URL、认证头或凭证），再进入提交。
4. 发布先再次确认每个产物要么已正确落位、要么暂存在正确位置，然后替换冲突项并移动暂存
   文件；随后删除顶层 `.inmind_hub` 之外所有不在期望清单中的文件、链接、目录和残留片段，
   最后写 manifest 并删除整个 `.inmind_hub/sync`。
5. 恢复对同一日志幂等向前：已正确落位的文件跳过，剩余暂存继续发布，再执行清理并写回
   manifest。发布线程或阻塞文件操作的取消会等待该操作完成后再传播，目录锁不会提前释放。
   下载阶段失败或取消则清理本次暂存，正式目录保持旧状态；已写入的 LFS 共享缓存是独立且
   内容寻址的已验证对象，不在回滚范围内。

强制全量会删除远端没有的一切非 `.inmind_hub` 内容，包括未跟踪文件、本地修改、符号链接、
空目录、碎片及 `.git`，不提供冲突模式或危险目录保护。发布不跟随目标链接去写外部位置，
而是删除冲突链接本身并按远端类型落位。其持久化与现有 manifest 同属进程级原子替换，不承诺
断电级目录 fsync；恢复覆盖已写入日志后的进程中断与可处理 I/O 失败，遇到权限、占用或磁盘
不足等错误会明确失败。本地清理统一经下载器私有删除入口：Windows 对非链接条目的只读
失败清除只读属性后重试，并有限退避重试短暂共享/锁冲突；Linux/POSIX 不修改权限，也不
重试权限错误。链接仍只移除入口，不跟随目标；只有显式允许递归的发布清理才能删除目录，
文件与续传、缓存残留的清理不会误删同名目录树。

真实 Gitea 回归位于 `tests/e2e/test_download_e2e.py`，默认非 e2e 套件会跳过；在提供
`INMIND_HUB_BASE_URL`、`INMIND_HUB_TOKEN` 与测试仓库配置后，通过 `pytest -m e2e tests/e2e`
使用专用随机分支验证强制全量、真实提交更新、部分保留与 LFS 链路，结束后删除分支。

## M1 新增：并发模型

- 固定数量的 worker 通过共享索引领取文件，最多创建 min(max_workers, 文件数) 个协程；
  同步外观经 asyncio.run 获得相同行为。
- 每个 worker 从客户端池独立检出 httpx.AsyncClient，保持"凭证隔离以客户端为单位"的现有约束。
- LFS oid 去重注册表加 asyncio.Lock：同 oid 只下载一次，其余等待完成后复制（Windows 兼容优先复制）。
- 任一文件失败即 fail-fast：取消其余 worker 并等待收尾；多个文件同时失败时抛最小文件序号的异常。
- `download()` 与直接调用的 `download_serial()` 均通过 `.inmind_hub/download.lock` 串行化同一目录的
  本地事务，范围从 manifest 读取到最终写回；不同目录互不影响。等待超时由 `download_lock_timeout`
  （默认 60 秒）控制，持锁后的下载时长不受该值限制。

## 进度上报（D10）

下载/上传入口接受可选 `progress=TransferHandle()`，供调用方主动查询或订阅：

- 主动查询：`handle.snapshot()` 返回线程安全快照（files_total / files_done / files / bytes_done / bytes_total）。
- 回调：`handle.on_event(callback)` 注册并返回取消函数；事件为 `file_start` / `file_bytes` / `file_done` / `file_failed`。
- SDK 不内置 tqdm。

## M1 新增：断点续传

- `.part` 已存在且大小 < 声明 size：请求加 `Range: bytes=<已有>-`。206 必须完整匹配
  `bytes <start>-<end>/<total>`，起点等于碎片大小、总大小等于 size，且 start<=end<size。
  服务端可以缩短区间；当前区间完整写盘后从 end+1 顺序请求下一段，直到完整文件通过哈希校验。
- 旧碎片保存了强 ETag 时，206 必须返回相同 ETag，缺失或变化都拒绝拼接；没有强 ETag 时可用
  Last-Modified 作为 If-Range，并要求后续 206 返回相同值。弱 ETag 不单独用作强校验器。
- 服务端以 200 返回完整内容时截断重写，并重置 LFS SHA-256 计算器；416 只允许已完成碎片
  通过大小、Git blob/LFS 哈希校验后收尾。
- `.part` 大小 > 声明 size，或任一响应头、范围、版本校验器、内容哈希校验失败：删除碎片和
  sidecar，下次从头重下。流按 HTTP framing 正常结束但写入量仍小于声明区间（含零字节及合法
  短区间响应只写回一部分）则属于连接类提前结束：先刷新碎片、`fsync` 并原子保存当前字节数与
  前缀哈希，再以 `DownloadError` 打开现有重试；不把可续传半包当作内容损坏清理。
- raw 与 LFS 实体都支持续传；sidecar 只保存 URL 的 SHA-256 指纹、oid、size、etag、last_modified 与类型，
  原始签名 URL 和查询凭证不落盘。旧 URL 格式 sidecar 自动失效并全量重下。
- SHA-256 校验需完整字节流：对已存在部分先流式补算 hash，再追加新数据（顺序一遍读，内存恒定）。
- 新 sidecar 记录 `downloaded_bytes` 与 `prefix_sha256`。恢复时在同一次顺序读盘中校验前缀并
  补算 Git blob/LFS 哈希，再截断检查点后的未确认尾部；旧格式或前缀不匹配时安全全量重下。
- 每累计 8 MiB 新字节保存一次检查点，先 flush+fsync 碎片，再原子替换 sidecar；可处理的网络异常
  及正常结束但不足声明的响应在抛出前额外保存一次，进程被强制终止时则回退到最近检查点。
  零字节不产生进展。不对每个网络 chunk 执行 fsync。
- LFS 续传若收到存储网关的 HTML 错误页、不可信 206 或不完整碎片的 416，可在当前尝试内去掉
  Range/If-Range 并全量回退一次；任何正式下载路径都拒绝写入 HTML，后续响应仍异常则清理失败。

## 单文件落盘模式与可靠替换

- `HubConfig.single_file_download_mode` 接受包根导出的 `SingleFileDownloadMode`
  枚举，默认 `RESUMABLE`；`INMIND_HUB_SINGLE_FILE_DOWNLOAD_MODE` 只接受文本
  `resumable`／`isolated`，忽略大小写和首尾空白，显式参数优先于环境变量。
- `RESUMABLE`（默认）：raw、LFS pointer、LFS 实体及经网络写入的缓存对象继续使用固定
  `<目标> + part_suffix` 和 `.part.meta`，保留调用内重试、进程重启后的跨调用续传与既有清理语义。
- `ISOLATED`：每次 `stream_file_to_disk` 调用只选一次同目录独享随机碎片，调用内可重试续写
  自己的碎片，整次调用最终失败或取消时清理自己的碎片及 sidecar。它不读取、不删除固定的
  `.part`，也不续传上次调用留下的半个文件；被强杀时可能残留随机碎片，不自动扫描回收。
  仓库中已完整完成并记录在 manifest 或缓存中的其他文件仍按原规则复用。
- 两种模式校验通过后共用单文件可靠替换：先直接 `os.replace`。该调用抛出 `Exception`
  （不包括 `CancelledError` 等 `BaseException`）时，在 `download_replace_retry_timeout`
  秒的总预算内等待后重试同一个 `os.replace`：预算从首次尝试前起算并包含调用耗时，内部间隔
  固定为 0.25 秒且单次等待不超过剩余预算，耗尽后原样抛出最后一次异常。成功路径仍只调用一次；
  等待不删除旧文件、不复制、不重做下载或校验，也不消耗网络重试预算。
- 只有最终仍是 `OSError` 且目标为可替换的已有文件或链接时，才把旧目标改名为备份、把新文件移入正式位置，
  放入失败则恢复旧目标；备份切换内部的改名不在这层重试范围内。
  目标不存在或是普通目录时，预算耗尽后仍报告原失败而不进入备份切换。备份清理失败只记录 warning，不把已发布的新文件
  改报失败；连旧文件也无法恢复时保留备份并抛 `OSError`，不新增公开异常类型或固定错误文案。
- 新配置默认启用 1 秒，可设 `0` 恢复只尝试一次；对正常文件、LFS 实体、续传收尾和共享缓存
  复制后的最终替换统一生效。异步下载路径使用 `asyncio.sleep`，取消会立即退出且不继续替换；
  缓存复制在线程内同步等待。该机制独立于网络传输的 `max_retries`／退避参数。
- 该备份切换不是多文件发布事务：旧文件已移为备份、新文件尚未放好时硬退出，正式位置可能暂时
  缺失而备份仍在。全量下载仍由既有暂存、日志和可恢复发布事务处理；本模式不改变其语义。

## 完成文件 manifest

- `.inmind_hub/manifest.json` 当前版本为 3，记录固定 commit、本地产物大小和内容 SHA-256。
  LFS 文件额外记录 `lfs=true` 与已通过 raw Git blob 校验的 pointer 原文；pointer 中的
  OID/大小必须与本地实体记录一致。除 pointer 的固定协议版本标识外，下载服务地址、
  签名 URL、查询参数和凭证不写入清单。
- 同目录、同 commit 的后续下载逐个复核本地文件：普通文件同时核对大小、SHA-256 及
  Provider 给出的 Git blob 身份（若提供）；LFS 文件用清单 pointer 原文计算 Git blob 身份
  对照当前 Provider，另核对本地实体大小和 SHA-256 等于 pointer OID。全部匹配才跳过；
  本地修改、清单损坏、pointer 声明与 Git 身份不符或 commit 变化都会安全回退为重新下载。
- 清单是该目录、该 commit 的累积核验记录，不是最后一次调用的结果集。只下载部分 `paths`
  时只更新本次成功路径，保留其他路径已有记录；保留项下次使用前仍完整复核本地内容与
  Provider 身份。本次调用失败时不写回清单。
- 版本 1 清单早于普通文件 Git blob 校验；版本 2 的清单尚未保存 LFS pointer 身份，
  不能证明物化实体与仓库树项对应，因此两种旧清单均不会继续复用。升级后首次运行会重新
  校验或下载一次，再写出当前版本。

## 可选共享缓存

- `cache_dir` 是共享缓存根，也是普通大文件缓存目录；未显式指定 `cache_lfs_dir` 时继续作为
  LFS 缓存的兼容回退。只填写 `cache_lfs_dir` 时仅开启 LFS 缓存，不启用普通文件缓存。
- LFS 按 `objects/<OID 前两位>/<OID>` 复用已经校验的实体，锁文件单独放在根 `locks/` 下；
  这两个既有位置保留为 LFS 专用命名空间。缓存键不含仓库、URL 或凭证，预签名 URL 轮换不影响命中。
- 同一 OID 的缓存读取和填充由跨进程锁互斥，获得锁后再次检查；目录锁先于 OID 锁，等待复用
  `download_lock_timeout`。
- 命中时复核大小和 SHA-256，损坏对象删除重下；未命中复用现有流式下载、Range、检查点和最终 OID 校验。
  缓存对象经网络写入时同样受单文件下载模式控制，隔离模式的随机碎片只属于本次调用。
- 目标文件使用唯一临时文件复制、复核后经可靠替换发布，不使用硬链接。manifest 命中优先于共享缓存，
  缓存命中按零实体流量上报进度。缓存不会自动收缩，容量由调用方管理。
- 普通文件使用 `cache_size_threshold`（默认 1 MiB，严格 `size > threshold`，`0` 缓存所有非空
  普通文件）。仅最终确认非 LFS 的普通 blob 才按不可变 Git blob 身份逐文件缓存，放在
  `regular/files/<sha1|sha256>/<SHA前两位>/<Git blob SHA>`，锁放 `regular/locks/` 对应层级。
  下载前可凭树元数据中的 Git blob SHA/大小命中；命中仍核对大小与真实 Git blob 哈希，复制到
  目标临时文件后再复核并原子替换。完整下载且确认不是 pointer 后才在锁内填充缓存，失败/取消/
  校验不符不发布正式条目。LFS pointer 与实体都不进普通命名空间，损坏只清理对应 `regular/` 项。
- **不可变提交树元数据缓存**：仅显式配置 `cache_dir` 时启用，不新增开关。完整列树成功后按
  `trees/<服务地址与仓库摘要>/<完整commit>.json` 原子写入；只含文件路径、名称、大小、Git blob
  身份，不含内容、URL、凭证或目录项。版本未知、JSON/字段非法、路径越界或不可读一律视为未命中并回源；
  写入失败不使下载失败。同一提交再次完整下载或显式 `paths` 下载可复用清单，省去列树／逐目录枚举，
  但仍固定解析分支、执行内容下载与 Git blob/LFS/manifest 校验。分支移动得到新 commit 键，旧提交缓存保留；
  首次仅指定 `paths` 且无缓存时沿用原逐父目录查询，不强行全量列树。

## M1 新增：重试

- 指数退避 `min(8s, 0.5s * 2**attempt) + jitter(0~0.5s)`，默认基础额度 5 次，asyncio.sleep。
- 只重试：连接错误、超时、429、5xx，以及响应流正常结束但实际写入量小于声明区间的连接类提前
  结束（含零字节）；Provider 元数据与 LFS Batch 使用同一策略。
- 不重试：4xx、正文超出声明区间、响应头/范围/版本校验器非法、SHA-256 不匹配、pointer 格式错误、
  响应结构非法。正常不足响应沿用连接类的退避、重试预算与清理：耗尽抛
  `InmindHubRetryExhausted`，`RESUMABLE` 保留已确认前缀和 sidecar，`ISOLATED` 仅在同次调用内
  续写并在最终失败时清理自己的碎片。
- 重试发生在流式层，每次自动走续传，不重复传输已得字节。
- **有效进展续期（raw 与 LFS 实体共用）**：仅对可重试的流式失败考虑续期。基线取
  首次成功准备续传现场后的偏移，从旧检查点恢复的字节不算本次进展；只统计成功
  写到目标 `.part` 且高于本次调用此前最高已写位置的新字节。200 全量重写或回退
  后重写到旧位置不计数，只有超过旧最高位置的部分才是净新增。
- 自最近一次成功续期以来累计净新增达到至少一个 `chunk_size`（默认 256 KiB）时，
  该次可重试失败把剩余额度补回 `max_retries` 并消费这份进展；不足门槛的尾部
  进展跨失败保留，达到门槛后一起兑换。`max_retries=0` 不因进展续期。
- 每次获准重试都消耗一次剩余额度，累计重试（不含初次尝试）硬上限为
  `2 * max_retries`。默认基础额度 5 时最多 10 次重试、共 11 次尝试；退避指数按
  累计重试序号递增，补额不归零，429 仍优先遵循 `Retry-After`。耗尽仍抛
  `InmindHubRetryExhausted`，`attempts` 为实际总尝试数；进度仅影响预算，不替代
  大小、Git blob/LFS 哈希或续传校验器检查，不改变检查点、清理与上传重试。
- 本节是网络传输重试。最终本地 `os.replace` 另受独立的
  `download_replace_retry_timeout` 约束：它在整个网络重试链之外处理替换失败，
  只按时间预算重复同一个替换调用，不恢复或重新执行已完成的传输。

## 文件级容错（continue_on_file_error）

- 每次下载调用的可选关键字参数 `continue_on_file_error: bool = False`，不进入 `HubConfig`、
  不读取环境变量；同步/异步包级 API、Client/AsyncClient、Builder、Request 对象与 CLI
  `--continue-on-file-error` 统一支持。默认 `False` 保持上面的 fail-fast、取消与异常语义。
- 开启后，单文件在原有重试耗尽或判定不可重试时只记入返回结果 `DownloadResult.failures`
  （`FileFailure(path, error)` 保存最终原始异常），其余文件继续，不抛文件级异常；全部文件失败也正常返回。
  外部取消、参数/认证/权限/仓库分支不存在、LFS Batch 结构协议错误、全量发布事务/日志/manifest/
  正式目录发布与清理错误等全局错误仍直接抛出。各文件仍先完整执行既有重试、续传、PUT/下载安全规则。
- 文件级失败包括：raw/LFS 实体最终传输或校验错误（重试耗尽、大小/哈希不符、非法 pointer、对象缺失）、
  单文件传输/本地写入替换错误、LFS Batch 对象级 `error`（只影响该 OID 对应路径）、共享 Batch 请求
  临时错误重试耗尽（该批涉及文件各记一条失败并继续后续批次），以及显式 `paths` 中路径不存在
  （`RepositoryFileNotFound`）。同 OID 多路径去重时，每个依赖路径各有一条失败记录；结果按输入顺序。
- 显式 `paths`（增量保留）：失败项不覆盖/删除其原有本地文件（包括 LFS pointer 已探路后实体失败的情况），
  不写入 manifest；成功项照常落盘并合并写回其记录，未选中内容不动。失败文件保留默认续传碎片供下次恢复。
- 全量 `paths=None`（精确镜像）：文件级失败视为该文件不存在，成功项继续走原暂存、恢复日志和发布事务；
  发布时照常清理非期望内容，因此失败路径的旧本地版本、未跟踪/旧碎片等也会被清理，manifest 只记录成功项。
  全部失败时执行正常空仓库同步：正式目录仅保留 `.inmind_hub` 与空 manifest，返回空成功列表与全部失败项。
- `DownloadResult` 是 `list[DownloadedFile]` 的子类，额外只读 `failures: tuple[FileFailure, ...]`；
  默认关闭或全部成功时为空元组。`FileFailure` 与 `DownloadResult` 从包根导出。

## 错误码

沿用现有：`GITEA_DOWNLOAD_ERROR` / `GITEA_DOWNLOAD_SIZE_MISMATCH` / `GITEA_LFS_INVALID_POINTER` / `GITEA_LFS_INVALID_RESPONSE` / `GITEA_LFS_OBJECT_ERROR` / `GITEA_LFS_HASH_MISMATCH` / `GITEA_LFS_DOWNLOAD_ERROR` / `GITEA_AUTHENTICATION` / `GITEA_PERMISSION_DENIED`。

新增：`GITEA_DOWNLOAD_HASH_MISMATCH`（普通文件 Git blob 内容校验失败，不自动重试）、
`INMIND_DOWNLOAD_LOCK_TIMEOUT`（等待同目录下载锁超时，HTTP 语义为 503），以及
`INMIND_HUB_RETRY_EXHAUSTED`（重试耗尽，包装原始错误码并保留 path）。

## 验收标准（M1）

1. 1000 个小文件下载总耗时相对串行基线下降 >= 60%（本地 Gitea，workers=4）。
2. 下载中断后重跑，已完成文件不重复传输（按字节数断言）。
3. 注入 3 次 502 后成功，断言退避间隔递增。
4. 全部安全约束契约测试通过（跨源无凭证、UA 固定、SHA-256 失败拒收）。
5. 同步与异步 API 各跑通一次完整下载；TransferHandle 快照与回调计数一致。
