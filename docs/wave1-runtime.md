# Wave 1 运行时接口与 Wave 2 接入约定

本页对应 1.0.0 的核心引擎。源码入口位于 [scripts](../skills/agy-codex/scripts/)。Wave 2 负责本地任务管理器、MCP、事件唤醒、Host Action 和侧栏。当前 CLI 没有 `wait` 命令。

## 创建和观察 Run

宿主先用 `workspace.resolve_workspace(cwd, worktree=...)` 定位现有目录。每个 Run Owner 在自己的进程中调用 `runtime.execute_run(ws, prompt, ...)`，返回 `(state, summary)`。写租约和 App Server 进程树的生命周期都由该调用管理。Windows 通过 Job Object 收回整个子树，POSIX 使用进程组。

| 参数 | 接入方式 |
| --- | --- |
| `run_id` | 可预先调用 `runtime.make_run_id()` 分配。不得复用已存在的 ID。 |
| `cancel` | 与所有者共享的 `threading.Event`。只在已授权终止本次工作时设置。 |
| `on_state_sync(state, event)` | 在 Run Owner 线程完成落盘后调用。跨线程传递前复制需要的字段，回调及时返回。 |
| `on_event(event)` | App Server 提交阶段的原生通知，兼容 exec 时为该后端的事件。切勿将完整内容直接推送给侧栏。 |
| `on_client(client)` | 线程绑定后收到当前连接，退出时收到 `None`。可在原连接调用 `sample_thread`。连接关闭由 Owner 负责。 |
| `dynamic_tools` | 新建线程时传给 `thread/start.dynamicTools` 的声明。恢复已有线程时不会重新注入。 |
| `on_request(event)` | 在独立线程处理反向 RPC。返回结果对象，由传输层使用原请求 ID 回复。返回 `None` 交由默认拒绝策略处理。 |

使用实时 RPC 接口应选择 App Server。连接的单一 reader 按请求 ID 分派响应。Owner 在 `call`、`wait`、`drain_notifications` 中按序消费通知。不要在回调内等待依赖该回调才能发生的事件。读写同一连接时，变更 Turn 的操作由 Owner 串行安排。通知监听器的临时替换仅用于独占的复审或压缩操作。

## 恢复和证据

- `run.json` 使用 `running / completed / failed / interrupted / unknown`。等待宿主时沿用 `running`，由 Wave 2 协调 `activity=waiting_host_action` 和 `pending_actions`。结束后为 `idle`。消息投递用 `inbox.publish(runtime.inbox_for(ws, state), action, text, images=...)`。应显式绑定 Run ID。
- `turn_pending` 表示提交结果仍待核实。调用 `runtime.reconcile_run(ws, run_id)` 只读查询相同的原生线程和 Turn。没有确定终态时保留现场。复原成功后读 `reconcile_history` 了解此前的超时或失败。
- `progress.json` 提供主线程、子代理、命令和预算视图。`checkpoint.json` 保存最后失败、未闭合命令、已验证检查、额度、上下文和最近确认的文件增量。若 `snapshot_status` 为 `partial` 或 `unavailable`，需补查磁盘。日志中缺少命令结束事件时不能据此判断执行失败。
- `summary.json` 保留三层文件账本。优先展示 `delivery_files`，用 `workspace_delta_files` 核对实际变化，用 `observed_files` 追踪操作范围。用量取自 `usage.observed_total`，覆盖范围为 `observed_threads`。
- 对已结束的 Run，在执行独立检查前后分别调用 `workspace.snapshot(ws)`。用 `evidence.record_check(check_id, result, before, after, extra_refs)` 绑定检查，随后用 `runtime.append_check(ws, run_id, check)` 登记。展示时用 `evidence.freshness(check, current, extra_refs)` 重新判定。缺少外部引用的当前值时返回 `unknown`。复审结论独立于工作进程的退出状态。

## Wave 2 的消费边界

1. `codex_submit / codex_inspect / codex_control / codex_respond / codex_consult` 走同一个管理器，MCP 会话、`aux_pane` 和观察进程的断开均不应取消 Run。
2. 反向 RPC 默认最多等待 30 秒。长操作先用原 RPC ID 返回带 `request_id` 的受理结果。完成后由 Owner 在空闲线程调用 `submit_tool_output` 开启新 Turn，或使用检查点续跑。`toolOutput` 无法闭合原反向请求。压缩期间需等对应的 `turn/completed`。
3. 五类 Host Action 限于依赖准备、UI 截图、验证、Git 操作和用户决策。由宿主核对授权与副作用，按请求 ID 去重，避免为工具开放任意 Shell。
4. `wait --after <rev>` 的持久游标、未决请求、条件等待和连接恢复由管理器统一实现。先查已有待办和终态，再等待增量。当前 `events.jsonl` 仅记录里程碑，时间戳不能充当可靠的修订号。
