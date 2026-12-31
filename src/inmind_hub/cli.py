"""InMind Hub 命令行入口；只负责参数、展示与退出码。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path

from . import download, upload
from .config import HubConfig
from .directory import collect_directory_files
from .errors import (
    BranchNotFound,
    InmindHubError,
    RepositoryAuthenticationError,
    RepositoryFileNotFound,
    RepositoryNotFound,
    RepositoryPermissionDenied,
)
from .results import FileFailure

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_NOT_FOUND = 4
EXIT_TRANSFER = 5
EXIT_INTERRUPTED = 130


class CliUsageError(ValueError):
    pass


def _common_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--base-url', help='服务地址；默认读取 INMIND_HUB_BASE_URL')
    parser.add_argument('--workers', type=int, help='文件级并发数；默认读取 INMIND_HUB_MAX_WORKERS')
    parser.add_argument('--json', action='store_true', help='输出机器可读 JSON')
    parser.add_argument(
        '--continue-on-file-error',
        action='store_true',
        help='文件级失败只记录并跳过，继续其余文件',
    )
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='inmind', description='InMind Hub 数据集上传/下载 CLI')
    parser.add_argument('--version', action='version', version=f'inmind-hub {version("inmind-hub")}')
    commands = parser.add_subparsers(dest='command', required=True)
    common = _common_parser()

    download_parser = commands.add_parser('download', parents=[common], help='下载仓库文件树')
    download_parser.add_argument('repo', help='OWNER/REPO')
    download_parser.add_argument('--revision', default='main', help='分支名，默认 main')
    download_parser.add_argument('--local-dir', required=True, type=Path, help='本地下载目录')
    download_parser.add_argument('--paths', nargs='+', help='只下载指定仓库相对路径')
    download_parser.set_defaults(handler=_download_command)

    upload_parser = commands.add_parser('upload', parents=[common], help='上传并更新目标分支文件树')
    upload_parser.add_argument('repo', help='OWNER/REPO')
    upload_parser.add_argument('directory', type=Path, help='待上传目录')
    upload_parser.add_argument('--revision', required=True, help='目标分支')
    upload_parser.add_argument(
        '--mode',
        choices=['commit', 'overlay', 'orphan'],
        default='commit',
        help='发布完整新版本、局部叠加或仅保留本次完整快照',
    )
    upload_parser.add_argument('--message', required=True, help='提交说明')
    upload_parser.add_argument('--author-name', default=os.environ.get('INMIND_HUB_AUTHOR_NAME'))
    upload_parser.add_argument('--author-email', default=os.environ.get('INMIND_HUB_AUTHOR_EMAIL'))
    upload_parser.add_argument('--include', action='append', help='包含的 GitIgnore 风格 pattern，可重复')
    upload_parser.add_argument('--exclude', action='append', help='排除的 GitIgnore 风格 pattern，可重复')
    upload_parser.add_argument('--dry-run', action='store_true', help='只列出文件，不访问网络或生成 .gitignore')
    upload_parser.add_argument('--yes', action='store_true', help='确认上传写入；非交互环境必需')
    upload_parser.set_defaults(handler=_upload_command)
    return parser


def _config(args: argparse.Namespace) -> HubConfig:
    base_url = args.base_url or os.environ.get('INMIND_HUB_BASE_URL')
    if not base_url:
        raise CliUsageError('请通过 --base-url 或 INMIND_HUB_BASE_URL 指定服务地址')
    return HubConfig(base_url=base_url, max_workers=args.workers).resolve()


def _emit(payload: object, *, json_enabled: bool) -> None:
    if json_enabled:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _failure_payload(failure: FileFailure) -> dict[str, object]:
    error = failure.error
    if isinstance(error, InmindHubError):
        detail: object = error.to_dict()
    else:
        detail = {'code': type(error).__name__, 'message': str(error)}
    return {'path': failure.path, 'error': detail}


def _report_file_failures(failures: Sequence[FileFailure], *, json_enabled: bool) -> None:
    if json_enabled:
        return
    for failure in failures:
        print(f'失败：{failure.path}：{failure.error}', file=sys.stderr)


def _download_command(args: argparse.Namespace) -> int:
    if args.continue_on_file_error:
        files = download(
            _config(args),
            args.repo,
            args.revision,
            args.local_dir,
            paths=args.paths,
            continue_on_file_error=True,
        )
    else:
        files = download(_config(args), args.repo, args.revision, args.local_dir, paths=args.paths)
    payload = {
        'files': [{'path': item.path, 'local': str(item.local), 'size': item.size} for item in files],
        'files_total': len(files),
        'bytes_total': sum(item.size for item in files),
    }
    if args.continue_on_file_error:
        payload['failures'] = [_failure_payload(failure) for failure in files.failures]
    _emit(payload, json_enabled=args.json)
    if not args.json:
        print(f'下载完成：{len(files)} 个文件，{payload["bytes_total"]} 字节')
    if args.continue_on_file_error:
        _report_file_failures(files.failures, json_enabled=args.json)
    return EXIT_OK


def _upload_command(args: argparse.Namespace) -> int:
    files = collect_directory_files(
        args.directory,
        include=args.include,
        exclude=args.exclude,
        write_gitignore=not args.dry_run,
    )
    if args.dry_run:
        payload = {
            'dry_run': True,
            'repo': args.repo,
            'branch': args.revision,
            'files': sorted(files),
            'files_total': len(files),
            'mode': args.mode,
            'generates_gitignore': not (args.directory / '.gitignore').is_file(),
        }
        _emit(payload, json_enabled=args.json)
        if not args.json:
            for path in sorted(files):
                print(path)
            print(f'dry-run：{len(files)} 个文件，未访问网络')
        return EXIT_OK

    if not args.author_name or not args.author_email:
        raise CliUsageError('上传需要 --author-name 和 --author-email（也可设置对应环境变量）')
    if not args.yes:
        if not sys.stdin.isatty():
            raise CliUsageError('上传写入在非交互环境必须显式提供 --yes；可先使用 --dry-run')
        action = {
            'commit': '发布完整新版本',
            'overlay': '叠加更新所选文件',
            'orphan': '用完整文件树重置分支并丢弃旧历史',
        }[args.mode]
        print(f'即将{action} {args.repo}@{args.revision}，共 {len(files)} 个文件。', file=sys.stderr)
        print("输入 'yes' 继续：", end='', file=sys.stderr, flush=True)
        if sys.stdin.readline().strip().lower() != 'yes':
            print('已取消', file=sys.stderr)
            return EXIT_ERROR

    if args.continue_on_file_error:
        outcome = upload(
            _config(args),
            args.repo,
            args.revision,
            files,
            message=args.message,
            author_name=args.author_name,
            author_email=args.author_email,
            mode=args.mode,
            continue_on_file_error=True,
        )
    else:
        outcome = upload(
            _config(args),
            args.repo,
            args.revision,
            files,
            message=args.message,
            author_name=args.author_name,
            author_email=args.author_email,
            mode=args.mode,
        )
    payload = {
        'commit_sha': outcome.commit_sha,
        'base_commit': outcome.base_commit,
        'branch_created': outcome.branch_created,
        'uploaded': outcome.uploaded,
        'skipped': outcome.skipped,
        'bytes_sent': outcome.bytes_sent,
    }
    if args.continue_on_file_error:
        payload['failures'] = [_failure_payload(failure) for failure in outcome.failures]
    _emit(payload, json_enabled=args.json)
    if not args.json:
        print(f'上传完成：{outcome.commit_sha}')
    _report_file_failures(outcome.failures, json_enabled=args.json)
    return EXIT_OK


def _error_payload(exc: InmindHubError) -> dict[str, object]:
    return {'error': exc.to_dict()}


def _report_hub_error(exc: InmindHubError, code: int, json_enabled: bool) -> int:
    if json_enabled:
        print(json.dumps(_error_payload(exc), ensure_ascii=False), file=sys.stderr)
    else:
        print(f'操作失败：{exc}', file=sys.stderr)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    json_enabled = bool(getattr(args, 'json', False))
    try:
        return args.handler(args)
    except (CliUsageError, ValueError) as exc:
        if json_enabled:
            print(
                json.dumps({'error': {'code': 'CLI_USAGE', 'message': str(exc)}}, ensure_ascii=False), file=sys.stderr
            )
            return EXIT_USAGE
        parser.error(str(exc))
    except (RepositoryAuthenticationError, RepositoryPermissionDenied) as exc:
        return _report_hub_error(exc, EXIT_AUTH, json_enabled)
    except (RepositoryNotFound, BranchNotFound, RepositoryFileNotFound) as exc:
        return _report_hub_error(exc, EXIT_NOT_FOUND, json_enabled)
    except InmindHubError as exc:
        return _report_hub_error(exc, EXIT_TRANSFER, json_enabled)
    except KeyboardInterrupt:
        print('已中断', file=sys.stderr)
        return EXIT_INTERRUPTED
    except OSError as exc:
        if json_enabled:
            print(json.dumps({'error': {'code': 'LOCAL_IO', 'message': str(exc)}}, ensure_ascii=False), file=sys.stderr)
        else:
            print(f'本地文件操作失败：{exc}', file=sys.stderr)
        return EXIT_ERROR


if __name__ == '__main__':
    raise SystemExit(main())
