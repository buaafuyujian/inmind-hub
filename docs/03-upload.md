# 03 上传设计

基线：Label Studio `data_export/inmind/lfs_client.py` + `git_client.py` 现有实现。决策 D2 已修订：**不依赖系统 git 二进制**，提交器选型见 docs/08-gitless-upload.md（默认 dulwich 纯 Python git push，spike 失败回退 Gitea ChangeFiles API）。

## 总体流程

```
文件清单 → 按 max_workers 有界并行 stat；仅 LFS 文件流式计算 SHA-256，结果按下标保序
  → 判定 LFS：命中扩充版 pattern 模板（D9，见下）或大小 >= 10 MiB
  → LFS 对象按 oid 去重 → Batch(upload) 分组 50 个
  → 服务端已存在的对象（无 upload action）跳过 PUT
  → 并发 PUT 实体，同时核对实际字节数/SHA-256 与扫描 size/OID + 可选 verify
  → Committer 提交（pointer 文件 + 普通文件 + 根 .gitattributes）
     默认 Dulwich 提交器在写各 blob 前按需读取普通文件，避免预读整棵树
     已存在分支：父提交 = target HEAD；新分支/空仓库：无父根提交
     默认完整替换目标分支文件树；merge 时改为基于目标 HEAD base tree 合并
```

## 替换与合并模式

- `replace`（默认）：上传清单就是目标分支的完整新文件树，未包含的旧文件不再保留。
- `merge`：以目标 HEAD 的 base tree 为底，同名覆盖、新增文件、保留未选择的旧文件；新文件
  与旧目录、或新目录与旧文件发生冲突时，按本次上传路径替换。
- merge 通过 Gitea tree 元数据引用旧 blob SHA，不下载整棵旧文件树，也不把旧对象重复打包。
  服务端截断递归 tree 时明确失败，避免静默丢失旧文件。自定义后端需提供 `remote_tree` 与
  `remote_file`，不支持时在 LFS 上传前报错。自定义 Committer 必须通过
  `supports_mode('merge')` 明确声明支持；未声明时按仅支持 replace 处理，防止静默整树替换。
- AUTO 属性策略保留旧 `.gitattributes` 的完整行，并追加当前模板中缺失的规则；CUSTOM 仍按
  调用方内容覆盖根文件，NONE 不额外注入。

按需读取意味着提交及重试时会重新读取普通文件，上传期间应保持本地文件不变。
自定义 Committer 仍由编排层预读并接收完整 bytes，既有输入契约不变。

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

## M2 新增：并发 PUT

- Batch 分组保持 50；组内 PUT 由 ClientPool 限流（默认 4，可用 INMIND_HUB_MAX_WORKERS 调整），整次上传复用同一个池。
- 每协程独立 httpx.AsyncClient；Batch 与对象传输的客户端分离，保持现有凭证隔离结构。
- 整批验证完再 PUT 的顺序不变：缺失对象不能被误判为已存在。
- 单对象失败聚合上报；Committer 只在全部 LFS 对象就绪后执行。

## M2 新增：重试边界

- PUT/verify：连接错误、超时、5xx 可重试（指数退避）；4xx、结构非法及扫描后本地内容变化不重试。
- LFS basic PUT 是整对象语义，无 Range 上传，失败整对象重传。
- 提交器：push/HTTP 提交结果不确定（含超时）时返回 `candidate_commit` 并先核对；已落地直接返回，有效且不同的 HEAD 才可重试，探测失败保持结果未知并停止。
- 目标分支发生并发变化时抛 `BranchChanged`，默认不自动重试，避免整树覆盖他人修改。

## 可选远端核验

- `verify_remote=False` 为默认，不增加远端请求；`INMIND_HUB_VERIFY_REMOTE` 使用统一布尔解析。
- 开启后，正常推送和 candidate 恢复都会先核对目标 HEAD，再读取 candidate 的完整远端树。
- Dulwich 在构树后、推送前冻结路径/blob SHA；结果未知异常在内部携带同一元数据，恢复后不重读本地
  源文件，异常 `to_dict()` 不输出该树。远端缺失、额外路径或 SHA 不符均抛 `RemoteVerificationError`。
- HEAD 无法确认时保持 `PublishResultUnknown`，HEAD 已变化时抛 `BranchChanged`；暂不自动接受 descendant。
- 当前仅内置 DulwichCommitter 和具备完整 `remote_tree` 的后端支持；能力缺失在 LFS 上传及推送前失败。
  核验不重新下载 LFS 实体。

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
