# 05 可移植性设计

目标：传输层只讲标准协议，下载元数据与上传提交核对按职责拆分适配边界；换宿主时不扩张无关协议。

## 协议边界

| 层 | 协议 | 标准化 | 归属 |
|---|---|---|---|
| 提交/推送 | git smart HTTP（dulwich 纯 Python 实现） | 标准 | 传输层 committer/dulwich_git.py |
| 仓库快照/提交结果核对 | 各家 REST | 私有 | providers/gitea/commit.py |
| 大文件传输 | Git LFS Batch + basic | 开放规范 | 传输层 lfs.py / uploader.py |
| 分支列表 | 各家 REST | 私有 | RepoProvider |
| 文件树 | 各家 REST | 私有 | Provider |
| 单文件下载 URL | 各家 REST | 私有 | RepoProvider |

若 M2 spike 后回退到 Gitea ChangeFiles API（方案 B），提交能力随之降为 Provider 私有接口，GitLab 对应物为 POST /repository/commits（actions 数组），需各写适配器；此时"换后端零改动"的承诺范围缩小为下载与 LFS 传输。

## Provider 与提交后端适配点

```python
class RepoProvider(Protocol):
    async def get_branch(self, repo, branch) -> BranchInfo
    async def list_branches(self, repo) -> list[BranchInfo]
    async def list_files(self, repo, ref, path) -> list[FileEntry]
    def file_download_url(self, repo, commit, path) -> tuple[url, headers]
```

三类接口按调用时序与职责独立，不要求一个适配器实现无关能力：

| 边界 | 同步/异步 | 职责 | Gitea 实现 |
|---|---|---|---|
| `providers.base.RepoProvider` | 元数据查询异步、下载 URL 组装同步 | 分支列表、单级文件树、单文件下载地址 | `GiteaProvider` |
| `committer.base.RepoApi` | 同步 | 读取默认分支、父提交及目标分支头组成的仓库快照 | `GiteaCommitBackend` |
| `committer.base.CommitProbe` | 异步 | 核对候选提交是否成为分支头，并读取其父提交 | `GiteaCommitBackend` |
| `committer.base.MergeRepoApi` | 同步、仅 overlay 需要 | 读取 base tree 与必要的远端文本；commit、orphan 不要求 | `GiteaCommitBackend` |
| `providers.base.CommitGraphProvider` | 异步、可选 | 真实提交图判断候选是否等于/祖先于目标分支头 | `GiteaBackend` |
| `providers.base.GitObjectProvider` | 异步、可选 | 按不可变提交读取真实 Git 常规文件 blob | `GiteaBackend` + 通用 Dulwich 读取器 |
| `providers.base.LfsObjectProvider` | 异步、可选 | 对唯一 OID/size 重新取回并校验 LFS 实体 | `GiteaBackend` + 通用 LFS 回读 |
| `providers.base.DefaultBranchProvider` | 异步、可选 | 读取仓库默认分支并固定当前完整提交；省略 branch/commit 的下载需要 | `GiteaProvider` / `GiteaBackend` |
| `providers.base.CommitLookupProvider` | 异步、可选 | 验证完整提交存在并规范化为小写；不存在抛 `CommitNotFound` | `GiteaProvider` / `GiteaBackend` |

`GiteaBackend` 组合元数据、传输端点及后两个上传契约；`GiteaCommitBackend` 仅负责 Gitea REST 提交核对。其他后端若要覆盖完整上传，需同时实现 `TransportProvider`；GitLab 还
除下载 Provider 外还需提供仓库快照和提交结果核对后端；若复用内置 Dulwich 的 overlay，还需实现
`MergeRepoApi`。自定义 Committer 则通过 `supports_mode()` 声明模式能力（基线 `commit`，`overlay`、`orphan` 需显式声明），不强制绑定 Gitea 接口；
dulwich 提交器与上传编排本身不变。
`inmind_hub.uploader.CommitProbe` 是原导入路径的兼容导出，契约定义位于 `committer.base`。

