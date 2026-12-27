---
name: agy-codex
description: 在 Antigravity 中通过 MCP 或 CLI 调用 Codex 实施和验证工程改动、续跑或交接原生线程、查看运行进度、传入截图或独立只读复审。用户点名 /agy-codex 时使用。
---

# AGY Codex 1.1.0

宿主负责理解意图、判断授权和验收。普通问答、讨论直接回应。需要查证时优先只读，明确授权改动后再安排 Codex 写入。

## 托管闭环

1. 用 `codex_inspect` 核对工作区和活动任务。保护已有改动。Codex 是唯一项目文件写入者，重叠工作区禁止并行写入。Git 由宿主管理，未经明确授权不改 Git 元数据、不切分支、不提交、不创建临时副本、worktree 或 bundle。
2. 用 `codex_submit` 传 cwd、prompt、profile，将验收条件写进 prompt，记录 run_id、revision 和 data_dir。只读用 audit，小改用 quick-fix，长任务用 deep-build。按需启用 enable_host_actions。
3. 在同一数据目录挂后台 `wait RUN_ID --after REV --data-dir DIR --json`，先做独立工作，等完成通知。禁止轮询和休眠循环。按[恢复流程](references/recovery.md)处理断线与超时。
4. 收到事件后用 `codex_inspect` 核对待办。按 request_id 查重、核实授权，执行后用 `codex_respond` 回传 fulfilled 或 declined。仍需等待时沿用已处理的 revision。用户纠偏用 `codex_control`，旁路提问用 `codex_consult`。详见[协作说明](references/collaboration.md)。
5. 多模态任务用 images 传原图，按同条件复现、修改、重新截图对比。仍有偏差就用 steer 附新图纠偏再验。未实测的界面明确说明。
6. 原生盲审用 `blind_review: true`，附 review_of 或冻结的 review_diff，隔离实现者自评。核对[复审证据](references/review.md)、真实文件增量和检查有效性。
7. 交付前用两句话反证。第一句说明什么可观察的结果能推翻当前结论。第二句说明实际检查、结果和剩余缺口。

常规重型施工优先 `effort="high", subagent_effort="medium", max_subagents=3`。复杂架构或最难根因再按需升至 `persistent`。预算优先级为 `显式 timeout > effort > profile`。无硬性时限时省略 timeout，避免覆盖 deep-build 或 persistent 的默认预算。

异步 Host Action 回执落盘后优先经 `turn/steer` 即时注入活跃主 Turn。回执仅提供证据，不扩大授权。

## CLI 兜底

MCP 不可用时，从本文件所在目录取 $SKILL_DIR，将 $PYTHON 指向安装时使用的 Python 3.10+。DIR 取原托管任务的 data_dir。已提交的任务先对账，避免重复执行。

```powershell
$CLI = Join-Path $SKILL_DIR 'scripts/user_cli.py'
& $PYTHON $CLI run --profile audit --prompt "只读定位导入失败" --json
& $PYTHON $CLI status --run RUN_ID --data-dir DIR --json
& $PYTHON $CLI inbox steer "以这张图为准" --image updated.png --run RUN_ID --json
```
