"""目录上传辅助函数与 .gitignore 过滤。"""

from __future__ import annotations

from importlib.resources import files as resource_files
from pathlib import Path

import pathspec


def _default_gitignore() -> bytes:
    return resource_files('inmind_hub').joinpath('default.gitignore').read_bytes()


def _gitignore_bytes(content: str | bytes) -> bytes:
    return content.encode('utf-8') if isinstance(content, str) else content


def collect_directory_files(
    directory: str | Path,
    *,
    gitignore_content: str | bytes | None = None,
) -> dict[str, Path]:
    """递归收集未忽略文件；已有 .gitignore 优先，否则生成调用方或默认版本。"""
    root = Path(directory).expanduser()
    if not root.is_dir():
        raise ValueError(f'上传目录不存在或不是目录: {root}')
    ignore_path = root / '.gitignore'
    if ignore_path.is_file():
        content = ignore_path.read_bytes()
    else:
        content = _default_gitignore() if gitignore_content is None else _gitignore_bytes(gitignore_content)
        ignore_path.write_bytes(content)
    try:
        spec = pathspec.GitIgnoreSpec.from_lines(content.decode('utf-8-sig').splitlines())
    except UnicodeDecodeError:
        raise ValueError(f'.gitignore 必须使用 UTF-8 编码: {ignore_path}') from None
    files = {
        path.relative_to(root).as_posix(): path
        for path in sorted(root.rglob('*'))
        if path.is_file() and not spec.match_file(path.relative_to(root).as_posix())
    }
    if not files:
        raise ValueError(f'上传目录中没有文件: {root}')
    return files
