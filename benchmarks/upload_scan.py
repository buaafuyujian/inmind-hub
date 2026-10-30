"""比较上传扫描的串行与有界并行 SHA-256；不发起网络请求。"""

from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from inmind_hub.uploader.orchestrate import _scan_one


def create_dataset(root: Path, files: int, size_mib: float) -> list[tuple[str, Path]]:
    size = int(size_mib * 1024 * 1024)
    block = bytes(range(256)) * 4096  # 1 MiB
    pairs = []
    for index in range(files):
        path = root / f'{index:06d}.bin'
        with path.open('wb') as stream:
            remaining = size
            while remaining:
                chunk = block[: min(remaining, len(block))]
                stream.write(chunk)
                remaining -= len(chunk)
        pairs.append((path.name, path))
    return pairs


def scan_serial(pairs, threshold):
    return [_scan_one(path, local, ('*.bin',), threshold) for path, local in pairs]


def scan_parallel(pairs, threshold, workers):
    with ThreadPoolExecutor(max_workers=workers) as executor:
        return list(executor.map(lambda pair: _scan_one(pair[0], pair[1], ('*.bin',), threshold), pairs))


def measure(function, repeat):
    samples = []
    for _ in range(repeat):
        start = time.perf_counter()
        artifacts = function()
        samples.append(time.perf_counter() - start)
    return samples, artifacts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--files', type=int, default=100)
    parser.add_argument('--size-mib', type=float, default=1.0)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--threshold-mib', type=float, default=10.0)
    args = parser.parse_args()
    if min(args.files, args.workers, args.repeat) < 1 or args.size_mib <= 0 or args.threshold_mib < 0:
        parser.error('files/workers/repeat 必须为正数，size-mib 必须大于 0，threshold-mib 不能为负数')

    threshold = int(args.threshold_mib * 1024 * 1024)
    with TemporaryDirectory(prefix='inmind-scan-benchmark-') as tmp:
        pairs = create_dataset(Path(tmp), args.files, args.size_mib)
        # 每种策略先在相同数据上运行一次；连续重复主要测量温缓存性能。
        serial, expected = measure(lambda: scan_serial(pairs, threshold), args.repeat)
        parallel, actual = measure(lambda: scan_parallel(pairs, threshold, args.workers), args.repeat)
        assert [(x.path, x.sha256) for x in expected] == [(x.path, x.sha256) for x in actual]

    result = {
        'files': args.files,
        'size_mib_per_file': args.size_mib,
        'workers': args.workers,
        'repeat': args.repeat,
        'serial_seconds': serial,
        'parallel_seconds': parallel,
        'best_speedup': min(serial) / min(parallel),
        'note': '温缓存微基准；用于生成多环境数据，不直接决定生产默认值',
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
