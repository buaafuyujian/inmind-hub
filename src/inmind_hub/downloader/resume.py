"""断点续传元数据：.part 旁边的 sidecar JSON（key / oid / size / etag / lfs）。

设计要点：

- 期望大小变了、LFS/普通切换，都视为上一任务的残留碎片，调用方应删除
  .part 全量重下；
- 匹配键（``ResumeState.compatible_with``）：LFS 实体按内容寻址，
  (oid, size) 一致即可续传，URL 不参与匹配——预签名 URL 存储
  （MinIO/S3 直链）每次 Batch 返回的 URL 都不同（签名/过期时间变化），
  按 URL 匹配会让续传永久退化为全量重下；正确性由收尾的
  SHA-256 == oid 校验兜底，错配/篡改必然在收尾被哈希拦截；
  非 LFS raw 按 (key, size) 匹配；key 是完整 URL 的 SHA-256 指纹，既保持
  原来的同源判断，又不把签名 URL、userinfo 或查询参数写到磁盘；
  旧 sidecar 无 oid 字段时读出 None，LFS 匹配失败自动走全量重下（安全回退）；
- etag / last_modified 来自服务端响应头；If-Range 优先使用强 ETag，
  没有强 ETag 时回退 Last-Modified，两者都缺失时仅靠 size 做弱校验；
- 新 sidecar 还记录 downloaded_bytes / prefix_sha256；恢复时校验前缀并截断
  未确认尾部，旧格式没有这两个字段时安全回退为全量下载；
- sidecar 与 .part 同生共死：成功收尾一起删除，损坏清理一起删除，
  只有"普通失败续传"状态下两者都保留。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .cleanup import remove_local_path

EMPTY_PREFIX_SHA256 = hashlib.sha256(b'').hexdigest()
_SHA256_RE = re.compile(r'[0-9a-f]{64}')


@dataclass(frozen=True)
class ResumeState:
    """一次下载任务的可续传状态（不可变值对象）。"""

    key: str
    size: int
    etag: str | None
    lfs: bool
    # LFS 内容寻址键（pointer 的 sha256）；raw 下载为 None。
    oid: str | None = None
    # 追加在末尾，保持既有位置参数调用兼容。
    last_modified: str | None = None
    # 新检查点必须同时具有这两个字段；None 表示需要安全重下的旧格式。
    downloaded_bytes: int | None = None
    prefix_sha256: str | None = None

    def compatible_with(self, key: str, size: int, lfs: bool, oid: str | None = None) -> bool:
        """与当前任务是否同源同规格；不匹配即残留垃圾。

        LFS 实体按 (oid, size) 匹配，key 不参与（预签名 URL 每次 Batch
        都变）；非 LFS raw 按 (key, size) 匹配。详见模块 docstring。
        """
        if self.lfs != lfs or self.size != size:
            return False
        if lfs and oid is not None:
            return self.oid == oid
        return self.key == key


def resume_key_for_url(url: str) -> str:
    """返回不可逆的 URL 指纹；sidecar 永不保存原始 URL。"""
    return hashlib.sha256(url.encode('utf-8')).hexdigest()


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
        key = data['key']
        size = data['size']
        etag = data.get('etag')
        last_modified = data.get('last_modified')
        downloaded_bytes = data.get('downloaded_bytes')
        prefix_sha256 = data.get('prefix_sha256')
        lfs = data['lfs']
        # 旧 sidecar 无此字段：读出 None，LFS 匹配退回全量重下（安全回退）
        oid = data.get('oid')
    except (OSError, ValueError, KeyError, TypeError):
        return None
    # 逐个校验字段类型：sidecar 可能被手工编辑或磁盘损坏，拒绝隐式信任
    if not isinstance(key, str) or type(size) is not int or type(lfs) is not bool:
        return None
    if etag is not None and not isinstance(etag, str):
        return None
    if last_modified is not None and not isinstance(last_modified, str):
        return None
    if downloaded_bytes is not None and type(downloaded_bytes) is not int:
        return None
    if prefix_sha256 is not None and (not isinstance(prefix_sha256, str) or not _SHA256_RE.fullmatch(prefix_sha256)):
        return None
    if (downloaded_bytes is None) != (prefix_sha256 is None):
        return None
    if oid is not None and not isinstance(oid, str):
        return None
    return ResumeState(
        key=key,
        size=size,
        etag=etag,
        last_modified=last_modified,
        lfs=lfs,
        oid=oid,
        downloaded_bytes=downloaded_bytes,
        prefix_sha256=prefix_sha256,
    )


def _meta_temporary_path(partial: Path) -> Path:
    """与正式 sidecar 同目录的临时文件，保证 replace 不跨文件系统。"""
    meta = meta_path(partial)
    return meta.with_name(meta.name + '.tmp')


def write_resume_state(partial: Path, state: ResumeState) -> None:
    """先完整写入临时 JSON，再原子替换，避免读者看到半截 sidecar。"""
    payload = {
        'key': state.key,
        'size': state.size,
        'etag': state.etag,
        'last_modified': state.last_modified,
        'downloaded_bytes': state.downloaded_bytes,
        'prefix_sha256': state.prefix_sha256,
        'lfs': state.lfs,
        'oid': state.oid,
    }
    temporary = _meta_temporary_path(partial)
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    # 写入失败不会执行到这里，上一份正式 sidecar 因而保持完整。
    temporary.replace(meta_path(partial))


def clear_resume_state(partial: Path) -> None:
    """删除正式及临时 sidecar；成功收尾和损坏清理都不得留下元数据。"""
    remove_local_path(meta_path(partial))
    remove_local_path(_meta_temporary_path(partial))
