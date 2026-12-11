# Endless Sky × Remis 主代理操作手册（Admin / Orchestrator Runbook）

本手册面向负责 **上游对齐、增量翻译编排、子代理派发、冻结审校管理、外部修改验收、M1 可恢复落盘与 Release Tag 打包** 的主代理（Admin / Main Agent）。它取代旧 TM v14 的 `admin-agent-runbook.md`，将全部工作流统一到 Remis 本地 HTTP API。

> **配套子代理规范**：凡涉及具体译文生成、润色或语言质量裁决，主代理**严禁越界代译**，必须按 [`docs/endless-sky-subagent-prompt.md`](endless-sky-subagent-prompt.md) 派发给翻译/审校子代理执行。

---

## 0. 核心不变量与安全红线

1. **权威边界**：`data/` 是英文源数据权威，`zh_cn/` 是当前中文译文权威；Remis 数据库（`remis.sqlite`、`mods_cache.sqlite`、`runs.sqlite`、`batch.sqlite`）只作为状态、归档与凭证账本。
2. **角色绝对隔离**：主代理只管编排、校验与落盘，不做语言翻译/润色；子代理只做语言判断并直接向 Remis 提交结果，严禁触碰磁盘文件或 SQLite。
3. **零外部商业 API 依赖**：主代理与子代理均在本地通过 Remis HTTP API 协同，不调用 Remis 内置收费模型，也不读取或打印任何 API Key。
4. **显式授权门禁**：所有写入磁盘、归档覆盖、外部产出验收、旧库迁移导入、Release 打包操作都必须显式传 `approved: true`，且先预览（`plan` / `observe` / `inspect`）再执行。
5. **增量紧跟最新 Commit，发布按 Tag 秒级打包**：日常增量翻译与审校始终对齐上游 `endless-sky-CN` 最新 `HEAD`；需要发布特定稳定版（如 `v0.11.4`）时，用 `/api/agent/endless-sky/package-release` 只读提取该 tag 结构并装配对应译文，绝不回退主线工作区。

---

## 1. 本地服务启动与预检

- **工作区 Python 解释器**：从 Remis 根目录使用 `.\.venv\Scripts\python.exe`。新环境按 [开发环境指南](zh/developer/development-setup.md) 安装依赖。
- **默认本地地址**：`http://127.0.0.1:1453`（可通过 `REMIS_BACKEND_PORT` 覆盖，必须绑定 `127.0.0.1`）。
- **已知本机已导入 ES 项目（AppData `RemisModFactoryDev/remis.sqlite`）**：
  - `project_id`: `e7251e11-329f-4c64-9708-2f7b0fb3a0a3`（名称 `endless-sky-zh`，已注册 193 个源文件 + 193 个中文译文文件，已绑定 ES 术语库 ID `290` 共 2,398 条，并包含 `.remis_terminology_import_report.json`）。

启动后端服务（若 `http://127.0.0.1:1453/api/agent/preflight` 未响应）：

```powershell
# 在 Remis 仓库根目录执行
& ".\.venv\Scripts\python.exe" -m uvicorn scripts.web_server:app --host 127.0.0.1 --port 1453
```

每次开始工作流前，主代理**必须**先执行预检与能力探测：

```http
GET http://127.0.0.1:1453/api/agent/preflight
GET http://127.0.0.1:1453/api/agent/capabilities
```

确认返回中包含：
- `translation_runs.supported == true`（主代理拉子代理批次翻译，入口 `/api/agent/translation-runs`）
- `endless_sky_review.supported == true`（ES 冻结单元审校与维护，入口 `/api/agent/endless-sky/reviews`）

### 新实例复刻

1. 启动单独的 `REMIS_APP_DATA_DIR`。已有 Remis 实例通过 `GET /api/agent/glossaries/{glossary_id}/terminology?locale=zh-CN` 获取词表指纹，再请求该路径下的 `/distribution` 并传入 `locale` 与 `expected_fingerprint`。
2. 在新实例将返回的 `import_payload` 提交至 `POST /api/agent/glossaries/terminology`，以 `approved: true` 完成导入。通过 `POST /api/agent/projects/plan` 及 `POST /api/agent/projects` 登记 ES 项目；以 `PUT /api/neologisms/project-glossary/{project_id}` 绑定新实例生成的 `glossary_id`。
3. 使用 `POST /api/project/{project_id}/config` 设置译文目录，调用 `POST /api/project/{project_id}/upload-translations` 登记并校验既有译文。如果目录有原文记录和过往发布快照，按下面的对齐与写回流程继续。
4. 在 `POST /api/agent/translation-runs` 使用 `mode: "incremental"` 与 `apply_mode: "in_place_es"`。核对冻结的待译数与术语，再领取、提交、预览和批准写回。用 `/reviews` 复核，发布时锁定 Git ref 与 SHA。最后向空目录重放同一发布快照并逐个比对原文、译文 ZIP。

