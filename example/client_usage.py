"""Client 外观：复用配置，并演示按路径下载和目录上传。"""

from __future__ import annotations

import os

from _common import hub_config, require_env

import inmind_hub


def main() -> None:
    client = inmind_hub.Client(hub_config())
    repo = require_env('INMIND_HUB_REPO')
    branch = require_env('INMIND_HUB_BRANCH')

    files = client.download(
        repo,
        branch,
        os.environ.get('INMIND_HUB_DOWNLOAD_DIR', './downloads'),
        # 省略 paths 下载完整文件树；传入路径列表则只下载指定文件。
        paths=['README.md'],
    )
    print(f'下载完成，共 {len(files)} 个文件')

    if os.environ.get('INMIND_HUB_RUN_UPLOAD') == '1':
        outcome = client.upload_directory(
            repo,
            branch,
            os.environ.get('INMIND_HUB_UPLOAD_DIR', './upload_data'),
            message=os.environ.get('INMIND_HUB_COMMIT_MESSAGE', 'inmind-hub example upload'),
            author_name=require_env('INMIND_HUB_AUTHOR_NAME'),
            author_email=require_env('INMIND_HUB_AUTHOR_EMAIL'),
            mode='replace',
        )
        print(f'提交 SHA: {outcome.commit_sha}')


if __name__ == '__main__':
    main()
