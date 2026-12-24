"""异常处理：按具体异常与 SDK 基类分层捕获，并安全序列化错误。"""

from __future__ import annotations

import json
import os
import sys

from _common import hub_config, require_env

import inmind_hub


def main() -> int:
    try:
        inmind_hub.download(
            hub_config(),
            repo=require_env('INMIND_HUB_REPO'),
            branch=require_env('INMIND_HUB_BRANCH'),
            directory=os.environ.get('INMIND_HUB_DOWNLOAD_DIR', './downloads'),
        )
    except inmind_hub.InmindHubRetryExhausted as exc:
        print('自动重试后仍失败:', json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return 1
    except inmind_hub.DownloadLockTimeout as exc:
        print('等待同目录下载锁超时:', json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return 1
    except inmind_hub.RepositoryError as exc:
        print('仓库访问或传输失败:', json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return 1
    except inmind_hub.InmindHubError as exc:
        # 所有 SDK 异常都可由该基类捕获；to_dict() 不含 token 或响应正文。
        print('SDK 操作失败:', json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return 1

    print('下载完成')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
