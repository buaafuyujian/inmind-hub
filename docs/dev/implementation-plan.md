# inmind_hub 实施计划

面向 InMind 平台（Gitea 后端）的数据集上传/下载 Python SDK。设计参考 `huggingface_hub` 与 `modelscope` 的传输层模式，传输协议坚持标准 git + Git LFS，仅文件树元数据保留 per-provider REST 适配。

## 目标

- 独立 pip 包，去 Django 依赖；Label Studio 后续以依赖引用。
- 第一版补齐性能短板：文件级并发、指数退避重试、Range 断点续传、上传服务端去重。
- 同时提供同步与异步 API（异步为核心实现，同步为薄外观）。
- 零系统二进制依赖：HTTP 用 httpx，git 提交用 dulwich（纯 Python），LFS 用自实现 basic transfer。
- 传输层零私有协议：git smart HTTP + LFS basic transfer，换 GitLab 等后端时传输层零改动。
- 保留现有全部安全约束：git-lfs UA 分流兼容、跨源不携带凭证、SHA-256 强制校验、逐跳重定向验证。

## 非目标（本阶段明确不做）

- InMind 业务层：仓库搜索、可见性校验、Token 体系（调用方给定仓库名与凭证）。
- 单文件分块并行（hf_transfer 式）、Xet 切块去重：依赖服务端能力或收益场景不足。
- CLI：库稳定后再加。

## 决策记录（2026-10-19 与用户确认）

| # | 决策 | 取值 |
|---|---|---|
| D1 | 交付形态 | 独立 pip 包 `inmind-hub`（已确认） |
| D2 | 上传提交方式 | 无 git 二进制：dulwich 纯 Python git push 为首选，Gitea ChangeFiles API 为回退（见 08 文档，M2 spike 定稿） |
| D3 | 跨任务内容寻址缓存 | 本阶段不做（已确认）；背景与重启条件见 07 文档 Q3 |
| D4 | HTTP 客户端 | httpx（同步+异步同一 API；用户要求必须支持异步） |
| D5 | Python 版本 | >= 3.10（已确认） |
| D6 | 许可证 | Apache-2.0；参考 hf/ms 模式自实现，不复制源码 |
| D7 | 配置 | 显式参数 > 环境变量 > 默认值；凭证支持环境变量，显式参数优先（2026-10-19 二次修订：username 字段移除，Gitea 1.24.3 实测 token 头全链路可用） |
| D8 | 包名/发布 | inmind-hub，先完成项目再定发布方式 |
| D9 | LFS 判定 | HF Hub 默认模板 ∪ ModelScope 默认列表，可配置追加；阈值 10 MiB 沿用 |
| D10 | 进度上报 | TransferHandle 主动查询快照 + on_event 回调，两者都支持 |

## 文档索引

| 文档 | 内容 |
|---|---|
| [docs/01-architecture.md](../01-architecture.md) | 分层、同步/异步模型、包结构、配置、Provider 接口 |
| [docs/02-download.md](../02-download.md) | 下载流程、并发模型、续传与重试、进度上报 |
| [docs/03-upload.md](../03-upload.md) | 上传流程、LFS 去重、并发 PUT、Committer 提交 |
| [docs/04-performance.md](../04-performance.md) | 性能参数表、退避公式、与 hf/ms 对照、不做的优化 |
| [docs/05-portability.md](../05-portability.md) | 标准/私有协议边界、GitLab 适配映射、UA 配置化 |
| [docs/06-roadmap.md](../06-roadmap.md) | M0-M4 里程碑、测试策略、Label Studio 切换计划 |
| [docs/07-open-questions.md](../07-open-questions.md) | 开放问题确认状态 |
| [docs/08-gitless-upload.md](../08-gitless-upload.md) | 无 git 二进制上传方案评估（dulwich vs ChangeFiles API vs pygit2） |

## 里程碑概览

- **M0 骨架抽离**（约 1.5 天）：包结构 + httpx 异步核心平移 + 双入口 + 行为不变。
- **M1 下载性能**（约 1-2 天）：并发 + 重试 + Range 续传 + TransferHandle。
- **M2 上传性能 + 无 git 提交**（约 2 天）：dulwich spike → 并发 PUT + 重试 + Committer。
- **M3 Provider 收口**（约 1-2 天）：Gitea 收口，GitLab 适配验证接口设计。
- **M4 Label Studio 切换**（约 1 天）：依赖引入 + 薄适配 + 回归。
