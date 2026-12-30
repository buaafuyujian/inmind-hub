# inmind_hub 工程开发规范（AI 与维护者必读）

> 本文件是本仓库的强制工程规范。任何 AI 或维护者在本项目开始工作前都必须先读本文件、
> `.trellis/spec/backend/index.md` 与 `.trellis/spec/guides/commit-message-guidelines.md`，
> 再按任务读取相关子规范和契约测试。规则以“必须 / 禁止”表述的条目为硬性门禁。

## 1. 适用范围与优先级

1. 本规范适用于本仓库的源码、测试、示例、基准、文档、Trellis 记录与 Git 操作。
2. 优先级：**用户当前明确指示 / 已批准范围 > 本规范 > 通用模板或模型偏好**。若用户指示与本规范冲突，
   先指出冲突并确认，不自行扩大授权。
3. 行为契约以根 `README.md`、`docs/11-public-api.md`、`docs/03-upload.md`、`docs/01-architecture.md`
   与对应契约测试为准。本规范不替代这些文档或测试。
4. 本文件是版本化正本；`.trellis/spec/` 是 Trellis 执行清单与补充，冲突时以用户授权和正本为准。
   发现规范过时，先向用户说明，不默默按旧模板破坏当前约定。

## 2. 开工前与审批

- **先读再动手**：根 `AGENTS.md`、本文件、`.trellis/spec/guides/index.md`、相关 `backend/` 子规范、任务相关文档与测试。
- **先看现场**：执行 `git status --short --branch` 与 `git log`，确认当前 HEAD、未提交改动和上次进度；
  不覆盖、不回退、不混入用户或其他任务的改动。
- **先理解行为**：修改前搜索重复实现、调用方、公共导出、文档和测试；不要凭函数名猜行为。
- **不确定就问**：公共 API、错误消息/错误码、重试/并发/清理语义、数据格式或跨模块职责不清时先问用户，
  不猜测、不悄悄改契约。行为无法等价保持时停止该批并说明。
- **Trellis 记录进度**：非平凡、跨文件、重构或高风险工作使用 `.trellis/tasks/` 新任务；`implement.md`
  是进度唯一来源，写清基线、批准范围、API 审批表、实施步骤、实际验证结果与剩余状态。完成当前任务后
  仅归档本任务（`task.py archive ... --no-commit --skip-branch-validation`），不整理其他任务。
- **按批审批**：用户批准范围后按批实施；每批完成先验证、更新 Trellis、汇报并停下，只有收到明确
  “同意”或其他明确提交授权才可提交当前批并继续。禁止擅自 push、rebase、force、重写历史。
- **公开 API 审批**：新增/删除/改名的公开类、函数、参数、默认值、导出、模块路径、异常语义或可观察行为，
  必须在任务里逐项列出“现状→提议→理由→影响→迁移→是否破坏性”，得到用户逐项/整项明确批准后才实施；
  不把 API 变化藏在“重构优化”里。无 API 变化时审批表也要明确写“无”。

## 3. 架构与目录边界

```text
src/inmind_hub/
├── __init__.py / aio.py / api.py / sync.py / client.py / async_client.py / builders.py / requests.py / cli.py
│     公开门面、请求模型、客户端与 CLI
├── config.py / errors.py / progress.py / paths.py / lfs.py / gitattributes.py / repo_url.py / directory.py
│     可共享配置、异常/进度/路径/LFS/目录语义
├── http.py / hosts.py / retry.py / pool.py / filters.py / middlewares.py / git_transport.py / _http_rules.py
│     传输基础与观察/改写中间件
├── _composition.py          仅默认实现装配：默认 Backend/Committer/RepoApi 与内置能力判断
├── downloader/              下载策略、传输、批量、缓存、续传、锁、清单、发布事务
├── uploader/                扫描 scanning、上传 core、传输 transfer、batch、编排 orchestrate、rules
├── committer/               提交契约 base.py 与 Dulwich 纯实现 dulwich_git.py
└── providers/
    ├── base.py              跨厂商 Protocol / DTO
    ├── gitea/               唯一可用真实适配器：provider.py / commit.py / backend.py / __init__.py
    └── gitlab/              仅经用户批准的用户态骨架，所有方法直接 NotImplementedError，不可当实现使用
```

