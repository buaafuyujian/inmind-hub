# 04 性能设计

## 参数表（均可环境变量覆盖，见 01 文档）

| 参数 | 默认 | 说明 |
|---|---|---|
| max_workers | 4 | 文件级并发（异步信号量）；网关限流未知，保守取值 |
| chunk_size | 256 KiB | 流式读写块大小，沿用现有值 |
| connect_timeout | 10s | 连接超时 |
| read_timeout | 60s | 读超时（分块间） |
| max_retries | 5 | 固定预算重试入口的基础次数；流式下载可按有效进展补额，累计最多两倍 |
| backoff_base | 0.5s | 退避基数 |
| backoff_cap | 8s | 单次退避上限 |
| lfs_upload_batch_size | 50 | 上传方向每次 LFS Batch 的对象数 |
| lfs_download_batch_size | 50 | 下载方向每次 LFS Batch 的对象数 |

退避公式：`min(cap, base * 2**attempt) + uniform(0, base)`，异步实现（asyncio.sleep）。
流式 raw/LFS 下载的退避指数按累计重试次数递增；自上次续期累计净新增至少一个
`chunk_size` 的可重试失败可补满基础额度，累计重试硬上限仍为 `2 * max_retries`。

## 并发模型（D4 修订后）

- 核心为 async：httpx.AsyncClient + ClientPool(max_workers)；上传池跨 Batch 复用。
- 每协程独立 AsyncClient，保持"凭证隔离以客户端为单位"的现有约束。
- 同步外观通过 asyncio.run 获得相同并发行为，Label Studio 无需改动并发模型。
- oid 去重注册表用 asyncio.Lock；同 oid 只传一次，其余等待后复制文件（Windows 兼容优先复制）。

## 优化点与对照

| 优化 | huggingface_hub | modelscope | inmind_hub 计划 |
|---|---|---|---|
| 文件级并发 | max_workers=8 | 有 | M1/M2，默认 4，环境变量可调 |
| 断点续传 | .incomplete + Range | 有 | M1（仅下载） |
| 指数退避重试 | http_backoff | 有 | M1/M2 |
| 内容寻址缓存 | blobs/snapshots | 有 | 已完成文件 manifest 复用；跨任务 CAS 缓存暂不做 |
| 上传服务端去重 | preupload | 有 | 协议原生支持，M2 锁定测试 |
| 单文件分块并行 | hf_transfer (Rust) | 无成熟方案 | 不做（场景不足） |
| 切块去重存储 | Xet | 无 | 不做（需服务端支持） |

## 不做单文件分块并行的理由

- Range 分段下载 + 合并 + 整体 SHA-256 重算，错误归因与 .part 状态机复杂度显著上升。
- 数据集场景单文件普遍 < 1 GiB，文件级并发已吃满带宽。
- 触发条件：单文件 > 5 GiB 成为瓶颈时再立项。

## 性能验证方法

当前实现的额外约束：Gitea 优先用递归 Git Tree 获取文件清单，截断时回退逐目录迭代遍历；非 LFS 文件不做预扫描 SHA-256，避免一次无用途的完整读盘。

- 基准环境：Docker 本地 Gitea 1.24.2（与既有验收同版本）。
- 数据集：1000×100KB 小文件、50×20MiB LFS 文件、混合集。
- 指标：总耗时、传输字节数（断言去重）、重试次数；同步与异步 API 各测一遍。
- 基线：M0 平移后的串行实现。

## 可执行扫描基准

`benchmarks/upload_scan.py` 提供不依赖 Gitea 的上传 SHA-256 串行/并行对比，使用方式见
`benchmarks/README.md`。生产扫描默认仍保持串行，直到不同操作系统和磁盘环境的结果证明
有界并行具有稳定收益。
