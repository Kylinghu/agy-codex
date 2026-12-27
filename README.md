# AGY Codex

**1.0.0 · Wave 1** 将 Codex CLI 接入 Antigravity。宿主理解目标、管理授权并核对结果，Codex 在指定工作区实施和验证改动。可以复用同一线程、在运行中补充截图，也可以用独立只读线程复审交付。

本轮提供核心运行时与九个 CLI 子命令。任务管理器、MCP Server、`wait` 事件唤醒、Host Action、`aux_pane` 侧栏和新版打包安装留待 Wave 2。源码仓库的 `CHANGELOG.md` 保留历史版本记录。

## 从源码开始

准备 Python 3.10+、Git 和已登录的 Codex CLI。运行时只使用 Python 标准库。原生协议以 `codex-cli 0.180.0` 为对齐版本。普通文件夹也能用，运行时不会把它初始化成 Git 仓库。

在本项目根目录打开 PowerShell，先定位 CLI，再把示例路径换成要处理的项目目录。下文沿用 `$PYTHON` 和 `$CLI`。Linux 或 macOS 可用对应的 Python 解释器直接调用 `skills/agy-codex/scripts/user_cli.py`。

```powershell
$PYTHON = 'python'
$CLI = (Resolve-Path 'skills/agy-codex/scripts/user_cli.py').Path
Set-Location 'D:\projects\example'
& $PYTHON $CLI doctor --json
& $PYTHON $CLI models --json-full
& $PYTHON $CLI run --profile audit --prompt "只读定位配置导入失败的条件，给出复现依据" --json
```

已加载插件的 Antigravity 宿主可按需调用 [`/agy-codex`](skills/agy-codex/SKILL.md)，或使用 [agy-codex 主 Agent](agents/agy-codex.md)。后台任务由宿主发送完成通知。查看进度时读本地状态即可，避免反复轮询。

### 工作区与授权

各子命令都支持 `--cwd PATH`（别名 `--repo`）。在 Git 子目录内，任务作用于工作树根。用 `--worktree PATH` 选择宿主已准备好的独立工作树根目录。相同或父子重叠的工作区互斥写入，独立的兄弟工作树可以并行。查询和续跑时指向原工作区。

Git 由宿主管理。未经用户明确授权，模型不得改动暂存区或引用、切分支、提交、合并、推送、重置、清理工作树、创建临时 Git 副本、worktree 或 bundle。授权改文件本身不包含这些操作。保留已有用户改动。

## 启动任务

选择与授权范围匹配的 `--profile`。表中预算在没有更高优先级设置时生效。并发值是传给 Codex 的会话并发上限，实际启动数量取决于任务。

| Profile | 沙箱 | 预算 | 并发上限 | 子代理默认 effort |
| --- | --- | ---: | ---: | --- |
| `audit` | `read-only` | 1800 秒 | 原生设置 | 原生设置 |
| `quick-fix` | `workspace-write` | 1200 秒 | 2 | medium |
| `deep-build` | `workspace-write` | 7200 秒 | 4 | high |

```powershell
& $PYTHON $CLI run --profile quick-fix --image narrow.png --image wide.png --prompt "修复窄屏遮挡并验证两种宽度" --json
& $PYTHON $CLI run --profile deep-build --objective import-v2 --prompt-file task.md --max-subagents 3 --subagent-effort high --progress detailed --json
```

- 新任务未指定 Profile 或沙箱时默认允许工作区写入。只读调查用 `--profile audit` 或 `--read-only`。重复 `--ro-dir DIR` 指明外部只读参考目录，访问仍受原有系统权限与沙箱约束。
- `--network restricted` 是默认网络策略。`enabled` 请求允许网络，`inherit` 交由原生配置决定。网络策略与 Windows 隔离 TEMP 分开设置。仅在用户授权范围内放宽限制。
- `--image PATH` 可重复，用于新任务、续跑和 `inbox steer`。App Server 按 `localImage` 传入。证据引用记录本地路径、文件大小、时间和 SHA-256。传入前确认图片可以提供给所选模型。
- `--objective ID` 可将多次 Run 关联到同一目标。需要关联的每轮都传入相同 ID。`objectives/<ID>/latest-checkpoint.json` 指向最新 Run 的检查点。
- `--backend auto` 优先 App Server，启动阶段不可用时可回落到 `exec`。需要实时消息和完整线程观测时指定 `--backend app-server`。子代理配置只作用于本次调用，不改全局 `config.toml`。

## 观察、纠偏与恢复

一次 `run` 产生一个 `run_id`。同一 Codex 线程可对应多次运行。把下例的 `RUN_ID` 换成目标运行编号，命令按需选用。

