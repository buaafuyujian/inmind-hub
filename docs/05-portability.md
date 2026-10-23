# 05 可移植性设计

目标：传输层只讲标准协议，换 GitLab/GitHub/Bitbucket 时只新增一个 Provider 适配器。

## 协议边界

| 层 | 协议 | 标准化 | 归属 |
|---|---|---|---|
| 提交/推送 | git smart HTTP（dulwich 纯 Python 实现） | 标准 | 传输层 committer/dulwich_git.py |
| 大文件传输 | Git LFS Batch + basic | 开放规范 | 传输层 lfs.py / uploader.py |
| 分支列表 | 各家 REST | 私有 | Provider |
| 文件树 | 各家 REST | 私有 | Provider |
| 单文件下载 URL | 各家 REST | 私有 | Provider |

若 M2 spike 后回退到 Gitea ChangeFiles API（方案 B），提交能力随之降为 Provider 私有接口，GitLab 对应物为 POST /repository/commits（actions 数组），需各写适配器；此时"换后端零改动"的承诺范围缩小为下载与 LFS 传输。

## Provider 适配点（唯一随宿主变化的部分）

```python
class RepoProvider(Protocol):
    def list_branches(self, repo) -> list[BranchInfo]
    def list_files(self, repo, ref, path) -> list[FileEntry]
    def file_download_url(self, repo, commit, path) -> tuple[url, headers]
```

### Gitea → GitLab 映射（M3 验证用）

| 能力 | Gitea | GitLab |
|---|---|---|
| 分支列表 | GET /api/v1/repos/{o}/{r}/branches | GET /api/v4/projects/:id/repository/branches |
| 文件树 | GET /api/v1/repos/{o}/{r}/contents/{path}?ref= | GET /api/v4/projects/:id/repository/tree?ref=&path= |
| 单文件下载 | GET /api/v1/repos/{o}/{r}/raw/{path}?ref={sha} | GET /api/v4/projects/:id/repository/files/:path/raw?ref={sha} |
| 认证头 | Authorization: token <t> 或 Basic | PRIVATE-TOKEN 或 Bearer |
| LFS 端点 | {repo}.git/info/lfs（约定一致） | 同 |

LFS Batch 端点按 `<remote>.git/info/lfs` 约定发现，传输层不感知宿主差异。

> **C17 修订（已搁置）**：当前无 GitLab 对接需求，GitLab 适配器暂缓实现。
> `providers/gitlab.py` 保留占位骨架（方法体抛 `NotImplementedError`，
> docstring 记录实现要点：API 前缀、PRIVATE-TOKEN 认证、tree 不带 size
> 需回改 downloader 容忍 `FileEntry.size=None` 等）；`RepoProvider` Protocol
> 即预留扩展点，届时按上表实现并把契约测试参数化到两个 Provider。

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