- **按能力/变化原因分包**：下载、上传、提交、Provider 各守其责；不要改成
  `controllers/services/repositories/utils` 之类的通用 Web 分层模板。
- **厂商代码进厂商子包**：`providers/<vendor>/` 放该厂商的 `provider.py`、`commit.py`、`backend.py`；
  `providers/base.py` 只放跨厂商契约；不把 Gitea REST 细节塞进通用传输层或 `committer/`。
- **私有代码有边界**：包内私有实现放所属能力包；跨能力纯私有原语用下划线模块（如 `_http_rules.py`）；
  仅当私有模块确实增多时才考虑 `_internal/`，不为一个文件或“看起来整齐”新建空目录。
- **跨模块默认装配只进组合根**：只有 `_composition.py` 可以集中创建默认具体 `GiteaBackend`、`DulwichCommitter`、
  `GiteaCommitBackend` 并判断内置实现（`GiteaBackend` 在自己的组合类内创建配套 `GiteaCommitBackend` 除外）。
  门面、客户端、上传编排不得重新直接 `new` 默认具体实现；
  需要具体类时优先协议、依赖注入或 `TYPE_CHECKING` 注解，不制造运行时反向依赖/循环导入。
- **保持公共路径稳定**：禁止为了目录美观搬动 `inmind_hub.aio/api/client/...` 等公开模块或公开导入路径。
  必须迁移时走 API 审批，更新所有内部引用、测试、文档与 `CHANGELOG` 迁移说明，并按批准决定是否保留 shim；
  不默认添加兼容壳。
- **测试镜像源码**：根测试对应顶层模块，`tests/downloader`、`uploader`、`committer`、`providers` 对应子包，
  `tests/e2e` 放真实环境测试；协议/目录测试和实现放在相邻位置，通用测试设施才上收公共位置。

## 4. 反“屎山”与简洁设计规则

1. **先保证正确、清晰，再谈复用/抽象**：坚持最小改动；不顺手做功能修复、性能优化、安全策略变更、
   依赖升级、格式重排或历史文档清理，除非它们在用户批准范围内。
2. **YAGNI**：不为假想需求新增框架、注册表、插件系统、通用工厂、万能基类、注解魔法或配置项。
   只有出现真实第二个实现或第三个重复点，才抽象稳定接缝。预留接口仅在用户明确批准时加入最小骨架，
   且必须明确标注为骨架、不可用、边界与移除/实现条件；不得自行推广为通用占位层。
3. **禁止垃圾桶模块**：不新增 `utils.py`、`common.py`、`helpers.py`、`misc.py` 收集无关逻辑；
   如果职责确实共享，放进有明确领域名的模块并限定输入/输出。
4. **去重但不硬凑**：相同业务规则出现两处以上先找单一来源；相邻字节级重复收为私有 helper；
   仅表面相似、未来变化方向不同的代码不要强并。提取后保持原调用顺序、异常类型、消息和清理时机。
5. **小步、单一目的**：一个函数/类只做一件事；优先小函数、明确参数、早返回，避免深层嵌套、
   长布尔参数串、隐式全局状态和跨层副作用。不要为行数强行拆碎简单逻辑。
6. **显式优于聪明**：使用清晰名称、直接控制流和标准库；不用 monkey patch 生产行为、动态属性魔法、
   过度元编程、宽泛 `dict[str, Any]` 业务传参或无类型事件总线。
7. **组合优先于继承**：除既有契约 Protocol、ABC 模板（如 `DownloadSyncPolicy`）和真正 is-a 子类外，
   优先组合/委托；不增加多重继承层级。
8. **不留死代码**：删除不再使用的导入、变量、分支、参数、注释代码和临时调试输出；
   不提交注释掉的旧实现，不写永远不可达的防御分支。当前唯一经用户明确批准的 `NotImplementedError`
   占位例外是 `providers/gitlab/` 骨架子包；不得据此新增其他死类/死接口。
9. **注释解释原因与契约**：模块/公共类/关键算法 docstring 说明职责、边界、失败语义和关键不变量；
   不复述显然代码、不写过期 TODO。旧决策/计划归档到 Trellis 或 ADR，不在源码堆历史叙事。
