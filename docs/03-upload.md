# 03 上传设计

基线：Label Studio `data_export/inmind/lfs_client.py` + `git_client.py` 现有实现。决策 D2 已修订：**不依赖系统 git 二进制**，提交器选型见 docs/08-gitless-upload.md（默认 dulwich 纯 Python git push，spike 失败回退 Gitea ChangeFiles API）。

## 总体流程

```
文件清单 → 按 max_workers 有界并行 stat；仅 LFS 文件流式计算 SHA-256，结果按下标保序
  → 判定 LFS：命中扩充版 pattern 模板（D9，见下）或大小 >= 10 MiB
  → LFS 对象按 oid 去重 → 按 lfs_upload_batch_size（默认 50）分组申请 Batch(upload)
  → 服务端已存在的对象（无 upload action）跳过 PUT
  → 并发 PUT 实体，同时核对实际字节数/SHA-256 与扫描 size/OID + 可选 verify
  → Committer 提交（pointer 文件 + 普通文件 + 最终属性校正后的 .gitattributes）
     默认 Dulwich 提交器在写各 blob 前按需读取普通文件，避免预读整棵树
     commit、overlay：已存在分支父提交 = target HEAD；新分支/空仓库：无父根提交
     orphan：任意分支都创建无父新根
     commit、orphan 使用上传清单作为完整新树；overlay 基于目标 HEAD base tree 叠加
```

## 三种发布模式

- `commit`（默认）：上传清单就是完整新文件树，未包含的旧文件不再保留；已存在目标分支保留历史，
  新提交以目标 HEAD 为父提交。
- `overlay`：以目标 HEAD 的 base tree 为底，同名覆盖、新增文件、保留未选择的旧文件；新文件
  与旧目录、或新目录与旧文件发生冲突时，按本次上传路径替换；历史保留。
- `orphan`：上传清单就是完整新文件树，始终创建无父新根；适用于包括默认分支在内的任意分支，
  更新成功后目标任务分支不再可达旧历史。新分支或空仓库正常创建首个版本。即使
  `reuse_identical_commit=True`，也不会复用旧头或读取旧树；旧对象实际回收由服务端决定。
- `overlay` 通过 Gitea tree 元数据引用旧 blob SHA，不下载整棵旧文件树，也不把旧对象重复打包。
  服务端截断递归 tree 时明确失败，避免静默丢失旧文件。自定义后端需提供 `remote_tree` 与
  `remote_file`，不支持时在 LFS 上传前报错。自定义 Committer 必须通过
  `supports_mode('overlay')` 或 `supports_mode('orphan')` 明确声明非默认能力；`commit` 为默认基线，
  未声明的新能力会在写入前拒绝，防止静默改变文件范围或历史关系。
- `commit`、`orphan`、`overlay` 都仍以快照目标头做比较更新：推送前目标分支变化会失败，
  服务端分支保护或其他策略拒绝时原样上抛，不绕过保护。`orphan` 更新已有分支属于非快进更新，
  需要服务端允许；结果未知时仍先核对候选提交，不盲目重新发布。
- `overlay` 的 AUTO 属性策略保留旧根 `.gitattributes` 的完整行，追加当前模板中缺失的规则；
  `commit`、`orphan` 按当前模板生成根规则。三者都在构树前
  按本次实际存储形态校正最终生效属性；CUSTOM 仍按调用方内容覆盖根文件，NONE 不额外注入。

按需读取意味着提交及重试时会重新读取普通文件，上传期间应保持本地文件不变。
自定义 Committer 仍由编排层预读并接收完整 bytes，既有输入契约不变。

## 相同最终树复用已有提交（可选）

- `HubConfig.reuse_identical_commit` 默认关闭，环境变量 `INMIND_HUB_REUSE_IDENTICAL_COMMIT`
  沿用宽松布尔解析。仅内置 Dulwich 提交器支持；自定义 Committer 开启配置或内置后端缺少
  `remote_tree` 时，在任何上传写入前明确拒绝。
- 开启后，对已存在目标分支按 `commit`/`overlay` 与属性策略得到完整最终树，再从基础树叶在
  临时对象库重建基础树身份，仅比较树 ID。内容、模式、子目录、子模块或最终 `.gitattributes`
  任一不同都会正常创建新提交并推送；新分支、空仓库和 `orphan` 不复用已有提交。
- 完全一致时不构造 commit 对象、不调用 Git 推送；`UploadOutcome` 返回
  `commit_sha == base_commit == 已有 HEAD`、`branch_created=False`。正常新建提交的 SHA
  不会等于父提交，因此非空且相等即表示复用了已有提交；提交说明、作者不同不影响复用。
