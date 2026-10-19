# 08 无 git 二进制的上传方案评估（决策 D2 修订）

背景：用户确认上传侧不得依赖运行环境安装 git。约束保持不变：基于 default_branch 当前提交生成新提交、清除继承文件、覆盖目标分支（不保留历史）、尊重分支保护、LFS 实体仍走 Python LFS 客户端（标准协议，不涉及 git）。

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