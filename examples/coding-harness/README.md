# Coding Harness 配置示例

1. 复制配置并填入你的 OpenAI 兼容 API Key：

   ```powershell
   Copy-Item examples\coding-harness\.env.example examples\coding-harness\.env
   notepad examples\coding-harness\.env
   ```

2. 启动（从仓库根目录执行；会读取同目录 `.env` 并启动后端）：

   ```powershell
   powershell -ExecutionPolicy Bypass -File examples\coding-harness\start-harness.ps1
   ```

3. 打开 <http://127.0.0.1:8000>，在工作区创建 Coding Session，选择「编辑」或「执行/测试」档位即可。
   运行面板和聊天事件与 Claude CLI 模式共用同一套 UI、SSE 和审批卡片。

验证后端是否生效：

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health | ConvertTo-Json -Depth 5
```

返回中应包含 `"execution_backend": "coding_harness"` 和 `harness` 配置（不包含 API Key）。

V2 可靠性配置（上下文压缩阈值、Provider/工具重试次数与退避、并发工具开关）已写在 `.env.example` 中，可按需调整；
完整说明见根目录 `README.md` 的「Coding Harness（自研执行后端）」与「V2 可靠性、压缩与追踪」章节。

排查一次 Turn 的工具调用、模型请求、审批复用与状态转换：

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/turns/<turn_id>/trace | ConvertTo-Json -Depth 10
```

后端重启后会先校正审批并恢复满足条件的 `coding_harness` Turn；崩溃时在途工具会标为 `uncertain` 而不自动重放。
设计与验收记录见 `docs/decisions/0011-coding-harness-v2.md`、`docs/acceptance/coding-harness-v2.md`。

要切回 Claude CLI，将 `.env` 中的 `IRIS_EXECUTION_BACKEND` 改为 `claude_cli` 并重启后端即可。
完整配置项与行为说明见仓库根目录 `README.md` 的「Coding Harness（自研执行后端）」一节。
