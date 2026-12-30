# 08 无 git 二进制的上传方案评估（决策 D2 修订）

背景：用户确认上传侧不得依赖运行环境安装 git。初始语义：完整替换目标分支文件树；已存在分支以目标 HEAD 为父提交，新分支和空仓库使用无父根提交；默认分支允许写入并尊重分支保护，LFS 实体仍走 Python LFS 客户端。

当前公开模式为 `commit`（默认）、`overlay`、`orphan`：前两者复用同一提交与推送链路；`overlay`
在构树阶段组合目标 HEAD 的 base tree，保留未冲突旧条目，不读取旧 blob，只引用远端 SHA；`orphan`
始终创建无父新根，不读取旧树或复用旧提交。能力边界见 `MergeRepoApi` 与 `supports_mode()`。
以下 spike 记录保留方案选型时的历史称法 `replace`、`merge`，分别对应现在的 `commit`、`overlay`。

git 提交实际传输的内容只有：pointer 文件（约 130 字节/个）、普通小文件、根 .gitattributes。pack 体积很小，纯 Python 构造完全可行。

## 方案 A：dulwich 纯 Python git push（首选）

dulwich 是纯 Python 的 git 协议实现（可选 Rust 加速，非必需），支持 HTTPS fetch/push 与凭证回调。

- 优点：标准 git smart HTTP 协议，换 GitLab 零改动；pip 安装无任何系统二进制；凭证全程在内存回调中，优于现有 askpass 落盘脚本。
- 关键点：新提交的父提交是 default_branch 头。两条子路径：
  - A1：dulwich 浅 fetch（depth=1）只取该头提交对象。Gitea 支持 shallow fetch，需 spike 验证。
  - A2：直接构造 parent 指向远端 SHA 的提交对象（git 允许推送本地缺失父对象的提交，服务端持有父对象即可）。更省流量，但依赖 dulwich 对缺失父对象的容忍度，需 spike 验证。
- 风险：dulwich 的 push 错误信息粒度不如 git CLI（分支保护拒绝等场景的报错映射需在 spike 中确认）；tree 构造需自行保证排序与模式位。
- 工作量：spike 0.5 天 + 实现 1 天。

## 方案 B：Gitea ChangeFiles HTTP API（回退）

流程：DELETE 目标分支（不存在则跳过）→ POST /branches 从 default_branch 头重建 → POST /repos/{o}/{r}/contents 一次提交全部文件（files 数组，content base64 内联，仅 pointer 与小文件）+ .gitattributes。

- 优点：实现最简单，无 git 语义负担；删除受保护分支会被服务端拒绝，天然尊重分支保护。
- 缺点：Gitea 私有 API（GitLab 对应物是 POST /repository/commits 的 actions 数组，需另写适配器，但同构）；删除再建分支不是原子操作，中途失败留下分支缺失状态，需记录恢复步骤；大普通文件 base64 内联有体积限制（Gitea 默认对 contents API 有大小约束，需在 spike 确认上限）。
- 工作量：实现 1 天。

## 方案 C：pygit2 / libgit2（否决）

- 构造提交要求父提交对象存在于本地 odb，而 libgit2 不支持浅 fetch，大数据集仓库需全量拉历史，不可接受。
- 虽为 pip wheel 安装无系统依赖，但仍是编译型二进制扩展，与"环境无 git"的简化初衷收益不成比例。

## 决策

M2 先做方案 A spike（0.5 天，验证 A1/A2 对 Gitea 1.24.2 的兼容性、分支保护报错映射），成功则采用 A；失败回退方案 B，并将提交能力收敛到 Provider 私有接口（因其私有性）。两种方案都封装在统一接口后：

```python
class Committer(Protocol):
    def commit_files(self, repo, branch, base_commit, files, message, config) -> str
    # files: [(path, bytes)] 仅 pointer/小文件/.gitattributes；返回新提交 SHA
```

上传编排（LFS 去重、并发 PUT、verify）与提交器解耦，两个方案可互换。
---

## C13 spike 结论（真实环境验证，2026-10-21）