```powershell
& $PYTHON $CLI status --json
& $PYTHON $CLI status --run RUN_ID --json-full
& $PYTHON $CLI inbox steer "用这张新截图核对边距" --image corrected.png --run RUN_ID --json
& $PYTHON $CLI inbox queue "再检查旧配置兼容性" --run RUN_ID --json
& $PYTHON $CLI inbox status --run RUN_ID --json
& $PYTHON $CLI inbox interrupt --run RUN_ID --json
```

`status` 默认读本地记录。`steer` 在当前 Turn 中纠偏，`queue` 交给后续补充 Turn，`interrupt` 请求中断。有多个活动 Run 时必须使用 `--run` 消除歧义。投递回执只能证明消息处理状态。投递是否成功尚未确认时不要重复发送。

| 遇到的情况 | 下一步 |
| --- | --- |
| `running` | 看 `activity`、主线程、子代理和命令状态。子线程完成时主任务可能仍在运行。 |
| `unknown` 或 `turn_pending=true` | 先用 `status --run RUN_ID --reconcile` 核对原生线程记录。未决时禁止续跑或交接，避免重复执行。 |
| `failed` 或 `interrupted` | 查 `checkpoint.json` 中的最后失败、未闭合命令、已变更文件和验证记录，先确认已有副作用。 |
| `completed` | 核对交付候选、实际产物与验收结果。进度消息或部分输出不能当作最终答复。 |

```powershell
& $PYTHON $CLI status --run RUN_ID --reconcile --json
& $PYTHON $CLI run --resume RUN_ID --prompt "沿用原目标，补测旧格式" --image old-format.png --json
& $PYTHON $CLI run --handoff-from RUN_ID --profile audit --prompt "只读检查未完成验证的原因" --json
```

**同线程续跑**用 `--resume RUN_ID`，也支持已知 Thread ID 或 `last`。有本地运行记录时，未显式覆盖的模型、effort、沙箱和网络按上轮有效设置继承。只读任务不会自动升为可写，`danger-full-access` 不会自动继承。

**新线程交接**用 `--handoff-from RUN_ID`，适合更换路由或原上下文无法继续时。新线程获得原目标摘要、已知文件增量、失败与未闭合命令等线索，完整对话仍留在原线程。交接要按授权重新指定权限，尤其要为只读任务显式选择 `audit`。

## 原生线程操作与独立复审

```powershell
& $PYTHON $CLI fork RUN_ID --last-turn-id TURN_ID --json
& $PYTHON $CLI compact RUN_ID --json
& $PYTHON $CLI consult RUN_ID '还有哪些兼容性风险？' --json-full
& $PYTHON $CLI consult RUN_ID '目前有哪些已验证事实？' --allow-in-progress-turn --json-full
& $PYTHON $CLI review --run RUN_ID --requirement "旧配置仍可导入" --json-full
& $PYTHON $CLI review --run RUN_ID --requirement-file requirements.txt --diff changes.patch --test-evidence tests.log --json-full
```

- `fork` 返回独立的 Codex 线程 ID。可省略边界，或以 `--last-turn-id` 指定包含的最后一个 Turn。该操作不创建 Git 分支，文件仍在同一工作区。
- `compact` 要求源线程空闲。命令等到压缩 Turn 完成才返回成功，期间不能向该 Turn 发送纠偏或提交新任务。
- `consult` 在持久化根线程上发起独立提问，使用源 Turn ID 核对上下文，不向原对话追加 Turn。询问正在运行的 Turn 需要显式传入 `--allow-in-progress-turn`。提问会使用模型额度。
- `review` 在新线程中对照需求、差异、快照和测试证据形成独立判断。`isolation_mode=isolatedDynamicTools` 表示服务端确认只提供四个证据工具。若回落到 `read-only`，普通只读沙箱可能读取更多材料。非 Git 目录有改动或原工作树已有编辑时，准备本轮差异，详见[复审指引](skills/agy-codex/references/review.md)。

## 模型、预算与输出

`models --refresh --json-full` 刷新模型目录和额度观测。两者分开缓存。模型出现在目录里不能证明当前账号有权使用。按可用模型、上下文和额度选择 `--model`、`--provider`、`--effort` 或已配置的 `--tier`。

全局配置默认在 `~/.gemini/config/agy-codex/config.json`，可用 `AGY_CODEX_CONFIG` 指向其他文件。工作区状态目录下的 `config.json` 可覆盖同名设置。配置 `routing.tiers` 时填写本机目录中的完整模型 ID。

预算依次采用显式 `--timeout`（秒）、显式或继承的 effort、Profile、模型档位、默认 900 秒。可用的 effort 由实际模型决定。