---

## 2. 工作流 A：上游新 Commit 对齐 + 增量翻译（主代理拉子代理）

当上游 `endless-sky-CN/data/` 拉取了最新 commit 后，按以下闭环执行增量更新：

### 2.1 上游结构对齐（`align`）
将现有项目的 `zh_cn/` 树结构对齐到上游 `endless-sky-CN/data/` 最新英文源树（保留未变译文，更新 `.remis_es_source_state.json` 并生成对齐报告）：

```http
POST /api/agent/endless-sky/align
Content-Type: application/json

{
  "project_id": "e7251e11-329f-4c64-9708-2f7b0fb3a0a3",
  "source_root": "E:/CODE/endless-sky-CN/endless-sky-CN/data"
}
```

### 2.2 创建 ES 增量翻译批次（`translation-runs`）
使用 `mode: "incremental"` + `apply_mode: "in_place_es"`：
- 自动跳过已翻译且英文未变的条目；
- **自动保留未翻译条目 + 英文已变更条目（`source_changed: true`，即使已有旧中文译文也不遗漏，并附带 `current_translation`）**；
- 自动按 ES 语义单元（完整多段 `description` / `spaceport` / `conversation` / `phrase` / `news` / `substitutions`）打包不拆散；
- 自动加载项目已审 ES 术语库（含防混淆消歧标记 `ambiguous` / `conflicting_renderings` / `tags` / `sense`）、`翻译依据/*.md` 摘录、只读历史范例与跨文件 `phrase` 运行时定义。

```http
POST /api/agent/translation-runs
Content-Type: application/json

{
  "project_id": "<project_id>",
  "source_version": "<git-short-sha-or-date>",
  "target_locale": "zh-CN",
  "mode": "incremental",
  "apply_mode": "in_place_es",
  "group_size": 30,
  "max_group_chars": 12000,
  "style_guide": "遵循 Endless Sky 简体中文本地化规范：信达雅一致、人名不译、最小必要改动。"
}
```

> 若仅针对部分文件，可传 `"file_ids": ["..."]`；省略则覆盖全部已注册源文件。

### 2.3 领取租约并派发子代理
主代理轮询状态并领取批次租约，**只把 `run_id`、`batch_id`、`lease_token` 与 `BASE_URL` 交给子代理**（不要把大段正文塞进主代理上下文）：

```http
GET  /api/agent/translation-runs/{run_id}
POST /api/agent/translation-runs/{run_id}/claim
Content-Type: application/json

{"lease_seconds": 900}
```

- 子代理直接调用 `POST /{run_id}/batches/{batch_id}/read` 与 `submit`（以及按需调用 `GET /{run_id}/terminology?query=...`），完成后仅向主代理汇报 `batch_id` 与回执计数（`accepted` / `retry` / `needs_review`）。
- 若子代理确认异常退出，主代理可调用 `POST /{run_id}/batches/{batch_id}/release` 立即释放租约。

### 2.4 处理重试与人工审阅例外
```http
GET  /api/agent/translation-runs/{run_id}/problems?limit=20&offset=0
GET  /api/agent/translation-runs/{run_id}/batches/{batch_id}/problems
POST /api/agent/translation-runs/{run_id}/batches/{batch_id}/resolve
Content-Type: application/json

{
  "approved": true,
  "entries": [{"entry_id": "<id>", "translation": "<人工裁决后的合格译文>"}]
}
```

### 2.5 预览并原地 M1 可恢复落盘
当 `GET /{run_id}` 显示 `apply_ready: true` 时：

```http
POST /api/agent/translation-runs/{run_id}/apply/plan
```

核对返回的 `target_paths`、`entry_count` 与 `config_revision`，获得明确授权后落盘：

```http
POST /api/agent/translation-runs/{run_id}/apply
Content-Type: application/json

{
  "apply_plan_id": "<apply_plan_id>",
  "approved": true
}
```

落盘通过 M1 `EndlessSkyDurableSave` 原地写回现有 `zh_cn/` 并更新规范英文源归档，返回每个文件的 `operation_ids`。若需校验或回滚任一文件：
- `GET  /api/agent/endless-sky/operations/{operation_id}?project_id=...`
- `GET  /api/agent/endless-sky/operations/{operation_id}/verify?project_id=...`
- `POST /api/agent/endless-sky/operations/recover`
- `POST /api/agent/endless-sky/operations/rollback`

---

## 3. 工作流 B：ES 冻结单元深度审校（`reviews`）

需要逐单元人工/子代理精校、清除英文变更人审需求（`required`）、或推进项目审校覆盖率时，使用 `/api/agent/endless-sky/reviews`（详见 [`docs/endless-sky-external-review.md`](endless-sky-external-review.md) 与 [`docs/endless-sky-review-maintenance.md`](endless-sky-review-maintenance.md)）：

