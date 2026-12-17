# Coding Harness V2 验收记录

- 日期：2026-12-17
- 范围：Coding Harness V2（状态机、压缩、错误恢复、工具重试、任务持久化、审批恢复、并发/取消、执行追踪）
- 设计：`docs/decisions/0011-coding-harness-v2.md`
- 测试：`backend/tests/test_harness_v2.py`（新增 14 个用例）；全量 `backend/tests` 回归

## 验证命令

```powershell
.\.venv\Scripts\python.exe -m pytest backend/tests -o addopts="" -q
cd frontend
npm run build
```

结果：**112 passed, 1 skipped**（跳过项为默认需要真实 Provider 的 Harness 集成测试）；前端 TypeScript 检查与 Vite 构建通过。

## 需求 → 用例对照

| 需求 | 覆盖内容 | 测试 |
|---|---|---|
| 状态机合法转换 | Session/Turn/Tool Call/Approval 合法转换通过；同状态、终态回退、跳过初始状态等非法转换抛出 `InvalidTransition` | `test_lifecycle_transition_validation` |
| 上下文压缩与关键信息保留 | 大工具输出转为结构化摘要，保留 `file_path`/`version`/`exit_code`/`error`；旧历史压缩为摘要笔记且最近历史保留；工具调用与结果配对；`to_state`/`from_state` 往返一致；小输出不重写 | `test_context_compaction_preserves_key_information_and_pairing` |
| 运行时主动压缩事件 | 超过阈值自动压缩，发出 `context_compacted`，下一次模型请求收到摘要化工具输出且总字符不超限 | `test_runtime_emits_context_compacted_event` |
| 错误分类 | Provider、配置、上下文、权限、工具、模型输出、中断、取消、超时与瞬时错误映射 | `test_error_classification` |
| 模型瞬时重试与追踪 | 首次 500 后成功：Turn 成功；`model_retry` 事件、失败/成功两次模型调用记录、耗时、usage、错误分类、Turn 转换序列、`/trace` 返回正确 | `test_provider_retry_success_trace_and_events` |
| 模型错误不盲目重试 | 配置错误只调用一次；已输出部分文本后的瞬时错误不重试且保留已输出文本 | `test_provider_config_error_not_retried_and_partial_output_not_retried` |
| 工具重试与幂等性 | 幂等工具失败两次后第 3 次成功，产生两次 `tool_retry` 与 `retry_wait` 转换；非幂等工具不重试；`spawn_failed` 对非幂等工具安全重试 | `test_tool_retry_idempotent_non_idempotent_and_spawn_failed` |
| 工具重复调用保护 | 模型两轮复用同一 `tool_call_id`：工具只执行一次，台账只有一条记录，后续工具消息复用已有结果且保持两次调用/结果的配对 | `test_duplicate_tool_call_id_is_not_re_executed` |
| 并发工具调用 | 两个工具必须互相等待才开始（确实并发），事件完整，回填结果顺序与调用顺序一致 | `test_concurrent_tool_calls_overlap_and_preserve_result_order` |
| Turn 取消传播 | 取消信号发出后两个阻塞中的工具任务都被取消，产生两条 `canceled` 工具错误，台账均为 `canceled`，不发起下一次模型请求 | `test_turn_cancel_propagates_to_concurrent_tools` |
| 重启：pending 审批过期与重新询问 | 进程重启后旧 pending 审批变为 `expired`；恢复 Turn 重新请求审批；允许后 bash 真正执行并生成文件；追踪包含旧过期/新允许转换与 `approval_id` | `test_restart_expires_pending_approval_and_requests_fresh_one` |
| 重启：审批决策复用 | 已持久化的 `allowed` 直接复用且工具执行一次、不新弹审批；`denied` 直接复用、工具未执行、模型收到 `permission_denied` | `test_restart_reuses_persisted_allow_and_deny_decisions` |
| 重启：在途工具不确定结果 | 崩溃时为 `running` 的 bash 启动后转为 `uncertain`，不重放（标记文件不存在）；模型收到 `tool_outcome_uncertain`；追踪与 `tool_error` 记录转换 | `test_restart_marks_inflight_tool_uncertain_without_replaying` |
| 重启：已成功工具结果复用 | 崩溃前已 `succeeded` 的工具调用不重复执行（标记文件不存在），将持久化结果回填给模型；仅保留一次执行转换 | `test_restart_reuses_succeeded_tool_result_without_re_executing` |

## 回归与兼容性

- 既有 V1 Harness / API / 审批测试继续通过：`test_harness_runtime.py`、`test_harness_sessions.py`、`test_sessions.py`、`test_approvals.py`。
- 瞬时可重试错误现在默认重试一次，`test_harness_runtime.py` 中对应的 Provider 错误脚本已按 V2 行为更新为两次脚本并关闭退避等待。
- Schema 测试从固定版本 10 更新为 `Database.SCHEMA_VERSION`（当前 11），并断言 `state_transitions` / `turn_checkpoints` / `turn_tool_calls` / `turn_model_calls` 存在。
- 默认 `claude_cli`（Claude Agent SDK）与 `cli` 回退路径未改动；启动恢复对非 `coding_harness` Turn 仍按原逻辑标为 `interrupted`（`test_startup_reconciliation`）。
- 前端：`ToolCallCard` 增加 `pending` / `awaiting_approval` / `retry_wait` / `uncertain` 状态标签与错误样式；`TurnActivity` 处理 `tool_retry`；`npm run build` 通过。

## 测试方式说明

- 重启/审批恢复用例通过 `create_app(settings)` + `TestClient` 真实创建两个同数据目录的应用生命周期：先写入活动 `coding_harness` Turn、检查点、工具调用台账与审批种子，关闭后重新创建应用触发启动校正与续跑；Provider 使用确定性的 HTTP 脚本替身，不访问外网。
- Windows 下 bash 工具通过 PowerShell 执行标记文件命令，POSIX 使用 shell 重定向；测试不依赖真实模型或 API Key。
