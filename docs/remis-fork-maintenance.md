# Remis Fork 维护指南

## 分支职责

| 分支 | 读者与入口 | 维护规则 |
| --- | --- | --- |
| `main` | 想使用或比对官方 Remis 的维护者 | 跟随官方 `main`，接收官方项目、术语、Agent API、MCP、翻译和桌面能力。 |
| `agentic` | 希望用自己的 Agent 控制翻译，或为新游戏接入 Remis 的开发者 | 在官方能力上提供可恢复的工作流、稳定 API、可测试的游戏接入约定和最小示例。自带 Agent 用同样的项目、术语、审校与归档服务。 |
| `endless-sky` | 希望复刻简体中文流程、复用术语、跟进 Endless Sky 上游的人 | 消费已验收的 `agentic`，维护 ES 原生数据适配、项目和术语发行模板、增量与发布入口，随支持的游戏基线发版。 |

升级顺序为官方 → Fork `main` → `agentic` → `endless-sky`。以合并提交或可追溯的集成基线锁定通用版本。ES 发现的跨游戏问题先在 `agentic` 用通用样本修复，再合入 ES；语法、译名和包装问题直接在 `endless-sky` 验证。

## 从现有代码拆分

| 职责 | 应归属 | 当前切口 |
| --- | --- | --- |
| 项目、来源/译文登记、术语库、官方批处理、官方模型/MCP、归档与审批原语 | 官方 Remis | 通过原有 Agent API 与服务调用，保持现有客户端契约。 |
| 外部 Agent 跑批、源快照、任务分批、claim 与租约、重试、提交回执、通用暂停与应用计划、权限和审计 | `agentic` | `translation_run_repository.py`、`translation_run_batches.py`、`translation_run_service.py`、路由及 schema。Provider-free 是执行模式之一；官方调用路径可以并存。 |
| 新游戏的发现、条目身份与解析数据、候选约束、写回交接 | 官方 `GameAdapter` 加 `agentic` 扩展 | 从 [GameAdapter 契约](../scripts/core/game_adapters/contracts.py) 和 [注册入口](../scripts/core/game_adapters/registry.py) 延伸。当前属于显式注册；仓库外插件装载仍待设计。 |
| 增量候选选择、语义组、项目术语与证据、应用方式 | 通用接口由 `agentic` 持有，策略由各游戏提供 | 目前 ES 的 `TranslationRunService` 直接导入 ES 上下文、术语和写回实现，并按 `game_id` 或 `in_place_es` 分流。这些决策移到适配注册的策略入口，运行服务继续负责快照、审批、提交与回执。 |
| 原生 ES lexer、结构键、节点/短语池、保留转义/变量/引号、按词义匹配、审校单元和上下文证据 | `endless-sky` | `endless_sky_*` 的解析、发现、规则、审校和证据模块。基础术语查询服务留在通用层，ES 多义词政策和专名数据由 ES 管理。 |
| ES Git 对齐、语义增量和原地写回、旧 TM 只读迁移、显示名、稳定版快照封包 | `endless-sky` | ES 路由、项目服务、显示名和发布模块。可复用的原子落盘、撤销和回执语义由通用层提供。 |

CoT、XCL 的解析与准备器也属于各自适配层。把分支发布所需的适配代码、配置、样例与测试放在清晰的模块和入口下。优先沿用既有 `GameAdapter`，只为复用所需的运行策略添加窄接口。支持能力从运行时注册与预检返回，接入文档列出对应的自动化和游戏内验证。

新游戏接入最小闭环应包含可公开的小型 fixture、固定且稳定的条目 key、解析和候选验证、一次无模型运行、审批及写回、读回与重试去重。只有当格式需要时再新增语义分组、自定义术语证据和打包步骤。通用用例应能在只有官方游戏或示例 adapter 的环境运行。

## Endless Sky 发行与复刻

当前本机流程见 [ES 操作手册](endless-sky-agent-runbook.md)。面向新用户的发行入口应随各版本提供：

1. 锁定 Remis Fork 提交、支持的 Endless Sky tag/SHA 和版本化术语导出。术语包保留实体类型、选择器、多义消歧、原样保留和历史别名，并附格式版本、来源、SHA-256 和可发布性说明。
2. 在干净的本地 AppData 创建 ES 项目，按 [项目上下文](endless-sky-project-context.md) 导入并绑定术语及语料。运行时解析导入后的 ID；本机项目 UUID、术语库 ID、绝对路径和旧 TM 只服务本机或历史迁移。
3. 绑定已支持的原文和译文基线，验证预检和覆盖报告。按 Git 提交做一次结构对齐，冻结本次增量，调用通用 Agent 运行接口，再按 [ES 审校 API](endless-sky-external-review.md) 验证并批准应用。
4. 以锁定 game SHA 和 Remis 快照导出，校验写回、术语命中、原生语法、显示名和发布文件。从公共克隆按此流程通过后，才将该版本标为可复刻。

分支之间分别设置 `REMIS_APP_DATA_DIR` 和回环端口。进行验证时使用隔离数据；正式术语导出只取发布需要的内容和可公开来源。

## 当前证据

2026-12-11 查询远端引用，Fork 和官方的 `main` 同为 `5d7dd646`；Fork 尚无 `agentic` 和 `endless-sky` 远端分支。本地通用开发仓库的 `agentic@44aac709` 已提交 `/api/agent/translation-runs` 与 13 个路径上的实现和测试，祖先 `9a5db50c` 有较早的自主翻译入口。该仓库的 `main` 工作树仍有通用增补与 CoT/XCL 混合改动。ES 已在 `1432de58` 和 `7e15caa7` 接入接口并加上专用增量。

通用工作树与 ES 的 `translation_run_service.py` 对照有 111 行增加、21 行删除，差异集中于运行入口、证据和应用选择。ES 目前已有运行及发布能力；新克隆、术语包导入、无需旧 TM 的增量翻译和真实导出应作为独立验收。后续工作见 [TODO](TODO.md)。