| 阶段 | 路由 | 说明 |
|---|---|---|
| 查看覆盖率与队列 | `GET /coverage`、`GET /queue` | `reviewed` / `unreviewed` / `stale` / `required` 四态分离 |
| 冻结审校批次 | `POST /batches` | 自动按完整语义单元冻结成员与上下文证据 |
| 派发审校子代理 | `POST /claim`、`POST /heartbeat`、`POST /submit` | 支持大组 `reviewed_pages` 分页回执与 `accept_current` / `set_translation` / `defer` / `flag_conflict` |
| 管理员验收与落盘 | `POST /accept` → `POST /plans` → `POST /apply` | 验收与落盘分离；支持 `POST /rollback` 与 `POST /retract` |
| 检索已审范例 | `GET /examples?project_id=...&source=...` | 仅返回仍有效的已审 Remis 范例（`reference_only: true`） |

---

## 4. 工作流 C：外部人工修改验收与确定性审计

人工直接编辑了 `zh_cn/` 后，**禁止用普通扫描代替验收**，必须走不可变观察 → 显式验收闭环：

```http
POST /api/agent/endless-sky/reviews/outputs/observe
{"project_id": "<project_id>"}

POST /api/agent/endless-sky/reviews/outputs/accept
{
  "project_id": "<project_id>",
  "observation_id": "<obs_id>",
  "actor": "admin",
  "idempotency_key": "<unique-key>",
  "approved": true
}
```

- 若存在结构阻断错误（变量/转义/引号/换行）或磁盘内容在观察后又被修改，验收会被 409 拒绝。
- 外部产出验收只同步归档基线，**不会**伪造审校覆盖率（`review_coverage_granted: false`）。

查看全项目确定性健康度（将结构阻断、质量警告、审校队列与外部漂移清晰分离）：

```http
GET /api/agent/endless-sky/reviews/audit?project_id=<project_id>
```

---

## 5. 工作流 D：按 Git Release Tag 快速打包对齐译文

增量翻译始终跟着最新 `HEAD` 走；当需要为某个正式发布版（如 `v0.11.4`、`v0.11.3`）快速打包严格对齐的中文译文包时：

```http
POST /api/agent/endless-sky/package-release
Content-Type: application/json

{
  "project_id": "<project_id>",
  "git_repo_path": "E:/CODE/endless-sky-CN/endless-sky-CN",
  "release_tag": "v0.11.4",
  "expected_commit_sha": "406661ebc4920816d02ac66e7e89e18554cfe0c8",
  "output_dir": "E:/CODE/endless-sky-CN/releases/zh_cn_v0.11.4",
  "language": "zh-CN",
  "create_zip": true,
  "create_source_zip": true,
  "approved": true
}
```

- 内部通过只读 `git archive` 提取目标 `release_tag` 的完整 `data/` 结构，**绝不切换分支或污染 `endless-sky-CN` 工作区**。
- 按三层精确策略装配译文：`current_exact`（当前 `zh_cn/` 同键同源）→ `archive_exact`（历史归档同键同源）→ `unique_source`（搬迁条目无歧义同源）→ 未译条目安全回退该 tag 原文，并校验所有 ES 结构规则。
- 每次导出冻结目标 Git 提交中的原文 `.txt` 树和该次实际装配的译文树。当前项目和历史归档只在创建新快照时参与匹配。无法解析的原文文件原样保留在目标结构中。
- 清单包含 `source_snapshot_id`、`translation_snapshot_id` 和同时绑定两者的 `snapshot_id`。使用同一项目和语言，将 `snapshot_id` 随同最初的 ref 或完整提交 SHA 传入新请求，输出到空目录，即可重建。启用 `create_source_zip` 会同时输出包含 `data/` 的独立原文 ZIP。
- 发布清单应保留快照 ID，并和已验证的原文 ZIP、译文 ZIP 一起存档。译文修订创建新快照。滚动版传已经解析的完整 SHA，同样通过 `expected_commit_sha` 核验。

---

## 6. 工作流 E：旧 TM 数据库只读分类迁移

如需核对旧 TM，可用归档中 `es_translation/translation_memory.sqlite3` 的绝对路径导出分类账本。该数据库只读，用于历史迁移。

```http
POST /api/agent/endless-sky/reviews/legacy-migration/inspect
{"project_id": "<project_id>", "legacy_db_path": "<absolute_path_to_legacy_db>"}

POST /api/agent/endless-sky/reviews/legacy-migration/import
{
  "project_id": "<project_id>",
  "legacy_db_path": "<absolute_path_to_legacy_db>",
  "actor": "admin",
  "idempotency_key": "legacy-tm-import-v1",
  "approved": true
}
```