### Gitea → GitLab 映射（M3 验证用）

| 能力 | Gitea | GitLab |
|---|---|---|
| 分支列表 | GET /api/v1/repos/{o}/{r}/branches | GET /api/v4/projects/:id/repository/branches |
| 文件树 | GET /api/v1/repos/{o}/{r}/contents/{path}?ref= | GET /api/v4/projects/:id/repository/tree?ref=&path= |
| 单文件下载 | GET /api/v1/repos/{o}/{r}/raw/{path}?ref={sha} | GET /api/v4/projects/:id/repository/files/:path/raw?ref={sha} |
| 仓库快照 | GET 仓库与分支接口 | 需实现 `RepoApi`，映射项目默认分支及分支头 |
| 提交结果核对 | GET 分支与 git commit 接口 | 需实现 `CommitProbe`，映射分支头及提交父 |
| 认证头 | Authorization: token <t> 或 Basic | PRIVATE-TOKEN 或 Bearer |
| LFS 端点 | {repo}.git/info/lfs（约定一致） | 同 |

LFS Batch 端点按 `<remote>.git/info/lfs` 约定发现，传输层不感知宿主差异。

> **C17 修订（已搁置）**：当前无 GitLab 对接需求，GitLab 适配器暂缓实现。
> `providers/gitlab/` 保留厂商骨架子包：`GitLabProvider`、`GitLabCommitBackend`、
> `GitLabBackend` 可实例化但不访问网络/配置/文件，所有方法直接抛 `NotImplementedError`；
> 骨架类型不从 `inmind_hub.providers` 导出，不参与默认后端选择。docstring 保留未来实现要点
> （API 前缀、PRIVATE-TOKEN 认证、tree 不带 size 等）；届时按上表完善实现与契约测试。
> GitLab 目前尚未实现，上传链路仍仅支持 Gitea。

## 网关特性的配置化

C18 收口状态（已完成项勾选）：

- [x] `lfs_user_agent`：InMind 网关按 UA 分流是网关行为而非 Gitea 行为。默认保留 git-lfs UA（对标准服务端无害），配置可覆盖（INMIND_HUB_LFS_USER_AGENT）。已贯穿下载/上传全链路并有契约测试。
- [x] `raw_user_agent`：raw 文件下载同款网关分流（git/ 前缀），默认 `git/2.40.0 (inmind-hub)`，配置可覆盖（INMIND_HUB_RAW_USER_AGENT）。由 provider 组装请求头、downloader 全链路携带，有契约测试。
- [x] base_url 组合：统一由配置注入完整地址，SDK 内部不拼接服务发现逻辑。
- [x] 凭证（D7 修订，本文件早期"不读环境变量"结论已废弃）：显式参数 > `INMIND_HUB_*` 环境变量 > 默认值；注意环境变量对同机其他进程可见，生产环境建议显式传参。
- [x] 重定向行为（C18 新增配置项）：

  | 场景 | 行为 | 配置项 |
  |---|---|---|
  | LFS 实体下载 3xx | 默认跟随，逐跳校验（跨源收窄凭据、禁 HTTPS→HTTP 降级） | `lfs_follow_redirects`（env `INMIND_HUB_LFS_FOLLOW_REDIRECTS`，默认 true）、`max_redirect_hops`（env `INMIND_HUB_MAX_REDIRECT_HOPS`，默认 5，范围 1–10） |
  | 普通 raw 文件 3xx | 固定报错（raw 端点语义上不跳转，跳转变为异常） | 不开关（设计决定） |
  | 上传 PUT 3xx | 固定报错（S1 安全不变量：防敏感头外发、防 PUT 被改写成 GET） | 不开关（设计决定） |

## GitNativeProvider（兜底，本阶段不实现）

对无 REST 的宿主可用 dulwich 的 `ls-remote` 等价能力（列分支）+ 浅 fetch 取 tree。仅作设计记录，不在 M0-M4 范围。
