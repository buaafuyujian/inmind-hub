# 06 里程碑与验收

## M0 骨架抽离（约 1.5 天）

- 建包结构（见 01 文档），pyproject.toml（deps: httpx, dulwich），Apache-2.0 LICENSE。
- 平移 Label Studio 现有实现，requests → httpx 异步核心 + 同步外观；去 Django 依赖（settings → HubConfig + 环境变量）。
- 扩充 LFS pattern 模板（D9：HF 基线 ∪ ModelScope 列表），清单入评审。
- 测试平移：现有 gitea/导出测试改造为 SDK 契约测试。
- 验收：行为与现有实现逐用例一致；同步/异步双入口冒烟通过。

## M1 下载性能（约 1-2 天）

- 实现 02 文档的并发、续传、重试、TransferHandle。
- 验收：02 文档 5 条验收标准全过。

## M2 上传性能 + 无 git 提交（约 2 天）

- spike（0.5 天）：dulwich 对 Gitea 1.24.2 的浅 fetch / 缺父提交 push、分支保护报错映射；结论写入 08 文档。失败回退 ChangeFiles API。
- 实现 03 文档的并发 PUT、重试边界、去重契约测试、Committer。
- e2e：Docker Gitea 1.24.2 真实 Git/LFS 全流程。
- 验收：03 文档 5 条验收标准全过。

## M3 Provider 收口（约 1-2 天）

- GiteaProvider 收口三个适配方法；新增 GitLabProvider 验证接口宽度（<= 200 行目标）。
- UA/重定向等网关特性配置化（05 文档）。
- 验收：同一组传输层契约测试在两个 Provider 上通过。

## M4 Label Studio 切换（约 1 天）

- Label Studio 以依赖引入 inmind_hub；downloader/lfs_client/git_client 改为薄适配。
- 原实现注释保留并注明迁移与回滚方法（项目约定）。
- 回归：test_inmind_gitea.py、导出测试、EmptyState.test.tsx、前端构建。

## 测试策略

- unit：pointer 解析、退避序列、路径安全、配置合并（参数/环境变量优先级）、oid 去重并发。
- contract：pytest-httpserver 模拟 Gitea/LFS 端点，覆盖全部安全约束（跨源凭证、UA、重定向、校验失败）。
- e2e：Docker Gitea 1.24.2，普通文件 + LFS + 分支保护全链路；同步/异步双入口。
- Windows 兼容：.part 原子替换、仓库目录树安全落盘策略、事件循环嵌套检测，专项测试。

## 风险

| 风险 | 缓解 |
|---|---|
| dulwich push 与 Gitea 兼容性问题 | M2 前置 spike，回退方案 B 已设计 |
| httpx 与 requests 行为差异导致安全约束回归 | M0 逐条契约测试对照 |
| 同步外观在 Jupyter/ASGI 等已有事件循环环境被误用 | 检测运行中 loop 并给出明确错误提示 |
| 并发改变错误归因语义 | 聚合错误逐文件带 path，契约测试锁定 |
| 网关对并发 PUT 限流 | workers 默认 4，环境变量可调，e2e 实测后定默认 |