- 命中复用后完全跳过 `verify_remote` 核验；未命中时新提交仍按配置核验。扫描与 LFS
  上传/服务端去重仍按原顺序发生，本模式只省新提交与 push，不改变 `UploadOutcome` 结构。

## 扫描并发

- 扫描复用 `max_workers` 上限，单 worker 保留原串行路径；结果按下标保序。
- 多个文件同时失败时抛最小输入序号异常，取消时等待 worker 协程收尾。
- 扫描实现位于包内私有 `uploader/scanning.py`，发布级流程仍由 `orchestrate.upload_files` 编排；该模块不属于公开导出。

## 上传内容一致性

- LFS 扫描阶段记录 size 和 SHA-256；PUT 流式读取时同步统计实际交给 HTTP 传输层的字节数并
  计算 SHA-256，请求结束后与扫描值比较，不在上传后重新读取原路径。
- LFS action 显式提供的 `Content-Type` 保留原值，以兼容把请求类型纳入签名的对象存储；
  action 未指定时，PUT 使用 `application/octet-stream`，verify 使用 `application/vnd.git-lfs+json`。
- 不一致时抛出 `GITEA_LFS_UPLOAD_ERROR` 并标记为不可重试，后续 verify 和 Git 提交不会执行。
- 该检查证明请求体没有在扫描后被本地改写，不替代服务端的接收确认。对象存储若已接收错误
  内容，可能留下孤立对象，SDK 不回滚这些对象，但会阻止分支引用它们。
- 普通文件由 Committer 在构建 blob 时读取，上传及提交重试期间同样应保持源文件不变。

## LFS pattern 模板（D9 修订）

以 Hugging Face Hub 模型仓库默认 .gitattributes 模板为基线，对照 ModelScope 默认 LFS 列表取并集，形成 SDK 内置模板；HubConfig 允许追加自定义 pattern。实现 M0 时把最终清单列入代码评审，沿用现有"路径模式、不按后缀简化"的语义。

阈值兜底声明（任务 A）：未命中任何 pattern 但因大小 >= lfs_threshold 被判 LFS 的文件，上传编排会为每个路径生成根锚定字面模式（`/` 前缀 + glob 元字符反斜杠转义 + C 风格引号包裹，`config.literal_lfs_pattern`），随 CommitRequest.extra_lfs_patterns 交给提交器追加进 AUTO 策略渲染的根 .gitattributes。这保证"判定为 LFS"与"声明为 LFS"始终一致，git clone 不会拉到 pointer 文本。

## AUTO 最终属性校正

根模板之外，Dulwich 提交器在构树前按每个本次写入的非属性文件校准最终
`filter/diff/merge/text`；实现位于私有 `committer/gitattributes_overrides.py`，纯 Python，不调用系统 Git。

- 本次路径命中有效 `lfs_patterns` 且写成合法 LFS pointer，最终必须得到
  `filter=lfs diff=lfs merge=lfs -text`；仅有指针形状但路径未被判定为 LFS 的普通 bytes
  仍按普通 blob 处理。普通 blob 若继承到任一受管声明（包括只写 `-filter` 等部分 unset），
  则补齐四项精确取消；完全无声明或已完整显式取消四项是规范终态，不重复添加。
- 只修改最终树中已经存在的 `.gitattributes`，不新建目录级属性文件。目标路径的祖先链上
  选最深的已有属性文件（根文件始终由 AUTO 生成），规则写在末尾并使用相对该目录的根锚定
  字面路径。没有目录级旧规则时仍在根文件处理。
- 规则来源包括 AUTO 合并后的根文件、本次上传携带的嵌套属性，以及 `overlay` 基础树已有常规
  属性文件；不读取未上传的工作区内容，不把符号链接属性当普通规则。
- 被编辑文件中，能明确识别为同一目标文件的直接受管精确规则先安全整理：仅涉及四项时删除
  或只移除这些 token，其他属性、通配规则和无法确定的旧写法保留。整理后重新计算最终值，
  需要时只追加一条规范精确规则；已正确声明的宽泛规则不重复覆盖。
- 支持引号/转义、Git C 引号、Set/Unset/Unspecified/Value、`[attr]` 宏与内置 `binary`。
  不能可靠解释且可能触及四项的规则只触发保守的末尾覆盖，不触发删除。
- `CUSTOM`、`NONE` 不执行校正；扫描判定、LFS 传输、提交恢复与远端核验流程保持不变。

## M2 新增：并发 PUT

- 上传 Batch 大小由 `lfs_upload_batch_size` 控制，默认 50；组内 PUT 由 ClientPool 限流
  （默认 4，可用 INMIND_HUB_MAX_WORKERS 调整），整次上传复用同一个池。