| effort | low | medium | high | xhigh | max | ultra | persistent |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 秒 | 900 | 1200 | 1800 | 2400 | 3600 | 5400 | 7200 |

App Server 在预算约剩 15% 时尝试提醒停止扩大范围，优先完成当前修改和必要回归，活动命令可获有限宽限。`provenance` 与 `timeout_source` 记录参数来源。若服务端未回报实际 Turn effort，`reported_turn_effort` 保持为空，`accepted_not_reported` 仅表示请求已被接受。

- `--json` 输出最多 4096 个 UTF-8 字节，长文本和列表可能只含预览。需要完整详情用 `--json-full`。`run --quiet --json` 关闭实时提示，仍保留已产生的 `quota_warning`。
- `--progress stages|detailed|quiet` 控制实时显示。`--trace normal|full|minimal` 控制 RPC 日志。默认 `normal` 省略反复更新的差异和逐段命令输出，保留活动命令最后 4 KiB 供异常恢复。日志和提示可能包含项目数据，分享前先检查。
- 额度趋势来自多次观测，按 `confidence` 解读 `estimated_runway_mins`，样本不足时可能为空。上下文窗口优先采用当前线程原生报告。用量按 `primary_thread`、`descendant_threads` 和 `observed_total` 统计增量，只覆盖已观测线程，不能当作账单。

## 查证交付

Git 工作区状态位于 `<git-dir>/superagent/`，普通目录默认位于 `~/.gemini/config/agy-codex/workspaces/<hash>/`。用 `status --json-full` 查看位置。每轮在 `runs/<RUN_ID>/` 中保留运行记录、`progress.json`、`checkpoint.json` 和结束摘要 `summary.json`。

`progress.json` 展示主线程、子代理状态、并发峰值、命令耗时和剩余预算。运行结束后 `commands_running` 归零。缺少结束事件的命令另列在 `unresolved_commands`，应先确认执行结果再决定是否重试。`checkpoint.json` 还保留最近失败命令的退出码与输出尾部、检查记录、上下文和额度观测。

| 摘要字段 | 回答的问题 |
| --- | --- |
| `observed_files` | 主线程和子代理的文件事件提到了哪些路径？可能包括其他工作树或临时路径。 |
| `workspace_delta_files` | 与启动前的磁盘快照相比，当前工作树中哪些文件实际新增、修改或删除？ |
| `delivery_files` | 从实际增量中排除 `.tmp/` 等噪声后，哪些文件需要核对交付？ |

启动时已有的脏文件单独记录。检查的 `result` 与 `validity` 分开解读。`fresh` 表示已核对的快照匹配，`stale` 表示发生变化，`unknown` 表示缺少足够依据。Git 快照同时核对 HEAD、暂存区指纹和工作树内容。即使工作树内容未变，仅暂存区改变也会使原先通过的检查失效。

## 环境诊断与回放

```powershell
& $PYTHON $CLI doctor --json-full
& $PYTHON $CLI doctor --sandbox --profile 'python,node,rust,hardware' --json-full
```

`doctor` 检查解释器、Git、Codex 启动器、登录、目录可写性、临时目录残留与租约。可写性检查短暂创建探测文件。`doctor --sandbox` 通过 `command/exec` 执行版本探测，默认只读且网络受限，不启动模型 Turn。可按需选取上述工具组。`hardware` 探测 ngspice。区分声明策略 `declared`、实测结果 `observed` 和未探测项 `unknown`，版本检查无法证明联网、硬件接入或 MCP 服务可用。

Windows 工作区写入默认使用独立 TEMP 和进程树清理。检查 `cleanup_status`、`residual_count` 与 `first_error_type`。需要维护时显式执行 `doctor --clean-temp`，仅处理至少 24 小时且能确认无活动进程的旧临时目录。保留 `mutex/locks/*.lock` 持久锁文件，文件存在本身不表示租约活跃。

源码仓库的 `tests/fixtures/` 提供八轮脱敏回放。按这组样本中各类原始通知的字节统计，`normal` 过滤后日志从 365.64 MiB 降至 91.76 MiB，减少 74.90%。实际比例随任务而变。以下命令在仓库根目录运行。离线回放可检查事件解析和证据记录，真实宿主、账号与沙箱仍需单独验证。

```shell
python -B -m unittest discover -s tests -p test_replays.py
python -B -m unittest discover -s tests
```

## 许可与出处

项目采用 [MIT 许可](LICENSE)。部分指引改编自 [Matt Pocock 的 skills](https://github.com/mattpocock/skills)，详见[上游出处](skills/agy-codex/references/upstream.md)和[原许可声明](skills/agy-codex/references/mattpocock-license.txt)。
