"""进度观测：通过事件回调显示状态，并在结束后读取不可变快照。"""

from __future__ import annotations

import os

from _common import hub_config, require_env

import inmind_hub
from inmind_hub.progress import ProgressEvent


def show_event(event: ProgressEvent) -> None:
    # file_bytes 可能非常频繁，这里只展示开始、完成和失败事件。
    if event.kind != 'file_bytes':
        print(
            f'{event.kind}: {event.path} '
            f'({event.bytes_done}/{event.bytes_total} bytes, '
            f'files {event.files_done}/{event.files_total})'
        )


def main() -> None:
    handle = inmind_hub.TransferHandle()
    handle.on_event(show_event)

    inmind_hub.download(
        hub_config(),
        repo=require_env('INMIND_HUB_REPO'),
        branch=require_env('INMIND_HUB_BRANCH'),
        directory=os.environ.get('INMIND_HUB_DOWNLOAD_DIR', './downloads'),
        progress=handle,
    )

    snapshot = handle.snapshot()
    print(
        f'最终进度: {snapshot.files_done}/{snapshot.files_total} 个文件，'
        f'{snapshot.bytes_done}/{snapshot.bytes_total} bytes'
    )


if __name__ == '__main__':
    main()
