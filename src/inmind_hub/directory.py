"""上传目录辅助函数。"""

from __future__ import annotations

from pathlib import Path


def collect_directory_files(directory: str | Path) -> dict[str, Path]:
    """递归收集目录文件，键为仓库相对路径，值为本地文件路径。"""
    root = Path(directory).expanduser()
    if not root.is_dir():
        raise ValueError(f'上传目录不存在或不是目录: {root}')
    files = {path.relative_to(root).as_posix(): path for path in sorted(root.rglob('*')) if path.is_file()}
    if not files:
        raise ValueError(f'上传目录中没有文件: {root}')
    return files
