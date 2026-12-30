"""上传器子包：LFS 实体上传 = Batch 申请 + PUT 实体 + verify（行为平移 Label Studio lfs_client.py）。

Git 只接收 pointer 文本，实体由本包按 LFS basic transfer 协议直传对象存储，
因此宿主不需要安装 git-lfs。上传一条实体要先后经过三个阶段，本包按阶段拆成
六个模块（与下载侧 downloader 子包一一对应）：

    orchestrate.upload_files()            全链路编排（C15）：扫描 → LFS 实体 → 建树 → 提交
      └─ core.LfsUploader.upload()        编排：去重过滤、分批、并发/重试、进度事件、汇总
          ├─ batch.LfsBatchRequester      阶段一：按 LFS Batch 协议申请一批上传 action
          ├─ transfer.put_entity          阶段二：PUT 实体到对象存储（签名/匿名凭证）
          └─ transfer.verify_object       阶段三：POST {oid, size} 二次确认

模块边界刻意与职责一一对应，方便逐条对照 Label Studio 的契约测试：

- ``scanning``    —— 包内私有的本地扫描：清单规整、LFS 判定与哈希、有界并发、
  阈值字面模式（不由本包 __all__ 导出）；
- ``rules``       —— 纯函数安全规则与动作决策（分支名/URL/请求头校验、凭证策略），
  无副作用，可独立单测；
- ``batch``       —— LFS Batch 协议交互（请求、整批响应校验）；
- ``transfer``    —— 单对象传输的全部网络行为（PUT 成功码白名单、禁跳、verify）；
- ``recovery``    —— 包内私有的单对象 PUT 对账恢复重试（组合 ``retry.with_retry``）；
- ``core``        —— LFS 实体编排与状态（去重表、分批、并发调度、进度事件及恢复回调接线）；
- ``orchestrate`` —— 发布级编排（建树、提交、candidate_commit 核对重试；扫描委托 scanning）。

安全约束总览（逐条对应 LS test_inmind_lfs.py，细节见各模块 docstring）：

S1 禁跳 action 重定向：不盲目把敏感头转发到新地址，也不让 PUT 被改写成 GET。
S2 每个 action 独立决定认证：action 自带 Authorization 优先；仅当 href 与 Gitea
   同源且 action 未给 Authorization 时回退 token 头；跨源对象存储绝不携带
   Gitea Token。Cookie 每个 action 结束清空，Batch 的 Cookie 不传入对象存储。
S3 action 头服务端不可信：键名/值逐条校验；禁 host/content-length/transfer-encoding/
   connection；服务端给的 user-agent 一律剥离，SDK 统一发 git-lfs UA（网关按此路由）。
S4 响应按成功码白名单 + text/html 拒绝（Gitea 错误页可能伪装成 200/201）。
S5 超时映射 PublishTimeout；网络异常 from None，原始异常里的签名 URL /
   凭证头不外泄。

范围说明：core 只负责"LFS 实体就绪"；全链路发布（扫描/建树/提交/结果未知
重试）由 orchestrate.upload_files 编排。
"""

from .core import LfsUploader, UploadArtifact, UploadResult
from .orchestrate import CommitProbe, UploadOutcome, upload_files
from .rules import valid_branch_name

__all__ = [
    'CommitProbe',
    'LfsUploader',
    'UploadArtifact',
    'UploadOutcome',
    'UploadResult',
    'upload_files',
    'valid_branch_name',
]
