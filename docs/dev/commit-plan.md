# 09 提交计划

实施按提交（commit）粒度推进。原则：

- 每个提交可独立通过测试、可单独 review；不提交半成品。
- 功能与对应测试在同一提交内。
- 提交信息格式：`<type>: <中文简述>`，type ∈ chore / feat / test / spike / docs / perf。
- 顺序即依赖顺序，原则上不跳步；spike 结论为"回退方案 B"时，对应提交内容按 08 文档替换。

## M0 骨架抽离

### C01 chore: 包骨架与工程配置
- 内容：pyproject.toml（name=inmind-hub，python>=3.10，deps=httpx,dulwich；dev deps=pytest,pytest-asyncio,pytest-httpserver）、src 布局、ruff 配置、LICENSE(Apache-2.0)。
- 验收：`pip install -e .[dev]` 成功，`pytest` 空跑通过。

### C02 feat(errors): 错误码体系
- 内容：errors.py，平移 Label Studio 现有错误码（GITEA_* / INMIND_*），异常基类带 code/path/status_code；新增 INMIND_HUB_RETRY_EXHAUSTED。
- 测试：错误码唯一性、异常不携带凭证的序列化测试。

### C03 feat(config): HubConfig 与环境变量合并
- 内容：显式参数 > INMIND_HUB_* 环境变量 > 默认值；凭证字段禁止环境变量来源；LFS pattern 模板（HF ∪ ModelScope 并集）内置清单。
- 测试：优先级合并、凭证拒绝环境变量、pattern 匹配（含路径模式）。

### C04 feat(http): httpx 客户端工厂与异步退避
- 内容：http.py（AsyncClient 工厂：trust_env 等价关闭、UA、超时）；retry.py（指数退避，asyncio.sleep）。
- 测试：退避间隔序列、可重试/不可重试错误分类、UA 固定。

### C05 feat(lfs): pointer 解析与生成
- 内容：lfs.py 的 pointer 部分平移（1KB 有界读取、严格格式、扩展拒绝）。
- 测试：正常 pointer、损坏 pointer、超长、扩展字段拒绝。

### C06 feat(providers): RepoProvider 接口与 GiteaProvider
- 内容：providers/base.py 三方法接口；providers/gitea.py（分支全分页、单目录文件树、raw 下载 URL 组装）；SUPPORTED_EXTENSIONS 过滤逻辑由调用方注入，SDK 不过滤。
- 测试：pytest-httpserver 模拟 Gitea，覆盖分页、空 path 根目录、目录/文件类型区分。

### C07 feat(download): 串行下载器（行为平移）
- 内容：downloader.py 串行版，httpx 异步实现；全部安全约束（禁跳、逐跳验证、跨源清凭证、Cookie 清理、SHA-256、.part 原子替换、路径编号）。
- 测试：平移 Label Studio 现有下载契约测试，逐条对应安全约束。
- 备注：此提交完成后下载能力与原实现等价，是性能基线。

### C08 feat(progress): TransferHandle
- 内容：progress.py，snapshot() 主动查询 + on_event 回调（file_start/file_bytes/file_done）；线程/协程安全。
- 测试：快照与回调计数一致、并发写安全。

### C09 feat(upload): 串行 LFS 上传客户端（行为平移）
- 内容：lfs.py Batch 上传 + uploader.py 串行 PUT/verify；oid 去重；服务端已有对象跳过；全部安全约束（禁跳、跨源无 Token、UA）。
- 测试：平移现有上传契约测试 + 去重跳过断言。
- 备注：此提交不含提交器；upload_files 暂以 LFS 就绪为终点，标记 TODO(M2)。

## M1 下载性能

### C10 perf(download): 文件级并发
- 内容：asyncio.Semaphore 并发、每协程独立 AsyncClient、oid 注册表 asyncio.Lock。
- 测试：并发正确性、同 oid 只传一次、单文件失败聚合带 path、1000 小文件基准（>= 60% 提速）。

### C11 perf(download): Range 断点续传
- 内容：.part 存在时 Range 续传、206 校验、已存在部分流式补算 SHA-256。
- 测试：中断重跑不重复传输、etag 变化全量重下、续传后 hash 正确。

### C12 perf(download): 重试接入
- 内容：流式层接入 C04 退避；每次重试自动续传。
- 测试：3 次 502 后成功、4xx 不重试、重试耗尽抛 INMIND_HUB_RETRY_EXHAUSTED。

## M2 上传性能 + 无 git 提交

### C13 spike: dulwich 对 Gitea 的提交验证
- 内容：spike 脚本 + 结论文档（追加到 08 文档）：浅 fetch 头提交、缺父提交 push、force 更新引用、分支保护拒绝的报错映射、凭证回调。
- 验收：结论明确 A 可行 / 回退 B，更新 08 文档与 README D2。

### C14 feat(committer): 提交器实现
- 内容：committer/base.py + dulwich_git.py（spike 成功）或 gitea_http.py（回退）；构造树（pointer+普通文件+.gitattributes）、父提交=default_branch 固定 SHA、覆盖目标分支、candidate_commit 契约。
- 测试：Docker Gitea 1.24.2 e2e：提交内容正确、分支保护被拒、默认分支保护。

### C15 perf(upload): 并发 PUT 与重试
- 内容：组内并发 PUT/verify、退避接入、candidate_commit 整体重试 2 次。
- 测试：50 个 LFS 基准（>= 50% 提速）、连接重置重试、400 不重试、重复上传 PUT 数为 0。

### C16 feat(api): 公开 API 收口与同步外观
- 内容：api.py 同步外观（asyncio.run 包装、运行中事件循环检测报错）、aio.py 导出、__init__.py 公开面冻结、upload_files 接提交器。
- 测试：同步/异步双入口各跑通完整下载+上传；事件循环嵌套给出明确错误。

## M3 Provider 收口

### C17 feat(providers): GitLabProvider
- 内容：providers/gitlab.py（按 05 文档映射表）；目标 <= 200 行。
- 测试：同一组传输层契约测试跑在两个 Provider 上；接口过宽时回改 base.py 并记录原因。

### C18 chore: 网关特性配置化收尾
- 内容：LFS UA、重定向开关等配置项收口；文档同步（05 文档勾选完成项）。

## M4 Label Studio 切换（在 label-studio 仓库提交）

### C19 (label-studio) feat: 引入 inmind-hub 依赖并薄适配
- 内容：data_import/inmind/downloader.py、data_export/inmind/{lfs_client,git_client}.py 改为调用 SDK；原实现注释保留并注明迁移与回滚方法；settings → HubConfig 映射。
- 测试：test_inmind_gitea.py、导出测试全绿。

### C20 (label-studio) test: 回归与前端验证
- 内容：EmptyState.test.tsx、导出面板测试、前端构建、手工联调入口回归。
- 验收：导入/导出全链路与切换前行为一致。

## 备注

- C13 是唯一可能改变后续提交内容的节点；若回退方案 B，C14 按 ChangeFiles API 实现，05 文档承诺范围同步修订。
- C19/C20 在 label-studio 仓库进行，遵循该仓库的中文注释与停用保留约定。
- 基准测试脚本随 C10/C15 入库（tests/e2e/bench_*.py），数据写入提交信息。