"""异步上传：在调用方管理的事件循环中发布完整文件树。"""

from __future__ import annotations

import asyncio
import os

from _common import hub_config, require_env

import inmind_hub


async def main() -> None:
    # 默认 commit 发布完整新版本并保留旧历史；overlay 保留未选旧文件，orphan 丢弃旧历史。
    outcome = await inmind_hub.upload_directory_async(
        hub_config(),
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        directory=os.environ.get('INMIND_HUB_UPLOAD_DIR', './upload_data'),
        message=os.environ.get('INMIND_HUB_COMMIT_MESSAGE', 'inmind-hub example upload'),
        author_name=require_env('INMIND_HUB_AUTHOR_NAME'),
        author_email=require_env('INMIND_HUB_AUTHOR_EMAIL'),
        mode='commit',
    )
    print(f'提交 SHA: {outcome.commit_sha}')
    print(f'新建分支: {outcome.branch_created}')
    print(f'LFS 实际上传: {outcome.uploaded}，去重跳过: {outcome.skipped}')
    print(f'LFS 发送字节数: {outcome.bytes_sent}')


if __name__ == '__main__':
    asyncio.run(main())