10. **默认不新增依赖**：能用 stdlib/既有 httpx、dulwich、pathspec、filelock 完成就不加包；
    依赖或构建配置变化必须单独获批并评估跨平台/锁文件/打包影响。

## 5. Python 风格与类型

以 `pyproject.toml` 为唯一配置来源，不在代码里绕过门禁：

- Python 最低支持 **3.10**（本机 `.venv` 为 CPython 3.13.5）；不写仅 3.11+ 可用的语法/标准库。
- 新文件或改动文件保持 `from __future__ import annotations` 的现有风格，使用 `X | None`、内置泛型等现代注解。
- Ruff：`target-version = "py310"`、`line-length = 120`、单引号、LF；lint 规则集 `E,F,W,I,UP,B,Q`。
  不靠 `# noqa` 压错；确需忽略必须限定规则并写原因。
- mypy：`mypy_path=src`、`packages=["inmind_hub"]`，开启未使用 ignore、冗余 cast、不可达代码警告。
  不新增无理由 `Any`、裸 `# type: ignore` 或宽泛 cast；公共函数、跨模块 helper、异步返回值必须完整注解。
- 命名：模块/函数/变量 `snake_case`，类/Protocol `CamelCase`，常量 `UPPER_SNAKE_CASE`，私有实现前导 `_`；
  标识符用英文，docstring/注释/文档/提交信息用中文（保留必要技术标识符原文）。
- 导入：stdlib → 第三方 → 本包，组间空行，包内相对导入；仅类型使用放 `TYPE_CHECKING`；
  避免模块级重依赖/导入环，保持各模块可独立导入。
- 异常处理：只捕获能处理的具体异常，不用裸 `except:`/`except Exception` 吞错；清理用 `finally`/context manager；
  保持原有 `from None`/异常链语义，不让编程错误伪装成网络错误或成功。
- 异步/资源：核心 async、同步门面薄包装；不在 async 路径做阻塞磁盘/哈希/网络调用（必要时 `asyncio.to_thread`）；
  HTTP 客户端、临时文件、锁、文件句柄、数据库式资源（本仓库为缓存/清单/锁）必须确定性关闭，whoever creates it closes it。

## 6. 行为、错误与安全红线

未经用户明确批准并配有迁移/测试/文档，禁止改变以下契约：

### 6.1 公开 API 与错误体系

- 包根 `__all__`、`providers.__all__`、公开类/函数/Protocol 签名与默认值、公开模块路径保持稳定；
  新内部模块（`_composition.py`、`_http_rules.py`、`uploader/scanning.py`、`providers/<vendor>/...`）
  未经批准不得加入公共导出。
- 使用 `errors.py` 的统一错误层级与中立名（如 `RepositoryError`、`DownloadError`、`LfsUploadError`、`PushRejected`）；
  不把后端专有命名重新扩散到通用传输层。旧兼容别名、错误码、固定中文消息、可修复/不可修复分类不得随意删改。
- 异常/日志/CLI 输出不得包含 token、Authorization/PRIVATE-TOKEN 等认证头、cookie、URL 内凭证或敏感响应正文；
  使用既有 `filters.py`/`middlewares.py` 脱敏链与 `from None` 策略，不打印 `repr(config)`/请求对象原始敏感字段。
- 错误文案对用户稳定、可操作；测试匹配固定消息时不得为过测而改弱断言。新增错误路径要给同等级类型并保留因果。

### 6.2 传输、并发、重试与状态

- HTTP 统一走 `http.py` 工厂（`trust_env=False`、指定 UA/超时）；重定向按安全规则逐跳处理，跨源不携带凭证，
  不绕过 URL/header/媒体类型校验。共享原语在 `_http_rules.py`，方向策略仍在 `downloader/rules.py`/`uploader/rules.py`。
- 保持默认值单一来源：重试默认在 `config.py` 私有常量，HTTP/上传批量/下载传输等沿用 `retry.py` 与现有策略；
  不重写自造 sleep/重试循环，不擅自改变重试次数、退避、可重试状态集合、取消时序。
- 文件级并发由 `pool.py`/`ClientPool` 与 `max_workers` 控制；下载 LFS oid 去重/上传实体去重/缓存同步必须保持原子性与计数；
  不更改锁颗粒度、排序、worker 收尾、取消传播、错误优先级（如取最小输入序号异常）或清理顺序。
