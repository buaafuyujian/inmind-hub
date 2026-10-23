# inmind-hub

面向 InMind 平台（Gitea 后端）的数据集上传/下载 Python SDK。
设计参考 `huggingface_hub` 与 `modelscope` 的传输层模式：传输协议坚持标准 git + Git LFS，仅文件树元数据保留 per-provider REST 适配，换 GitLab 等后端时传输层零改动。

> 当前处于早期开发阶段（M0 骨架搭建中），API 尚未冻结，暂不推荐生产使用。

## 特性

- **同步与异步双 API**：异步为核心实现（httpx AsyncClient + asyncio），同步为薄外观（自动检测运行中事件循环并给出明确错误）。
- **标准协议传输**：git smart HTTP（dulwich 纯 Python 实现提交）+ Git LFS Batch basic transfer，无私有传输协议。
- **零系统二进制依赖**：不依赖 git / git-lfs 可执行文件，pip 安装即用。
- **传输性能**：文件级并发、指数退避重试、Range 断点续传（下载）、LFS 服务端去重（上传）。
- **安全约束内建**：禁跳/逐跳重定向验证、跨源不携带凭证、SHA-256 强制校验、凭证不落盘。
- **可移植 Provider**：Gitea 内置，GitLab 适配验证接口宽度；新后端只需实现 3 个元数据方法。

## 安装

```bash
pip install inmind-hub
```

源码开发安装：

```bash
pip install -e ".[dev]"
```

要求 Python >= 3.10。

## 快速开始

```python
import inmind_hub

config = inmind_hub.HubConfig(
    base_url="https://gitea.example.com",
    username="alice",
    token="<personal-access-token>",
)

# 下载（同步外观；异步版本见 inmind_hub.aio）
handle = inmind_hub.snapshot_download(
    repo="owner/dataset",
    commit="main",
    dest_dir="./dataset",
    config=config,
)
print(handle.snapshot())

# 上传
handle = inmind_hub.upload_files(
    repo="owner/dataset",
    branch="import-task-42",
    files={"images/a.jpg": b"...", "labels/a.json": b"..."},
    message="import: task 42",
    config=config,
)
```

## 配置

优先级：显式参数 > `INMIND_HUB_*` 环境变量 > 默认值。凭证（base_url / token）也支持环境变量默认值，
显式参数优先覆盖；注意环境变量对同机其他进程可见，生产环境建议显式传参。

| 环境变量 | 字段 | 默认值 |
|---|---|---|
| `INMIND_HUB_BASE_URL` | base_url | 无 |
| `INMIND_HUB_TOKEN` | token | 无 |
| `INMIND_HUB_MAX_WORKERS` | max_workers | 4 |
| `INMIND_HUB_CONNECT_TIMEOUT` | connect_timeout | 10 |
| `INMIND_HUB_READ_TIMEOUT` | read_timeout | 60 |
| `INMIND_HUB_MAX_RETRIES` | max_retries | 5 |
| `INMIND_HUB_CHUNK_SIZE` | chunk_size | 262144 |
| `INMIND_HUB_LFS_USER_AGENT` | lfs_user_agent | `git-lfs/3.7.0 (inmind-hub basic transfer)` |
| `INMIND_HUB_HTTP_LOG` | http_log | `false`（开启内建脱敏 HTTP 日志：请求/响应 filter + 传输异常中间件，DEBUG 级） |

## 文档

| 文档 | 内容 |
|---|---|
| [docs/00-implementation-plan.md](docs/00-implementation-plan.md) | 总体实施计划与决策记录（D1-D10） |
| [docs/01-architecture.md](docs/01-architecture.md) | 分层、同步/异步模型、包结构、配置、Provider 接口 |
| [docs/02-download.md](docs/02-download.md) | 下载流程、并发模型、续传与重试、进度上报 |
| [docs/03-upload.md](docs/03-upload.md) | 上传流程、LFS 去重、并发 PUT、Committer 提交 |
| [docs/04-performance.md](docs/04-performance.md) | 性能参数表、退避公式、与 hf/ms 对照 |
| [docs/05-portability.md](docs/05-portability.md) | 标准/私有协议边界、GitLab 适配映射 |
| [docs/06-roadmap.md](docs/06-roadmap.md) | M0-M4 里程碑、测试策略 |
| [docs/07-open-questions.md](docs/07-open-questions.md) | 开放问题确认状态 |
| [docs/08-gitless-upload.md](docs/08-gitless-upload.md) | 无 git 二进制上传方案评估（dulwich vs ChangeFiles API） |
| [docs/09-commit-plan.md](docs/09-commit-plan.md) | 提交计划（C01-C20） |

## 路线图

- **M0 骨架抽离**：包结构 + httpx 异步核心平移 + 双入口，行为不变。
- **M1 下载性能**：文件级并发、指数退避重试、Range 断点续传、TransferHandle。
- **M2 上传性能 + 无 git 提交**：dulwich spike、并发 PUT、Committer。
- **M3 Provider 收口**：Gitea 收口，GitLab 适配验证接口设计。
- **M4 Label Studio 切换**：依赖引入 + 薄适配 + 回归。

## 许可证

[Apache-2.0](LICENSE)，版权所有 (c) 2026 buaafuyujian。
