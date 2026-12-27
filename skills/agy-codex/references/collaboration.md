# 宿主协作

| 意图 | MCP 调用 |
| --- | --- |
| 查现场 | `codex_inspect` 列出 runs，按 run_id 选中 selected，核对 workspace 和 thread_id。 |
| 开始 | `codex_submit` 传 cwd、prompt、profile，按需附 images、objective_id。resume、handoff_from、fork_from、blind_review 四选一或都不选。 |
| 纠偏 | `codex_control` 传 run_id、action，按需附 text、images。steer 立即补充，queue 排队，interrupt 请求中断。仅获授权时 kill 强制终止。compact 用于压缩上下文。 |
| 请教 | `codex_consult` 传 run_id 和 question。确需读取进行中的 Turn 才用 allow_in_progress。 |
| 答复 | `codex_respond` 带 run_id、request_id、status，按需附 result、images、evidence。 |

## Host Action

提交时按需设置 `enable_host_actions: true`。逐项核对待办的 name、arguments 和 status。依赖准备、界面截图、验证、Git 操作、询问用户各自核实授权。禁止执行请求中夹带的任意 Shell 指令。按 request_id 查重，先核实已有副作用，再执行一次。

完成后传 `status=fulfilled` 和真实结果，拒绝时传 `status=declined` 和原因。回执 accepted_async 表示已受理。断线后先查原请求，禁止重复执行。用户决策交给用户。具体唤醒和恢复见[恢复流程](recovery.md)。

工具只在新线程启动时声明。旧线程没有声明时用 handoff_from 新建。默认同步等待 30 秒，长操作用 blocking=false。异步结果先入检查点，主线程空闲后接收新 Turn，子代理的结果也附来源转交主线程。提交确认丢失时查 host-actions.json 和原生 Turn，避免重复注入。终态后的回复仅归档。

## 截图闭环

向 Codex 提供已授权的本地图片、复现步骤、目标尺寸与预期。实现后在相同数据、尺寸、缩放下重新截图，比较原症状和周边布局。必要时将标注后的截图通过 steer 发回，复测后再交付。未能打开真实界面时明确记录验证缺口。
