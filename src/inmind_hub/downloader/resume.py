"""断点续传元数据：.part 旁边的 sidecar JSON（url / oid / size / etag / lfs）。

设计要点：

- 期望大小变了、LFS/普通切换，都视为上一任务的残留碎片，调用方应删除
  .part 全量重下；
- 匹配键（``ResumeState.compatible_with``）：LFS 实体按内容寻址，
  (oid, size) 一致即可续传，URL 不参与匹配——预签名 URL 存储
  （MinIO/S3 直链）每次 Batch 返回的 URL 都不同（签名/过期时间变化），
  按 URL 匹配会让续传永久退化为全量重下；正确性由收尾的
  SHA-256 == oid 校验兜底，错配/篡改必然在收尾被哈希拦截；
  非 LFS raw 按 (url, size) 匹配（raw URL 由 commit+path 决定，天然稳定）；
  旧 sidecar 无 oid 字段时读出 None，LFS 匹配失败自动走全量重下（安全回退）；
- etag 来自服务端响应头；服务端不支持 ETag 时为 None，此时调用方跳过
  If-Range，仅靠 size 做弱校验；
- sidecar 与 .part 同生共死：成功收尾一起删除，损坏清理一起删除，
  只有"普通失败续传"状态下两者都保留。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ResumeState:
    """一次下载任务的可续传状态（不可变值对象）。"""

    url: str
    size: int
    etag: str | None
    lfs: bool
    # LFS 内容寻址键（pointer 的 sha256）；raw 下载为 None。
    oid: str | None = None

    def compatible_with(self, url: str, size: int, lfs: bool, oid: str | None = None) -> bool:
        """与当前任务是否同源同规格；不匹配即残留垃圾。

        LFS 实体按 (oid, size) 匹配，URL 不参与（预签名 URL 每次 Batch
        都变）；非 LFS raw 按 (url, size) 匹配。详见模块 docstring。
        """
        if self.lfs != lfs or self.size != size:
            return False
        if lfs and oid is not None:
            return self.oid == oid
        return self.url == url


def meta_path(partial: Path) -> Path:
    """sidecar 路径：``<name>.part`` 的元数据是 ``<name>.part.meta``。"""
    return partial.with_suffix('.part.meta')


def read_resume_state(partial: Path) -> ResumeState | None:
    """读取 sidecar；不存在、.part 缺失或内容损坏时返回 None（走全量重下）。"""
    meta = meta_path(partial)
    if not meta.exists() or not partial.exists():
        return None
    try:
        data = json.loads(meta.read_text(encoding='utf-8'))
        url = data['url']
        size = data['size']
        etag = data.get('etag')
        lfs = data['lfs']
        # 旧 sidecar 无此字段：读出 None，LFS 匹配退回全量重下（安全回退）
        oid = data.get('oid')
    except (OSError, ValueError, KeyError, TypeError):
        return None
    # 逐个校验字段类型：sidecar 可能被手工编辑或磁盘损坏，拒绝隐式信任
    if not isinstance(url, str) or type(size) is not int or type(lfs) is not bool:
        return None
    if etag is not None and not isinstance(etag, str):
        return None
    if oid is not None and not isinstance(oid, str):
        return None
    return ResumeState(url=url, size=size, etag=etag, lfs=lfs, oid=oid)


def write_resume_state(partial: Path, state: ResumeState) -> None:
    """写入 sidecar（覆盖写）；与 .part 的写入顺序无关，两者都尽力保留。"""
    payload = {
        'url': state.url,
        'size': state.size,
        'etag': state.etag,
        'lfs': state.lfs,
        'oid': state.oid,
    }
    meta_path(partial).write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def clear_resume_state(partial: Path) -> None:
    """删除 sidecar（成功收尾 / 损坏清理时与 .part 一起删除）。"""
    meta_path(partial).unlink(missing_ok=True)
