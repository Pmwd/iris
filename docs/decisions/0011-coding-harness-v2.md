# ADR 0011：Coding Harness V2 — 状态机、持久化恢复与执行追踪

- 状态：已采用（2026-12-17）
- 关联：`docs/decisions/0007-agent-sdk-approvals.md`、`docs/acceptance/coding-harness-v2.md`、`README.md` 的 Coding Harness 章节
- 范围：自研 `coding_harness` 执行后端；不改变默认 Claude CLI/SDK 模式与旧 `cli` 回退

## 背景（第一阶段现状梳理）

V2 之前，Iris 已有两套执行路径和一套共享基础设施：

- **Session / Turn**：`SessionManager.send_message` 校验权限并创建 Turn，启动对应 runner 线程；同 Session 一个活动 Turn、同工作区一个活动 Coding Turn 由数据库部分唯一索引兜底。`TurnEventEmitter` 把事件写入 `turn_events` 并通过 SSE 推送；`raw_log_path` 保存每 Turn 完整 JSONL。成功 Turn 由 `finish_turn` 持久化结果并写入助手结果消息。
- **Approval**：`ApprovalManager` 先匹配会话级规则，否则写入 `turn_approvals` 的 pending 记录、发出 `approval.requested` 并等待 HTTP 决策；`decide_approval` 以 `status='pending'` 条件更新，重启时 `expire_pending` 把 pending 审批标为 expired。
- **Coding Harness V1**：Provider 通过统一的 `ModelProvider.stream()` 输出文本/工具调用；`AgentRuntime` 串行执行「模型请求 → 工具调用 → 工具结果回填 → 下一轮」；`TurnContext` 只做字符预算内的紧急裁剪；四个内置工具（`read` / `write` / `edit` / `bash`）带 JSON Schema 与版本校验；`PermissionPolicy` 提供 allow/ask/deny，`ask` 接入现有审批卡片；`CodingHarnessRunner` 在独立线程中运行 asyncio。

V1 的可靠性缺口集中在六个方面：

1. 没有显式的生命周期校验与状态转换审计；异常或并发路径可能写出不一致的状态。
2. 进程重启只能把活动 Turn 统一标为 `interrupted`，长时间任务无法从中间状态继续。
3. 工具调用与审批没有独立台账，无法回答「这个工具调用是否已经执行」「这个审批对应哪次调用」。
4. 模型请求与工具调用没有统一的错误分类、重试或退避；非幂等操作存在重复执行风险。
5. 工具调用串行执行，Turn 取消/超时无法传播到并发工具任务。
6. 上下文只有超限后的紧急裁剪，缺少保留关键证据的主动压缩；执行追踪只能靠原始 JSONL。

## 决策（第二阶段架构设计）

### 1. 模块划分

| 模块 | 职责 |
|---|---|
| `backend/app/lifecycle.py` | Session / Turn / Tool Call / Approval 的状态枚举、合法转换表、`validate_transition` 与 `InvalidTransition`、工具调用实体 id 规则 |
| `backend/app/harness/errors.py` | 统一错误分类（canceled / timeout / transient / config / context_limit / permission / tool / model_output / interrupted / internal）与 Provider 瞬时错误判断 |
| `backend/app/harness/retry.py` | 指数退避计算与可被 `AbortSignal` 打断的等待 |
| `backend/app/repository_harness.py` | 状态转换审计、检查点、工具调用台账、模型调用追踪的 SQLite 访问层 |
| `backend/app/harness/persistence.py` | `NullHarnessStore`（无持久化/单测）与 `SqliteHarnessStore` 适配层 |
| `backend/app/harness/context.py` | 分层上下文压缩、消息序列化/反序列化、关键信息保留与事件回调 |
| `backend/app/harness/runtime.py` | 重试、并发工具批次、取消传播、检查点、审批恢复、工具台账与模型追踪 |
| `backend/app/harness/runner.py` | 从检查点恢复、错误分类映射、原始日志与事件收尾、清理检查点 |
| `backend/app/services/sessions.py` | 启动恢复：可恢复的 Harness Turn 续跑，其余 Turn 安全中断 |
| `backend/app/api_sessions.py` | `GET /api/turns/{turn_id}/trace` 执行追踪组合视图 |

### 2. 生命周期状态机

所有实体更新与状态转换记录在同一事务内完成；初始转换允许 `from_state=None`，其余转换必须命中下表。

**Session**：`active → ended / archived`；`ended → active / archived`；`archived → active`。

**Turn**：

- `starting → running / canceling / failed / canceled / interrupted`
- `running → canceling / succeeded / failed / canceled / interrupted`
- `canceling → succeeded / failed / canceled / interrupted`
- 终态（`succeeded / failed / canceled / interrupted`）不可再转换。

