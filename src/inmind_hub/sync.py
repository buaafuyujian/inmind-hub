"""同步门面的向后兼容 shim（C16 起实现在 api.py）。

C15 引入的 ``inmind_hub.sync`` 调用方（含本仓库 e2e）不断链；
新代码请使用包级 ``inmind_hub.upload / inmind_hub.download``
或 ``inmind_hub.api``。
"""

from .api import download, upload

__all__ = [
    'download',
    'upload',
]
