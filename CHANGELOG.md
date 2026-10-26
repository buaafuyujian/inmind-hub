# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 约定。
公开面自 C16 起冻结、只做加法演进；如有破坏性变更，会在此显式标注并给出迁移说明。

## [0.1.0] - 未发布

首个版本。行为契约以 docs/ 系列文档为准。

### 新增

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
- **可移植 Provider**：`RepoProvider` 协议仅 3 个元数据方法，Gitea 内置，
  GitLab 占位骨架（C17 搁置，见 providers/gitlab.py）。
- **配置**：`HubConfig` 显式参数 > `INMIND_HUB_*` 环境变量 > 默认值；
  LFS pattern 模板为 HF ∪ ModelScope 并集，支持阈值兜底字面声明。

### 工程化

- CI：GitHub Actions 流水线（ruff check + mypy + pytest 矩阵：ubuntu/windows × py3.10/3.12，
  e2e 默认不跑）。
- 打包：PEP 561 `py.typed` 标记、PEP 639 SPDX license 表达式。
- 测试：tests/ 按 src 结构分子目录（downloader/uploader/committer/providers），
  共享设施收口于各子包 support 模块。