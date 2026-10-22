"""下载侧客户端池的兼容 re-export（C15 上提至 ``inmind_hub.pool``）。

ClientPool 实现已上移到包级模块，与上传侧组内并发 PUT/verify（C15）
共用；本模块保留对既有导入路径（``downloader.pool.ClientPool``）
的向后兼容。
"""

from ..pool import ClientPool

__all__ = ['ClientPool']
