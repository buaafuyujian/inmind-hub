# inmind-hub 使用示例

这些脚本连接真实仓库，不包含模拟服务或硬编码凭证。运行前请先安装 SDK，并设置环境变量。

> **上传警告**：`upload` / `upload_async` 默认使用 replace，清单之外的旧文件会被删除。
> 需要保留未选择的旧文件时显式使用 `mode='merge'`。请先使用测试仓库和专用分支验证。

## 安装

在项目根目录执行：

```bash
pip install -e .
```

## 通用环境变量

| 变量 | 用途 | 默认值 |
| --- | --- | --- |
| `INMIND_HUB_BASE_URL` | Gitea 服务地址，如 `https://gitea.example.com` | 必填 |
| `INMIND_HUB_TOKEN` | Personal Access Token | 必填 |
| `INMIND_HUB_REPO` | 仓库全名，如 `owner/dataset` | 必填 |
| `INMIND_HUB_BRANCH` | 下载来源分支或上传目标分支 | 必填 |
| `INMIND_HUB_DOWNLOAD_DIR` | 下载目录 | `./downloads` |
| `INMIND_HUB_UPLOAD_DIR` | 待上传的本地目录，递归收集其中全部文件 | `./upload_data` |
| `INMIND_HUB_COMMIT_MESSAGE` | 提交信息 | `inmind-hub example upload` |
| `INMIND_HUB_AUTHOR_NAME` | 提交作者名 | 上传时必填 |
| `INMIND_HUB_AUTHOR_EMAIL` | 提交作者邮箱 | 上传时必填 |

SDK 自身的 `INMIND_HUB_MAX_WORKERS`、`INMIND_HUB_MAX_RETRIES` 等环境变量也可以直接使用，详见项目根目录 README。

PowerShell 配置示例（仅对当前终端会话生效）：

```powershell
$env:INMIND_HUB_BASE_URL = 'https://gitea.example.com'
$env:INMIND_HUB_TOKEN = '<personal-access-token>'
$env:INMIND_HUB_REPO = 'owner/dataset'
$env:INMIND_HUB_BRANCH = 'main'
```

上传示例还需设置：

```powershell
$env:INMIND_HUB_BRANCH = 'example-import'
$env:INMIND_HUB_AUTHOR_NAME = 'Alice'
$env:INMIND_HUB_AUTHOR_EMAIL = 'alice@example.com'
$env:INMIND_HUB_UPLOAD_DIR = './upload_data'
```

## 运行示例

在项目根目录执行：

```bash
# Builder 链式创建请求对象
python example/builders.py

# Client、指定路径下载和可选目录上传
python example/client_usage.py

# 同步 API
python example/download_sync.py
python example/upload_sync.py

# 异步 API；在已有事件循环中 await 对应的 main() 即可
python example/download_async.py
python example/upload_async.py

# 请求对象形态，二选一
python example/request_objects.py download
python example/request_objects.py upload

# 下载进度事件与最终快照
python example/progress.py

# 分层异常处理与安全错误序列化
python example/error_handling.py
```

同步 `download` / `upload` 不能在已经运行的事件循环中调用；Web 服务或 notebook 中请使用 `download_async` / `upload_async`。