- 每协程独立 httpx.AsyncClient；Batch 与对象传输的客户端分离，保持现有凭证隔离结构。
- 整批验证完再 PUT 的顺序不变：缺失对象不能被误判为已存在。
- 单对象失败聚合上报；Committer 只在全部 LFS 对象就绪后执行。

## M2 新增：重试边界

- PUT/verify：连接错误、超时、5xx 可重试（指数退避）；4xx、结构非法及扫描后本地内容变化不重试。
- LFS basic PUT 是整对象语义，无 Range 上传。PUT 已向传输层交出至少一个内容块，却因连接失败或超时
  没有拿到确定 HTTP 结果时，先用同一 OID/size 重询 upload Batch：响应不再要求 `upload` 表示实体已就绪，
  不再重发，并按刷新后的动作执行可选 verify；仍要求上传时，下一次尝试使用刷新后的 action，整对象重发
  并继续受原重试次数和退避约束。每次 PUT 尝试至多重询一次；重询沿用 Batch 的严格校验与重试预算，
  重询失败直接上抛，不退回盲目重发。明确 HTTP 响应、尚未交出内容块、非法动作以及本地哈希变化不重询。
  对账确认由本次 PUT 产生的对象计入 `uploaded`，`bytes_sent` 为该次实际交出字节数。该状态机封装在
  包内私有 `uploader/recovery.py::put_with_action_recovery`，通用退避继续复用 `retry.with_retry`；
  `core.py` 只注入 HTTP、动作校验和进度回调，串行与并发路径共用。
- 提交器：push/HTTP 提交结果不确定（含超时）时返回 `candidate_commit` 并先核对；已落地直接返回，有效且不同的 HEAD 才可重试，探测失败保持结果未知并停止。
- 目标分支发生并发变化时抛 `BranchChanged`，默认不自动重试，避免整树覆盖他人修改。

## 可选远端核验

- `verify_remote` 默认 `OFF`，可选 `METADATA`、`BLOB_CONTENT`、`FULL`；旧布尔值
  `True→METADATA`、`False→OFF`。`resolve()` 后为 `RemoteVerifyLevel` 枚举，`OFF` 为假值。
  环境变量兼容旧布尔文本，并接受 `off/metadata/blob_content/full`。
- 成功只针对本次不可变候选提交 `C`：目标分支当前 HEAD 等于 `C` 或真实提交图证明 `C` 是其后代
  即算落地；后来提交修改或删除文件不否定 `C`。目标分支改写掉 `C` 时最终核验抛 `BranchChanged`。
- 推送结果未知后的恢复与最终核验共用可达性判定：已落地不重复提交，确定未落地才按原规则重试，
  无法判断保持 `PublishResultUnknown`。`OFF` 正常路径无额外请求，只在结果未知时查询。
- `OFF` 不核验；`METADATA` 核对 `C` 的完整远端树元数据；`BLOB_CONTENT` 浅取 `C` 的树并读取
  本次清单文件的真实 Git blob（普通文件按实际字节核对，LFS 只核对 pointer）；`FULL` 再按本次
  上传清单的全部唯一 LFS OID 回读实体并核对大小、SHA-256（包括服务端已有、零 PUT 的对象），
  推送后只做一次，不复用共享缓存。
- 已确认落地后的树元数据、真实 blob、pointer 或 LFS 读取/一致性失败统一抛
  `RemoteVerificationError`，不可重试且不携带底层敏感文本；取消照常传播。
- 核验层只依赖公开可选后端能力 `CommitGraphProvider`、`GitObjectProvider`、
  `LfsObjectProvider`，不绑定 Gitea 或具体提交器。请求非 OFF 时在写入前检查所需能力，
  缺失明确拒绝；内置 Gitea 后端实现全部三项，其他后端可按需实现。`UploadOutcome` 不变。

## 服务端去重（协议原生支持）

Batch 响应中对象无 `upload` action 即服务端已有该 oid，跳过 PUT。现有 Label Studio 代码已实现该判断，M2 补契约测试锁定，并把跳过数写入结果统计。

## 沿用不变的安全约束

- 凭证全程在内存（dulwich 凭证回调），不再有 askpass 落盘脚本。
- 默认分支允许写入；尊重分支保护；已存在分支保留目标父提交，新分支使用根提交；不保留目标旧文件。
- LFS action 第一期禁止重定向；跨源不带 Gitea Token 与 Cookie；UA 固定可配置。

## 验收标准（M2）

1. spike 结论文档化：dulwich 对 Gitea 1.24.2 的浅 fetch/缺父提交 push 验证结果，及分支保护拒绝的报错映射。
2. 50 个 LFS 文件上传总耗时相对串行基线下降 >= 50%（本地 Gitea，workers=4）。
3. 重复上传同一批文件，第二次 PUT 次数为 0。
4. PUT 注入 2 次连接重置后成功；注入 400 立即失败不重试。
5. 同步与异步 API 各跑通一次完整上传。

