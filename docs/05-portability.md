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

## 网关特性的配置化

- `lfs_user_agent`：InMind 网关按 UA 分流是网关行为而非 Gitea 行为。默认保留 git-lfs UA（对标准服务端无害），配置可覆盖（INMIND_HUB_LFS_USER_AGENT）。
- base_url 组合：统一由配置注入完整地址，SDK 内部不拼接服务发现逻辑。
- 凭证：只接受显式参数，不读环境变量。

## GitNativeProvider（兜底，本阶段不实现）

对无 REST 的宿主可用 dulwich 的 `ls-remote` 等价能力（列分支）+ 浅 fetch 取 tree。仅作设计记录，不在 M0-M4 范围。