"""上传器子包：LFS 实体上传 = Batch 申请 + PUT 实体 + verify（行为平移 Label Studio lfs_client.py）。

Git 只接收 pointer 文本，实体由本包按 LFS basic transfer 协议直传对象存储，
因此宿主不需要安装 git-lfs。上传一条实体要先后经过三个阶段，本包按阶段拆成
四个模块（与下载侧 downloader 子包一一对应）：

    core.LfsUploader.upload()             编排：去重过滤、分批、进度事件、汇总结果
      ├─ batch.LfsBatchRequester          阶段一：按 LFS Batch 协议申请一批上传 action
      ├─ transfer.put_entity              阶段二：PUT 实体到对象存储（签名/匿名凭证）
      └─ transfer.verify_object           阶段三：POST {oid, size} 二次确认

模块边界刻意与职责一一对应，方便逐条对照 Label Studio 的契约测试：

- ``rules``    —— 纯函数安全规则与动作决策（分支名/URL/请求头校验、凭证策略），
  无副作用，可独立单测；
- ``batch``    —— LFS Batch 协议交互（请求、整批响应校验）；
- ``transfer`` —— 单对象传输的全部网络行为（PUT 成功码白名单、禁跳、verify）；
- ``core``     —— 只负责编排与状态（去重表、分批、进度事件），不直接碰网络细节。

安全约束总览（逐条对应 LS test_inmind_lfs.py，细节见各模块 docstring）：

S1 禁跳 action 重定向：不盲目把敏感头转发到新地址，也不让 PUT 被改写成 GET。
S2 每个 action 独立决定认证：action 自带 Authorization 优先；仅当 href 与 Gitea
   同源且 action 未给 Authorization 时回退 token 头；跨源对象存储绝不携带
   Gitea Token。Cookie 每个 action 结束清空，Batch 的 Cookie 不传入对象存储。
S3 action 头服务端不可信：键名/值逐条校验；禁 host/content-length/transfer-encoding/
   connection；服务端给的 user-agent 一律剥离，SDK 统一发 git-lfs UA（网关按此路由）。
S4 响应按成功码白名单 + text/html 拒绝（Gitea 错误页可能伪装成 200/201）。
S5 超时映射 InmindExportTimeout；网络异常 from None，原始异常里的签名 URL /
   凭证头不外泄。

范围说明：本包只负责"LFS 实体就绪"；pointer 生成与分支创建/覆盖由提交器负责
（TODO(M2)：upload_files 暂以 LFS 就绪为终点，pointer/分支由提交器里程碑实现）。
"""

from .core import LfsUploader, UploadArtifact, UploadResult
from .rules import valid_branch_name

__all__ = ['LfsUploader', 'UploadArtifact', 'UploadResult', 'valid_branch_name']
