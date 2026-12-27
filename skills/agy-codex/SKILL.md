---
name: agy-codex
description: 在 Antigravity 中调用 Codex CLI 实施和验证工程改动、续跑或交接原生线程、查看运行进度、传入截图或独立只读复审。用户点名 /agy-codex 时使用。
---

# AGY Codex 1.0.0 · Wave 1

宿主负责理解意图、判断授权和验收。普通问答、讨论直接回应。需要查证时优先只读，明确授权改动后再安排 Codex 写入。

## 选择任务和工作区

- 从本文件位置取得 `$SKILL_DIR`，用已验证的 Python 3.10+ 解释器 `$PYTHON`。示例在目标工作区执行，也可给子命令加 `--cwd PATH`。
- 先确认工作区根目录和已有修改。Codex 是唯一项目文件写入者。重叠目录不并行写，独立写入可指定宿主预建的 `--worktree PATH`。
- Git 由宿主管理。将此边界告知执行者。未经用户明确授权，不改 Git 元数据、不切分支、不提交、不创建临时 Git 副本、worktree 或 bundle。保留用户已有修改。
- 新任务传目标、范围、事实与验收条件。只给必要的路径、症状和样例，标出待验证的假设。让 Codex 独立判断并完成范围内的改动与必要验证。
- 按需查看 `models --json-full` 选择可用模型与 effort。使用 `audit` 只读调查、`quick-fix` 小改或 `deep-build` 长任务。网络默认受限，不为绕过失败自行提权。

```powershell
$CLI = Join-Path $SKILL_DIR 'scripts/user_cli.py'
& $PYTHON $CLI run --profile audit --prompt "只读定位导入失败的触发条件" --json
& $PYTHON $CLI run --profile quick-fix --prompt-file task.md --image example.png --json
```

## 运行中

后台任务启动后先做互不干扰的工作，再等宿主完成通知。仅在用户询问、需要干预或恢复时查看状态，避免循环轮询或定时休眠。以下命令按需选用，`RUN_ID` 指目标运行。

```powershell
& $PYTHON $CLI status --run RUN_ID --json
& $PYTHON $CLI inbox steer "以这张图为准" --image updated.png --run RUN_ID --json
& $PYTHON $CLI inbox queue "补测原格式" --run RUN_ID --json
& $PYTHON $CLI inbox interrupt --run RUN_ID --json
```

同一工作区有多个活动 Run 时必须指定目标。用 `inbox status --run RUN_ID` 检查投递，收到回执后仍需核对实际结果。未知投递不要自动重发。

## 恢复与验收

- `turn_pending=true` 或状态为 `unknown` 时先执行下面的对账命令。仍未确认则停止重放，不发起续跑或交接。
- 读取 `checkpoint.json` 核对最后失败命令、未闭合命令、实际增量与验证状态。确认是否已有副作用后再继续。
- 同线程续跑只传增量。需要新线程时用交接，按授权重新指定权限。只读任务交接显式用 `--profile audit`。

```powershell
& $PYTHON $CLI status --run RUN_ID --reconcile --json
& $PYTHON $CLI run --resume RUN_ID --prompt "只补剩余验证" --json
& $PYTHON $CLI run --handoff-from RUN_ID --profile audit --prompt "核对失败原因" --json
```

按需用 `--json-full` 核对完整文件清单、用量和检查有效性。区分进度、最终答复和实测结果。只有剩余工作明确且有可行路径时才继续。

- 需要独立判断时，按[复审指引](references/review.md)调用 `review`，先给原始材料，避免传入实现者自评。
- 需要分叉、压缩、旁路提问、诊断或调整预算时，查[命令与证据说明](../../README.md)或运行相应子命令的 `--help`。
