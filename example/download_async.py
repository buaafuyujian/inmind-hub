"""异步下载：适用于 Web 服务、notebook 等已有事件循环的环境。"""

from __future__ import annotations

import asyncio
import os

from _common import hub_config, require_env

import inmind_hub


async def main() -> None:
    files = await inmind_hub.download_async(
        hub_config(),
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        directory=os.environ.get('INMIND_HUB_DOWNLOAD_DIR', './downloads'),
    )
    for file in files:
        print(f'{file.path} -> {file.local} ({file.size} bytes)')
    print(f'下载完成，共 {len(files)} 个文件')


if __name__ == '__main__':
    asyncio.run(main())