- 下载：全量（`paths=None`）必须保持“暂存校验后事务发布、精确镜像当前 commit”；显式 `paths` 保持增量保留；
  不改 `.inmind_hub` 元数据目录保留/恢复、manifest 版本 3 身份校验、`.part` 续传、缓存命中、atomic replace 或安全清理边界。
- 上传：扫描（`uploader/scanning.py`）不阻塞事件循环；保持清单规整顺序、阈值兜底字面模式、LFS 指针/哈希、PUT 字节一致性、
  Batch 去重/重试、`supports_mode` 对 `commit`/`overlay`/`orphan` 的能力边界、`verify_remote`、失败不回滚已上传实体、candidate 核对不盲目重试、
  以及 `owned` Backend 关闭/注入 Backend 不关闭语义。
- Gitea 适配器仍是唯一可用真实实现；GitLab 仅为骨架子包。新的 Provider/Committer 需求先审批契约与测试，不把未实现骨架接入默认流程。

### 6.3 凭证、真实仓库与测试数据

- 生产仓库、真实用户数据、生产仓库写操作一律禁止；真实 e2e 只允许专用测试仓库/测试账号，映射遵循任务和
  `tests/e2e` 的现有配置，不改 `.env`，不输出或提交任何密钥/认证头/响应正文。
- 需要外部凭据的测试只在测试子进程内加载允许的变量，日志失败时只输出安全摘要/测试名，不落盘原始响应。
- 不把本地 `.env`、缓存、构建产物、覆盖率文件、临时目录、密钥或个人信息加入 Git；不把真实凭据写入测试夹具、注释或提交信息。

## 7. 测试规范

1. **行为变更必须带测试**：修 bug 先写能复现失败的回归测试；新功能覆盖正常/边界/失败路径；
   纯重构保持既有测试全绿，测试只可在“注入目标实现变化但断言语义不变”时改内部引用，不得删除、跳过或放宽断言凑绿。
2. **测试与实现同域**：按能力放对应 `tests/<domain>/`；优先复用 `tests/conftest.py` 的 `http_server_factory`/`object_server`/
   `threaded_server`，并发计量用 `tests/concurrency.py`，真实 e2e REST/清理用 `tests/e2e/support.py`；不复制同类夹具。
3. **分层测试**：纯逻辑用无网络单测/假实现；协议/重定向/重试/并发/原子落盘用本地 HTTP server/in-process 测试；
   真实 e2e 仅放 `tests/e2e` 并标 `@pytest.mark.e2e`，不得用 mock 冒充真实 e2e。
4. **隔离与确定性**：每个测试自建并清理临时目录/服务器/客户端（`try/finally`、fixture teardown）；不依赖测试顺序、
   共享可变全局、固定端口或真实互联网；不要用随意 `sleep` 掩盖竞态，用事件/屏障/确定性 fake。
5. **强断言**：断言输出值、异常类型/固定消息、调用次数/顺序、文件内容/元数据、关闭与无副作用；
   不只断言“抛了异常”或“覆盖到了行”。禁止吞异常/空 except 使测试假通过；保持异步资源正确 await。
6. **覆盖要求**：全量离线语句+分支覆盖率门槛 **90%**（配置 `fail_under=90`，当前基线高于此）；不得为达标加无意义 assert，
   新增分支应有有效测试。静态检查必须零错误；不把历史通过数字当作本次结果。

## 8. 必跑验证门禁

在项目根目录 `.venv` 执行（PowerShell 可先把 `.venv\Scripts` 放到 `PATH` 前）：

```powershell
ruff format --check .
ruff check .
mypy
pytest -m "not e2e" --cov=inmind_hub --cov-report=term-missing --cov-report=xml
pytest -m e2e tests/e2e   # 仅真实 e2e；必须安全加载专用环境，禁止输出来源凭据/响应正文
```

- 每个代码批至少跑相关针对性测试 + Ruff format/check + mypy + 全量非 e2e 覆盖率；最终交付或跨模块高风险改动跑
  全量真实 e2e 10 项。若改动不涉及网络但最终验收仍按用户/任务要求跑完整真实 e2e。