**Tool Call**：

- `pending → awaiting_approval / running / denied / failed / canceled`
- `awaiting_approval → running / denied / canceled / failed`
- `running → succeeded / failed / retry_wait / canceled / uncertain`
- `retry_wait → running / failed / canceled / uncertain`
- 终态：`succeeded / failed / denied / canceled / uncertain`。

**Approval**：`pending → allowed / denied / expired`；终态不可回退。

**实现约束**：

- `validate_transition` 拒绝同状态转换与未知实体；Repository 的终态重复写入保持幂等（返回已有记录），避免重试或恢复流程造成状态倒退。
- `canceling` 不会被改回 `running`；取消期间即使模型刚好返回结果，也按终态收口。
- 每次合法转换写入 `state_transitions(entity_type, entity_id, from_state, to_state, reason, created_at)`。Turn 使用 turn id，工具调用使用 `{turn_id}:{tool_call_id}`；审批使用审批 id。Turn 级追踪同时查询该 Turn 的工具调用转换（前缀匹配）与审批转换。

### 3. Schema v11 数据模型

- `turns.execution_backend`：记录 Turn 实际使用的后端（默认 `claude_cli`），让启动恢复只处理 `coding_harness` Turn。
- `turn_approvals.tool_call_id`：审批与具体工具调用关联，支持重启后按调用复用决策；新增索引。
- `state_transitions`：实体状态转换审计表。
- `turn_checkpoints(turn_id PK, iteration, state_json, usage_json, updated_at)`：持久化可恢复上下文；`state_json` 过大或损坏时读取返回空状态，恢复失败则安全中断。
- `turn_tool_calls(turn_id, tool_call_id)` 复合主键：工具调用台账，记录名称、参数、`idempotency_key`、状态、尝试次数、`approval_id`、结果/错误、元数据、起止时间。
- `turn_model_calls`：每次模型请求的尝试记录，包含请求消息/工具序列化、响应文本、工具调用、usage、状态、错误分类、耗时（响应/请求有总字符上限，超限截断）。

### 4. 任务持久化、重启与审批恢复

- 检查点在模型返回后、工具批次执行前保存（包含上下文状态、迭代次数、usage、待执行的 assistant 消息与工具调用、文件版本），工具批次完成后更新为无 pending 状态。所有保存/读取失败会记录日志，不直接杀死 Turn。
- 启动顺序：先 `ApprovalManager.reconcile()` 把上次遗留的 pending 审批标为 `expired`，再执行 `SessionManager.reconcile_interrupted_turns()`，最后校正记忆任务。
- 只有以下条件同时满足才恢复 `coding_harness` 的 `starting/running` Turn：存在有效检查点且上下文可反序列化、Session 仍为 active、角色/权限档位合法、工作区可解析。恢复时先校正工具调用台账，再用 `resume_state` 启动 runner；`turn_events` 序号从数据库最大 seq 续写。
- 不满足恢复条件的活动 Turn 标为 `interrupted`（`error_type=service_restart`），并清理检查点。
- 工具调用恢复规则：
  - 崩溃时处于 `running` 或 `retry_wait` 的调用无法确定是否已经产生副作用 → 转为 `uncertain`，**永不自动重放**；模型收到 `tool_outcome_uncertain` 工具错误后决定下一步。
  - `pending` / `awaiting_approval` 在恢复模式保留，在非恢复中断时转为 `canceled`。
  - 终态记录（`succeeded` / `failed` / `denied` / `canceled` / `uncertain`）直接合成工具结果，不重新执行工具。
  - 审批按 `tool_call_id` 查询最新记录：已持久化的 `allowed` 直接复用（来源 `approval_recovery`，不重复弹卡）；`denied` 直接回传拒绝；`pending` 已被启动校正为 `expired`，运行时创建新的审批请求。

### 5. 错误分类与重试

- Provider 瞬时错误包括 HTTP 408/409/425/429/5xx 与网络类错误码；配置错误、非瞬时错误、取消/超时不算瞬时。
- 模型请求仅在「本次尝试尚未向外部输出文本或工具调用」时重试瞬时错误；存在部分输出时不重试，避免重复内容。每次失败/成功尝试都写入 `turn_model_calls`，重试发出 `model_retry` 事件，退避通过 `wait_with_abort` 可被取消打断。
- 工具重试仅针对 `failed` 结果且次数未超上限、Turn 未取消：`spawn_failed` 对任何工具都视为安全重试（进程未启动）；其他错误仅当工具声明 `idempotent=True` 且错误码在 `retryable_error_codes` 中。`read`（`read_failed`）与 `write`（`write_failed`）显式幂等可重试；`bash` 非幂等，只允许 `spawn_failed`。
- 重试前把台账状态转为 `retry_wait` 并持久化退避信息，发出 `tool_retry`；退避采用 `min(max_backoff, base * 2^(attempt-1))`，取消会中止等待并把工具标为 `canceled`。
- `idempotency_key` 由 Turn、工具调用 id、名称与规范化参数做 SHA-256 生成，台账主键防止同一 `tool_call_id` 重复注册；模型在后续迭代复用相同调用 id 时直接复用既有记录与结果，不重复执行。

