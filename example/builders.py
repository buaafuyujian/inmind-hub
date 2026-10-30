"""Builder：链式创建请求对象，再交给 Client 执行。"""

from __future__ import annotations

import os

from _common import hub_config, require_env

import inmind_hub


def main() -> None:
    config = hub_config()
    client = inmind_hub.Client(config)
    repo = require_env('INMIND_HUB_REPO')
    branch = require_env('INMIND_HUB_BRANCH')

    download_request = (
        inmind_hub.DownloadBuilder(config)
        .repo(repo)
        .branch(branch)
        .directory(os.environ.get('INMIND_HUB_DOWNLOAD_DIR', './downloads'))
        .paths(['README.md'])
        .build()
    )
    files = client.download(download_request)
    print(f'下载完成，共 {len(files)} 个文件')

    if os.environ.get('INMIND_HUB_RUN_UPLOAD') == '1':
        upload_request = (
            inmind_hub.UploadBuilder(config)
            .repo(repo)
            .branch(branch)
            .directory(os.environ.get('INMIND_HUB_UPLOAD_DIR', './upload_data'))
            .message(os.environ.get('INMIND_HUB_COMMIT_MESSAGE', 'inmind-hub example upload'))
            .author(
                require_env('INMIND_HUB_AUTHOR_NAME'),
                require_env('INMIND_HUB_AUTHOR_EMAIL'),
            )
            .mode(inmind_hub.UploadMode.REPLACE)
            .build()
        )
        outcome = client.upload(upload_request)
        print(f'提交 SHA: {outcome.commit_sha}')


if __name__ == '__main__':
    main()