## 可选：HF 风格分批检查点上传优化

- `HubConfig.hf_checkpointed_upload_optimization=True`（环境变量
  `INMIND_HUB_HF_CHECKPOINTED_UPLOAD_OPTIMIZATION`）默认关闭。开启后所有上传入口只多一个配置开关，
  不新增调用参数；仅内置 Gitea/Dulwich 提交器生效，自定义提交器自动回退原单提交路径。
- 私有 `UploadWorkflow` 策略由 `SingleCommitUpload`（默认原流程）与 `BatchedUpload`（逐批直提交）实现，
  选择集中于 `upload_files` 边界。批量默认上限 250 文件、普通文件载荷 100 MiB，均为内部默认值。
  生产者扫描并上传一批 LFS 实体，消费者等待并提交该批；队列容量为 1 形成背压。
- 每批是目标分支上的真实提交：首批不带后缀，后续自动追加 `(part N)`。中途失败不回滚已完成提交，
  也不使用临时引用、`upload_id` 或后台清理。
- 重跑直接以目标分支当前树判断：普通文件与 LFS pointer 按 Git blob 身份比较，已满足路径不再上传、不再提交；
  未满足路径按计划重新分批，已存在 LFS 实体仍由服务端 Batch 去重。
- `commit` 在目标存在清单外旧条目时，首批用完整提交清场并安装首批文件，后续批次用 `overlay` 增量追加；
  清场完成的后续调用按远端内容续传。`overlay` 全程增量保留未选文件。最终仍经可选远端核验并返回最后提交的 `UploadOutcome`。
- `orphan` 不做分批检查点发布；开启 `hf_checkpointed_upload_optimization` 时在写入前直接拒绝。

## 文件级容错（continue_on_file_error）

- 每次上传调用的可选关键字参数 `continue_on_file_error: bool = False`，不进入 `HubConfig`、
  不读取环境变量；包级 `upload`/`upload_async`/`upload_directory`/`upload_directory_async`、
  Client/AsyncClient、Builder、Request 对象与 CLI `--continue-on-file-error` 统一支持。默认 `False`
  完全保持既有 fail-fast/并发取消/提交契约。
- 开启后，单文件最终失败记入 `UploadOutcome.failures`（`FileFailure(path, error)`，`error` 为最终原始异常），
  其他文件继续完成；全部失败也不抛文件级异常。`uploaded`/`skipped`/`bytes_sent` 只统计成功项。
  - 扫描/读取失败：本地缺失、不可读、扫描期间变化；普通文件提交前读取失败。
  - LFS 单对象 PUT/verify 最终失败：重试耗尽、扫描后本地内容变化、不可重试对象传输错误。
  - 共享上传 Batch 请求临时错误重试耗尽：该批涉及的所有文件各记一条失败，继续后续批次。
  - 同一内容 OID 去重上传失败时，映射回所有依赖它的仓库路径，每条路径各一条失败记录；顺序按输入清单。
- 全局错误仍直接抛出、不进 `failures`：参数/路径/空清单/非 bool、认证/权限、Batch 结构协议非法、
  最终提交/推送失败（`BranchChanged`、`PushRejected`、分支保护等）、`RemoteVerificationError`、取消与中断。
  已成功上传到对象存储的 LFS 实体与较早成功批次提交不回滚。
- 单提交默认工作流：失败项视为没上传，不进入本次提交，成功项照常构树；`.gitattributes` 只在有成功项时
  按原策略生成。`commit` 以成功项发布正常完整新树，全部失败提交空树（不生成 `.gitattributes`）；
  `orphan` 同理发布无父新根/空树；`overlay` 在已有分支全部失败时仍产生树与旧 HEAD 相同的**新提交**，
  目标分支原本不存在时创建空树根提交（`base_commit=None`、`branch_created=True`）。
  `reuse_identical_commit=True` 且已有分支最终树与旧 HEAD 相同时按既有语义复用旧 HEAD、不提交不推送。
  `UploadOutcome.commit_sha` 保持非空字符串；远端核验只核对最终实际提交的成功产物。
- 与 `hf_checkpointed_upload_optimization=True` 同时开启（仅内置提交器、支持 `commit`/`overlay`）：
  各批失败只跳过对应文件并汇总到最终 `failures`；`commit` 模式首批即使成功项为零也照常按正常 commit
  清场提交成功子集（失败项/清单外旧内容不再保留），后续批次只 overlay 成功子集且零成功批次不产生空叠加提交；
  `overlay` 首批全失败仍走正常无变动/空树根 overlay 提交，后续零成功批次跳过。最终树与非分批时的成功子集一致，
  提交/推送失败仍全局抛出并保留较早成功批次。