### 6. 并发工具调用与取消传播

- 同一批模型返回的多个工具调用在 `harness_concurrent_tools=true` 时以 asyncio 任务并发执行，结果始终按调用顺序回填上下文，保持工具调用/结果消息配对。
- 所有工具共享同一个 `AbortSignal`；abort 回调会取消活动工具任务，外部 `CancelledError` 会取消并等待所有子任务收尾。工具自身抛出的 `CancelledError` 被转换为 `canceled` 结果与 `tool_error` 事件；`bash` 仍通过进程树终止逻辑清理子进程。
- 同批重复的工具调用 id 会被归一化为唯一 id（追加 `_2`、`_3`），避免台账主键冲突。

### 7. 上下文压缩（Context Compaction）

分层策略：

1. **主动压缩（达到阈值）**：默认在上下文超过 `max_chars * compact_threshold_ratio` 时触发。先把当前 Turn 中较大的工具输出替换为有界结构化摘要（保留 `file_path`、`version`、`exit_code`、`error`、`ok`、`offset` 等关键字段及首尾预览）；仍超目标时把最旧的历史单元压缩为摘要笔记（`[Compacted earlier conversation]`），笔记有总数上限；最后把剩余旧工具输出折叠为占位；不会拆散工具调用与结果消息。
2. **紧急裁剪**：追加消息导致超过硬上限时，沿用 V1 的最旧历史丢弃与工具结果占位逻辑；只有系统提示与当前提示本身都放不下时抛出 `ContextLimitError`。
3. 压缩报告通过 `context_compacted` 事件记录（原因、前后字符数、摘要数量），检查点保存压缩后的上下文、历史单元与摘要笔记，可完整往返恢复。

### 8. 执行追踪

- `GET /api/turns/{turn_id}/trace` 返回 `turn`、`tool_calls`、`model_calls`、`approvals`、`transitions` 的组合视图；不存在返回 404。
- 原有 `turn_events`、SSE 事件流、`turn_end` 与原始 JSONL 保持不变；新增事件类型：`tool_retry`、`model_retry`、`context_compacted`。`turn_end` payload 增加 `error_class`。
- 追踪表只在本机 SQLite 保存，响应/请求 JSON 有字符上限；API Key 仍只来自进程环境变量，不写入日志、事件、追踪或健康响应。

### 9. 关键技术取舍与明确不做

- **复用优先**：继续使用 SQLite WAL、SessionManager、ApprovalManager、TurnEventEmitter 和原始 JSONL，不引入消息队列、Redis、独立工作进程或状态机框架。
- **单进程模型**：Turn 仍在独立线程中 `asyncio.run`；检查点恢复以进程重启为边界，不承诺多 worker 抢占同一 Turn。
- **保守恢复**：无法确定副作用的 `running/retry_wait` 工具调用一律 `uncertain`，宁可由模型/用户重新决策，也不自动重放。
- **重试边界窄**：只重试明确的瞬时模型错误与声明幂等的工具错误；默认不重放 `bash`，不做任意工具盲重试。
- **不做**：OS 沙箱、跨进程任务编排、分布式锁、通用工作流引擎、向量检索/语义检查点、自动补偿外部副作用。

## 后果

- 长任务在进程重启后可从未完成的工具批次或模型循环继续；已产生的工具结果与审批决策不会重复执行或重复询问。
- 状态转换可审计、非法转换被拒绝，Turn 取消能传播到并发工具；模型/工具瞬时错误具备可配置退避与重试上限。
- 上下文超限前主动压缩并保留路径、版本、退出码、错误等关键信息；执行追踪 API 可直接排障。
- Schema 升级到 v11 为非破坏性迁移，旧 Claude CLI Turn 默认 `execution_backend=claude_cli`，V1 行为与原有测试路径保持兼容。
- 已知边界不变：审批与破坏性命令守卫不是 OS 沙箱；`bash` 仍以当前用户执行；追踪与原始日志在本机保存，需要自行管理数据目录与保留策略。
