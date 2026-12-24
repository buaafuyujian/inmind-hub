"""带 LFS 共享缓存的下载：不同目标目录、不同进程复用已校验的 LFS 实体。

仅演示 cache_dir。SDK 默认禁用缓存且不会自动清理，本示例显式启用。
"""

from __future__ import annotations

import os
from pathlib import Path

import inmind_hub


def require_env(name: str) -> str:
    value = os.environ.get(name, '').strip()
    if not value:
        raise SystemExit(f'请先设置环境变量 {name}')
    return value


def main() -> None:
    cache_dir = Path(os.environ.get('INMIND_HUB_CACHE_DIR', '').strip() or './cache/inmind-hub-lfs').expanduser()
    config = inmind_hub.HubConfig(
        base_url=require_env('INMIND_HUB_BASE_URL'),
        token=require_env('INMIND_HUB_TOKEN'),
        cache_dir=cache_dir,
    )
    files = inmind_hub.download(
        config,
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        directory=os.environ.get('INMIND_HUB_DOWNLOAD_DIR', './downloads'),
    )
    print(f'下载完成，共 {len(files)} 个文件')
    print(f'LFS 共享缓存目录: {cache_dir.resolve()}（不会自动清理，请按需手动清理）')


if __name__ == '__main__':
    main()
