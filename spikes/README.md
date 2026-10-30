# spikes/ —— 一次性验证脚本

本目录存放里程碑前的技术验证（spike）脚本，**不维护、不保证可运行**，
结论均已沉淀进 docs/ 决策文档；实现代码以 `src/inmind_hub/` 为准。

| 脚本 | 验证主题 | 结论去向 |
|---|---|---|
| `c13_dulwich_gitea.py` | C13：dulwich 纯 Python 提交对 Gitea 的可行性（缺父 push、分支保护报错映射等） | docs/08-gitless-upload.md（方案 A 选型）、docs/dev/commit-plan.md |

新增 spike 的约定：文件名带提交计划编号前缀（如 `c13_`），跑完把结论写进 docs/
后再提交脚本本体；若结论被后续决策推翻，脚本与文档同步标注作废。