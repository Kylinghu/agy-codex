# 等待、恢复与验收

在目标 Run 上读 revision，把以下命令作为后台任务。DIR 取 codex_submit 返回的 data_dir 或 codex_inspect 的 selected.data_dir，对应 MCP 实际展开的 `${PLUGIN_DATA}`。

```powershell
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" wait RUN_ID --after REV --data-dir DIR --json
```

`--data-dir DIR` 等效于 `AGY_CODEX_STATE_DIR`，同时确定管理器和非 Git 工作区状态根。所有子命令均支持该参数。未指定工作区时，`status --run RUN_ID` 按该目录的 run-index.json 跨工作区定位，未收录时查询当前工作区。Git 工作区记录仍在 Git 目录下。

- 默认无限等待事件。只有确需限制本次观察时才加 `--timeout SEC`。先做独立工作，收到通知后读 wait 返回的 run_id、run_status、revision 和 requests，再用 `codex_inspect` 核对当前状态。escalation 按[协作流程](collaboration.md)处理，done 检查实际终态，timeout（退出码 3）仅表示观察窗口结束。先读 event 再判断退出码，通道故障也可能返回 3 并带 error。
- 有待办先处理，仍在运行且需要继续观察时用最新已处理的 revision 再挂一次等待。断线后查原任务，禁止按时间戳猜游标或直接重提。
- 已停止运行但仍为 unknown 或 turn_pending 时，优先调用 `codex_control(run_id="RUN_ID", action="reconcile")`，只传这两个参数。MCP 不可用时在原工作区执行 `status --run RUN_ID --data-dir DIR --reconcile --json`。未确认前不重放。核对 checkpoint.json 的失败命令、未闭合命令、已产生的副作用和检查有效性。
- 同线程用 resume 只传增量，换线程用 handoff_from 并重申权限。独立调查可用 fork_from，盲审按[复审指引](review.md)执行。
- 对照 last_message、recent_failure、commands、checks 的 result 和 freshness，核对 delivery_files 与 workspace_delta_files。tail 仅作线索。进度、子代理结束和投递回执都不能单独证明验收通过。
