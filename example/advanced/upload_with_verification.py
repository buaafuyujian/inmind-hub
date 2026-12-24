"""带远端核验的上传：提交后核对目标 HEAD 与候选提交的完整远端树。

仅演示 verify_remote=True，使用默认的 replace 模式上传，请使用测试仓库和专用分支运行。
核验不一致时 SDK 抛出 RemoteVerificationError；核验不会重新下载 LFS 实体。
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
        verify_remote=True,
    )
    outcome = inmind_hub.upload_directory(
        config,
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        directory=os.environ.get('INMIND_HUB_UPLOAD_DIR', './upload_data'),
        message=os.environ.get('INMIND_HUB_COMMIT_MESSAGE', 'inmind-hub example upload'),
        author_name=require_env('INMIND_HUB_AUTHOR_NAME'),
        author_email=require_env('INMIND_HUB_AUTHOR_EMAIL'),
        mode='replace',
    )
    print(f'提交 SHA: {outcome.commit_sha}')
    print('远端核验通过')


if __name__ == '__main__':
    main()
