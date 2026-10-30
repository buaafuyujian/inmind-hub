"""示例脚本共用的环境与本地文件辅助函数。"""

from __future__ import annotations

import os
from pathlib import Path

from inmind_hub import HubConfig


def require_env(name: str) -> str:
    """读取非空环境变量，缺失时给出面向示例使用者的错误。"""
    value = os.environ.get(name, '').strip()
    if not value:
        raise SystemExit(f'请先设置环境变量 {name}')
    return value


def hub_config() -> HubConfig:
    """凭证显式取自环境变量；其余传输参数仍由 SDK 自动解析。"""
    return HubConfig(
        base_url=require_env('INMIND_HUB_BASE_URL'),
        token=require_env('INMIND_HUB_TOKEN'),
    )


def collect_upload_files() -> dict[str, Path]:
    """把目录中的全部文件映射为 {仓库相对路径: 本地路径}。"""
    root = Path(os.environ.get('INMIND_HUB_UPLOAD_DIR', './upload_data')).expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f'上传目录不存在或不是目录: {root}')

    files = {path.relative_to(root).as_posix(): path for path in sorted(root.rglob('*')) if path.is_file()}
    if not files:
        raise SystemExit(f'上传目录中没有文件: {root}')
    return files