spike 脚本：`spikes/c13_dulwich_gitea.py`（env 注入 token，幂等可重跑）。
环境：Gitea 1.24.3（172.19.69.113:3001），测试仓库 `fyjuser/fyj-test`。

### 结论总表

| 用例 | 结果 | 说明 |
|---|---|---|
| A1 浅 fetch（depth=1） | ✅ | 头提交 SHA 与 REST API 一致；`porcelain.fetch` 不写入本地 refs，远端映射只在 `result.refs` |
| A2 构造提交 push（退化场景） | ✅ | fyj-test 的 main 是根提交，父对象本地存在；服务端内容逐项验证通过（含 LFS pointer 文本、.gitattributes、子目录、父提交指向） |
| A2b 真·缺父 push（porcelain.push） | ❌（预期） | `MissingObjectFinder._collect_ancestors` 中 `commits.add(e)` 发生在 shallow 检查之前，标记 shallow 仍会把缺失父对象列入发送集 → `store[e]` KeyError，请求到不了服务端。**porcelain.push 无法推缺父提交** |
| **A2c 真·缺父 push（显式对象清单）** | ✅（决定性） | 底层 `client.send_pack` + 自带 `generate_pack_data`：只打包本地构造的对象（新提交 + 树 + blob），不下钻父链；服务端接受，内容交叉验证通过。**方案 A 可行，但提交器必须自定义 pack 生成器** |
| A3 force 覆盖已存在分支 | ✅ | `porcelain.push(force=True)`；旧值非新值祖先也能覆盖 |
| A4 保护分支拒绝报错 | ✅ | 见下方"报错映射" |
| A5 HTTPS + token 凭证 | ✅ | username 任意非空字符串 + token 作为 password，贯穿全部传输 |

### 报错映射（SDK 错误分类的原始素材）

- **dulwich 对"服务端拒绝单个 ref"不抛异常**：拒绝原因在 `SendPackResult.ref_status[ref]`（None=成功，str=拒绝消息），服务端消息同时写 errstream。**调用方必须检查 ref_status，否则拒绝被静默吞掉、误判成功**（spike 曾因此被误导一次）。
- 分支保护拒绝：`ref_status = "pre-receive hook declined"`；errstream 原文 `error: branch spike/protected is protected from force push`。
- **Gitea 行为备忘**：仓库所有者默认可绕过保护 push；UI 中"管理员须遵守分支保护规则"仅约束 merge，不约束 push。 spike 的对照实验：git CLI 与 dulwich 走同一服务端路径，CLI force push 被正确拒绝，证明 hook 工作正常，差异只在 dulwich 不抛异常。
- porcelain.push 非 force 时的 `DivergedBranches` 是本地预检（`check_diverged`），与服务端拒绝无关。

### 实现事实（dulwich 1.2.17）

- `get_transport_and_path(url, username=, password=)` → `(client, path)`；HTTPS Basic 用任意非空 username + token 作 password。
- `client.send_pack(path.encode(), update_refs, generate_pack_data)`：`update_refs(refs)` 返回 `{ref: new_sha}`（删除给 `ZERO_SHA`），**old 由客户端从服务端通告的 refs 快照自动填入**（协议 v0 CAS）；非快进覆盖天然成立，这就是 force push 的协议层表达。
- `dulwich.object_store.generate_unpacked_objects(store, [(oid, None), ...], ofs_delta=..., progress=...)` 生成 pack 条目迭代器；`generate_pack_data(have, want, ofs_delta, progress)` 需返回 `(count, iterator)`。
- 显式清单收集：从 new commit 走本地 store 遍历（commit→本地存在的父才下钻、tree→iteritems），缺父自然截断；服务端对重复对象去重。
- `Commit.author_timezone/commit_timezone` 必须是 int（秒级偏移，用 0）；`Tree.add()` 后 `iteritems()` 自动按 git 规则排序；Windows 下 pack 句柄不释放会拦临时目录清理，需显式 `Repo.close()`。

### 对决策的影响

方案 A（dulwich 纯 Python push）**确认可行**，提交器（C14）按 A2c 路线实现：底层 `send_pack` + 显式对象清单，不经过 `porcelain.push` 的打包器。无需回退方案 B。
