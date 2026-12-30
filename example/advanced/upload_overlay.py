"""overlay 上传：覆盖同名、新增文件，并保留未选择的远端旧文件。

仅演示上传模式，请使用测试仓库和专用分支运行。
"""

from __future__ import annotations

import os

import inmind_hub


def require_env(name: str) -> str:
    value = os.environ.get(name, '').strip()
    if not value:
        raise SystemExit(f'请先设置环境变量 {name}')
    return value


def main() -> None:
    config = inmind_hub.HubConfig(
        base_url=require_env('INMIND_HUB_BASE_URL'),
        token=require_env('INMIND_HUB_TOKEN'),
    )
    outcome = inmind_hub.upload_directory(
        config,
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        directory=os.environ.get('INMIND_HUB_UPLOAD_DIR', './upload_data'),
        message=os.environ.get('INMIND_HUB_COMMIT_MESSAGE', 'inmind-hub example upload'),
        author_name=require_env('INMIND_HUB_AUTHOR_NAME'),
        author_email=require_env('INMIND_HUB_AUTHOR_EMAIL'),
        mode=inmind_hub.UploadMode.OVERLAY,  # 默认 commit 会删除未选择的旧文件
    )
    print(f'提交 SHA: {outcome.commit_sha}')


if __name__ == '__main__':
    main()
