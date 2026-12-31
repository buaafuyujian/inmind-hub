# 发布质量检查

## 普通 CI

每次推送到 `main` 和 Pull Request 会执行：

- Ruff 格式检查、lint 和 mypy。
- Ubuntu / Windows 与 Python 3.10 / 3.12 矩阵中的非 e2e 测试。
- Ubuntu + Python 3.12 生成终端覆盖率明细和 `coverage.xml`，并上传覆盖率产物。
- 覆盖率门槛为 **90%**，同时启用语句与分支覆盖率。

## 构建与安装检查

独立 `package` 任务在 Ubuntu + Python 3.12 中执行：

```bash
python -m pip install build twine
python -m build
python -m twine check dist/*
```

随后在 `$RUNNER_TEMP/wheel-smoke` 新建虚拟环境安装 wheel，从仓库外目录以 `python -I` 导入包及主要公开入口，并确认导入路径位于 `site-packages`。该检查不使用 editable 环境，也不使用 `--no-deps`。

这些步骤只验证构建产物，**不会自动上传 PyPI，也不会自动创建发布**。

## 手动真实 Gitea e2e

真实 e2e 只能通过 GitHub Actions 的 **E2E** 工作流手动触发，普通 Pull Request 和推送不会运行。

前置条件：

1. 在受保护的 `release` Environment 中配置审批，并准备以下值：
   - Secrets：`INMIND_HUB_BASE_URL`、`INMIND_HUB_TOKEN`。
   - Variables：`INMIND_HUB_E2E_REPO`、`INMIND_HUB_E2E_LFS_REPO`；缺省分别为 `fyjuser/fyj-test` 和 `fyjuser/fyj-test-label-lfs`。
2. 使用专用测试账号和专用测试仓库，令牌仅授予必要权限；禁止使用生产仓库。默认分支用例会先检查保护状态，未受保护时临时提交并在 `finally` 中恢复原 HEAD，受保护则跳过。
3. 测试会写入随机分支 `committer-e2e/{uuid8}`、`upload-e2e/{uuid8}`、`download-e2e/{uuid8}`，结束后删除；默认分支恢复测试只使用专用仓库。
4. `test_committer_e2e.py` 会访问 `spike/protected` 验证保护分支拒绝写入，运行前必须确认该分支在服务端确实受保护。
5. 删除分支不会删除 LFS 对象，反复运行后需要按测试仓库策略清理遗留对象。
6. 不打印令牌、认证头或完整敏感响应；工作流会先检查环境变量是否存在，但不输出其值。

`test_download_e2e.py` 在临时目标目录验证真实下载语义：全量强制清理未跟踪文件与残留 `.git`、
真实提交前进后删除旧路径、本地修改重下且未变文件不重复读取 raw、显式 `paths` 保留其他文件与
manifest 记录、真实 LFS 实体物化/复用/损坏恢复，以及空远端树清空既有载荷。普通与 LFS 测试
分别使用 `INMIND_HUB_E2E_REPO`、`INMIND_HUB_E2E_LFS_REPO` 的临时分支；目标目录只位于
pytest 临时目录，不写入工作区。
`test_continue_on_file_error_e2e.py` 在同一组专用测试仓库的随机临时分支验证文件级容错：
`commit` 部分/全部失败仍提交成功子集或空树、`overlay`/`orphan` 全部失败的正常无变动/空根提交、
全量与指定路径下载部分/全部失败的成功发布/清理/缺失路径记录，以及真实 LFS 成功实体与注入单对象最终
失败并存时的上传、提交和下载；失败注入只在测试进程内针对指定路径，其余链路使用真实 Gitea REST/raw/LFS。

手动运行时执行：

```bash
pytest -m e2e tests/e2e
```

工作流使用固定并发组且不取消正在运行的任务，单次任务超时为 30 分钟。

## 发布前确认

- 普通 CI、构建与 wheel 隔离导入全部通过。
- 若本次修改涉及上传模式，需在专用分支分别验证：`commit` 的默认完整新版本与历史保留；`overlay` 的同名覆盖、
  新增文件、未选旧文件保留及 `.gitattributes` 处理；`orphan` 在已有分支（含默认分支）更新为无父新根、
  旧历史不再可达且并发修改仍被拒绝。至少覆盖一个普通文件和一个 LFS 文件。
- 需要真实服务验证时，手动 e2e 已审批并通过。
- 已更新 `pyproject.toml` 中的版本号和 `CHANGELOG.md`。
- 发布上传仍需单独人工执行，本仓库工作流不会自动发布。
