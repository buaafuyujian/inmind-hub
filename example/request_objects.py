"""请求对象：用 DownloadRequest / UploadRequest 组织较长的参数列表。

用法：python example/request_objects.py download
     python example/request_objects.py upload
"""

from __future__ import annotations

import argparse
import os

from _common import collect_upload_files, hub_config, require_env

import inmind_hub


def download_with_request() -> None:
    request = inmind_hub.DownloadRequest(
        config=hub_config(),
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        directory=os.environ.get('INMIND_HUB_DOWNLOAD_DIR', './downloads'),
    )
    # 传请求对象时，不能再给 download 传 repo、branch 等其他参数。
    files = inmind_hub.download(request)
    print(f'下载完成，共 {len(files)} 个文件')


def upload_with_request() -> None:
    request = inmind_hub.UploadRequest(
        config=hub_config(),
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        message=os.environ.get('INMIND_HUB_COMMIT_MESSAGE', 'inmind-hub example upload'),
        author_name=require_env('INMIND_HUB_AUTHOR_NAME'),
        author_email=require_env('INMIND_HUB_AUTHOR_EMAIL'),
        files=collect_upload_files(),
        mode='commit',
    )
    # 与位置参数形态相同：默认 commit；overlay 保留未选旧文件，orphan 丢弃旧历史。
    outcome = inmind_hub.upload(request)
    print(f'提交 SHA: {outcome.commit_sha}')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('download', 'upload'))
    args = parser.parse_args()
    if args.operation == 'download':
        download_with_request()
    else:
        upload_with_request()


if __name__ == '__main__':
    main()
