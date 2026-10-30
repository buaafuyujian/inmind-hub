"""同步上传：把一个本地目录发布为目标分支的完整文件树。"""

from __future__ import annotations

import os

from _common import hub_config, require_env

import inmind_hub


def main() -> None:
    # 注意：上传清单会完整替换目标分支文件树，清单外的旧文件不会保留。
    outcome = inmind_hub.upload_directory(
        hub_config(),
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        directory=os.environ.get('INMIND_HUB_UPLOAD_DIR', './upload_data'),
        message=os.environ.get('INMIND_HUB_COMMIT_MESSAGE', 'inmind-hub example upload'),
        author_name=require_env('INMIND_HUB_AUTHOR_NAME'),
        author_email=require_env('INMIND_HUB_AUTHOR_EMAIL'),
        mode='replace',
    )
    print(f'提交 SHA: {outcome.commit_sha}')
    print(f'新建分支: {outcome.branch_created}')
    print(f'LFS 实际上传: {outcome.uploaded}，去重跳过: {outcome.skipped}')
    print(f'LFS 发送字节数: {outcome.bytes_sent}')


if __name__ == '__main__':
    main()