- 打包/发布相关改动在**仓库外系统临时目录**运行 `python -m build --outdir <temp>/dist`、`python -m twine check`，
  新建临时 venv 安装 wheel，并在仓库外 `python -I` 导入验证来自 `site-packages`、公共 `__all__`、关键路径；
  更新内部结构时确认新私有模块随 wheel 分发；结束清理临时目录，仓库不留 `dist/build`。
- 涉及公共导入/示例兼容时做非网络导入/语法冒烟（`example/`、`benchmarks/upload_scan.py`；历史 `spikes/` 只语法不执行）；
  不为了过检查触发真实上传/下载。
- 记录**真实** exit code、passed/failed/skipped、耗时与环境限制；任何失败/跳过如实说明并先修复本批，不带病提交/进入下批。
  不伪造“已验证”，不用旧日志充当新结果。

## 9. 文档、注释与变更记录

- 代码与文档同批同步：内部模块新增/职责调整更新 `docs/01-architecture.md`（包树与实际路径一致）；
  Provider 可移植性/骨架状态更新 `docs/05-portability.md`；公共 API/导入/迁移更新 `docs/11-public-api.md`；
  用户操作变化更新对应 `docs/`/README（仅在批准范围）。
- `CHANGELOG.md` 在 `[0.1.0] - 未发布` 的实际分类记录真实变化；破坏性路径/API 写清迁移；仅内部整理明确
  “无公开 API/行为变更”或标注范围，不夸大收益，不声称未做的测试/功能。
- 文档只写已实现事实；不顺手修复无关历史漂移/格式。`docs/dev/` 历史计划不要继续扩写为新产品文档。
- 文档链接/命令用 Markdown 链接引用仓库文件；路径与源树真实一致。

## 10. Git、提交与工作区卫生

- **提交信息全部中文**：标题与正文使用中文，禁止英文 Conventional Commits 前缀（如 `refactor:`/`fix:`/`docs:`），
  使用中文类型前缀（如 `重构：`、`修复：`、`测试：`、`文档：`）。技术标识符/路径/命令可保留原文，
  不含任何凭证。详见 `.trellis/spec/guides/commit-message-guidelines.md`。
- **先授权再提交**：每批经用户审查并明确“同意”/授权后，才可 `git add` 明确文件并 `git commit`；不把无关文件、
  用户的脏改动或生成物带入提交。禁止擅自 amend/rebase/reset/clean/stash/push/force；需要回退本批用普通文件编辑恢复，
  不破坏用户修改。
- 普通移动文件用文件系统/补丁编辑，提交前核对 `git status`、`git diff --check`、`git diff --stat`/必要 diff；
  提交后核对 `git status` 干净（除用户原有改动）与提交信息。
- 生成物/缓存（`.coverage`、`coverage.xml`、`.pytest-tmp`、`dist/` 等）不入库；临时文件放系统临时目录并清理。
- `.trellis`/`AGENTS.md` 等本地 AI 工作文件按项目约定维护，不用它们替代真实代码/测试证据；不清理、归档无关任务。

## 11. 提交前强制自查清单

- [ ] 我读过用户当前要求、任务 PRD/批准范围、相关工程规范与契约测试，未扩大范围。
- [ ] 改动只在批准批次/文件内；没有顺手改行为、性能策略、依赖、历史文档或用户脏改动。
- [ ] 没有新增 `utils.py/common.py/helpers.py`、死代码、未批准占位、循环导入或默认具体装配泄漏。
- [ ] 公共 API/导出/签名/错误消息/重试/并发/锁/清理语义保持；有变化则已有逐项批准、迁移说明与测试。
- [ ] 没有 token、认证头、密钥、响应正文或真实仓库敏感信息进入输出、测试、日志、文档或提交。
- [ ] 新/改行为有强断言测试；未删除、跳过或弱化原测试；测试确定、隔离、资源已清理。
- [ ] Ruff format/check、mypy、全量离线覆盖率通过；适用时真实 e2e、构建/twine/隔离导入通过；记录真实结果。
- [ ] 相关架构/可移植性/API 文档与 CHANGELOG 已同步；Trellis 进度与实际一致；提交信息全中文且已获授权。
