"""同步下载：递归下载指定分支的整个仓库。"""

from __future__ import annotations

import os

from _common import hub_config, require_env

import inmind_hub


def main() -> None:
    files = inmind_hub.download(
        hub_config(),
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        directory=os.environ.get('INMIND_HUB_DOWNLOAD_DIR', './downloads'),
    )
    for file in files:
        print(f'{file.path} -> {file.local} ({file.size} bytes)')
    print(f'下载完成，共 {len(files)} 个文件')


if __name__ == '__main__':
    main()
