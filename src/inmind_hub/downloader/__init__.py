"""下载器子包：普通文件 raw 下载 + LFS 实体下载（行为平移 Label Studio downloader.py）。

下载一条文件要先后经过四个阶段，本包按阶段拆成模块：

    policy.*SyncPolicy.run()             落地：目录锁、恢复、复用/精确发布与结果汇总
      └─ core.Downloader.fetch()          传输：有界窗口准备、批量协商、实体物化与核验
      └─ pool.ClientPool                  限流：max_workers 个长驻客户端的检出/归还
      └─ registry.OidRegistry             去重：同一 LFS oid 的 owner/waiter 协作
      └─ transfer.stream_file_to_disk()   阶段一：raw 内容流式落盘（REST 下载）
      └─ lfs.read_pointer()               阶段二：识别 LFS pointer（lfs 模块）
      └─ batch.LfsBatchRequester          阶段三：按有界对象列表批量申请 LFS action
      └─ transfer.stream_file_to_disk()   阶段四：LFS 实体下载（逐跳校验的重定向链）

模块边界刻意与职责一一对应，方便逐条对照 Label Studio 的契约测试：

- ``rules``    —— 纯函数安全规则（URL / 请求头校验），无副作用，可独立单测；
- ``transfer`` —— 单文件传输的全部网络行为（重定向、凭证、Cookie、固定/独享碎片）；
- ``replacement`` —— 单文件校验后的最终替换：直接原子替换，覆盖失败才备份切换与恢复；
- ``batch``    —— LFS Batch 协议交互（请求、响应校验、凭证回退策略）；
- ``pool``     —— 并发客户端池（池大小即并发上限，互不共享避免 cookie 竞争）；
- ``registry`` —— LFS oid 并发去重（owner 下载、waiter 复用、失败不缓存）；
- ``core``     —— 只负责传输、核验与进度，不决定目录保留/清理策略；
- ``policy``   —— 下载落地策略接口及增量保留、强制全量实现；
- ``publication`` —— 强制全量的独立目录事务，不接触网络。
- ``cleanup``  —— 本地文件、目录与链接的统一删除入口及 Windows/POSIX 差异封装。

并发语义（C10）：并发度 = config.max_workers（默认 4）；可重试失败先只在所属
文件或共享 Batch 请求内重试，耗尽或其他最终错误才 fail-fast（取消在途、未开始
不再下载、抛序号最小的失败）。串行与并发都批量协商，返回值、进度事件和错误
归属口径不变。

安全约束总览（逐条对应 LS 下载契约测试，细节见各模块 docstring）：

- REST raw 下载禁止跟随重定向；LFS 实体可跳转，逐跳验证（最多 5 跳）。
- 每跳校验 URL：仅允许无内嵌用户名密码的 HTTP(S)、无 fragment、无控制字符；
  HTTPS 来源不允许降级为 HTTP。
- 跨源（scheme/host/port）时丢弃 action 中的全部自定义凭证头，只保留
  Accept-Encoding: identity 与 LFS User-Agent，避免授权信息泄露。
- 响应 Cookie 不跨文件或重定向传播（httpx 客户端 cookie jar 每跳清空）；
  并发客户端池保证协程之间也不共享客户端。
- Provider 提供 Git blob 哈希时，普通文件在落盘前校验 SHA-1/SHA-256。
- LFS 实体逐 chunk 校验 SHA-256；下载字节数与声明不一致即失败。
- 默认写固定 .part 并保留跨调用续传；隔离模式写本次调用独享随机碎片，终败或取消只清自己的；
  校验通过后经可靠替换发布，失败清理不误删其他调用的碎片或正式文件。
- 本地按仓库目录树落盘；拒绝目录逃逸、Windows 非法名称及本地路径冲突。
- 同一 LFS oid 只下载一次；并发 waiter 复用 owner 产物，失败不缓存可重试。
- Token 不进入返回值、异常信息或文件名；网络异常不外抛原始请求/响应。
"""

from .artifacts import DownloadedFile, DownloadResult
from .core import Downloader

__all__ = ['DownloadResult', 'DownloadedFile', 'Downloader']
