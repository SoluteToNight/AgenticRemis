# 外部 Agent 自主翻译

Remis 可以托管原文任务、验收外部 Agent 自己生成的译文，并将译文登记到原项目。整个流程无需在 Remis 里配置模型提供方或 API 密钥。任务以 Remis 已支持并成功索引的源文件为单位，可从只有原文的新项目开始。

工作前调用 `remis_preflight`，再通过 `remis_capabilities` 确认 `autonomous_translation.supported`。以下 HTTP 路径相对于 `/api/agent/autonomous-translation`。

| 阶段 | MCP 工具 | HTTP |
| --- | --- | --- |
| 选文件 | `remis_translation_files` | `GET /projects/{project_id}/files` |
| 建批 | `remis_translation_batch` | `POST /batches` |
| 领任务 | `remis_translation_claim` | `POST /batches/{batch_id}/claim` |
| 读上下文 | `remis_translation_context` | `GET /batches/{batch_id}/files/{file_id}/context` |
| 提交 | `remis_translation_submit` | `POST /batches/{batch_id}/files/{file_id}/submit` |
| 查进度 | `remis_translation_status` | `GET /batches/{batch_id}` |
| 查候选译文 | `remis_translation_result` | `GET /batches/{batch_id}/files/{file_id}/result` |
| 验收 | `remis_translation_accept` | `POST /batches/{batch_id}/accept` |
| 预览写回 | `remis_translation_apply_plan` | `POST /batches/{batch_id}/apply-plan` |
| 写回 | `remis_translation_apply` | `POST /batches/{batch_id}/apply` |

1. 建批时选择项目、目标语言和源文件 ID，提供新批次的 `idempotency_key`。请求可携带 `instructions` 冻结术语约定或文风要求；同键同请求重试会返回原批次。
2. 以稳定的 `worker_id` 领文件。用 `view=entries` 分页读原文、键、行号、可用的格式上下文和当前归档译文。用 `view=source` 查看该文件的相邻原始行、注释和结构，也可用同批次快照中其他已索引的文件 ID 阅读关联原文。对话中的 Agent 处理翻译判断。长任务用同一 `worker_id` 重新调用 claim 续租，过期任务可被其他 worker 领走。
3. 用 `lease_id` 和 `translations` 提交整份文件的 `entry_id → 译文` 映射。若已有冻结的归档译文，可用 `member_patch` 只提交变动条目，其他条目沿用冻结译文。证据不足时可用 `defer_reason` 延后。相同提交可安全重试。源版本已变的候选译文保留为 `conflict`，供后续复核。
4. 等任务均有结果后，检查候选译文，取得对具体结果的批准，再验收选中的提交结果 ID。预览写回路径和范围，取得批准后发送具体 `apply_plan_id`。以批次的 `apply_status=applied`、`output_paths` 和已归档条目数确认完成。若要求恢复，用同一计划重试，先处理 API 返回的冲突。
5. 写回创建新的托管译文目录，验证格式、变量和文件哈希，登记到当前项目并同步归档。随后可在原项目查看译文。部署和覆盖现有译文使用各自的工作流。

任务以源文件为单位，每批最多 100 份。通用流程使用现有 Remis 游戏适配器，兼容范围以实时 capabilities 和文件索引为准。旧 TM 数据库的迁移和 Endless Sky 数据格式适配独立于此流程。
