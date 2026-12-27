# AGY Codex

**1.1.0** 将 Codex CLI 接入 Antigravity。宿主理解目标、管理授权并核对结果，Codex 在指定工作区实施和验证改动。可以复用同一线程、在运行中补充截图，也可以用独立只读线程复审交付。

## 安装与升级

准备 Python 3.10+、Git 和已登录的 Codex CLI。在源码根目录执行。全局与项目安装任选一种，升级时对同一目标重跑原命令。

```powershell
python install.py --global --json
python install.py --project 'D:\projects\example' --json
```

默认目标为 `~/.gemini/config/plugins/agy-codex`，项目目标为 `<项目>/.agents/plugins/agy-codex`。安装器将当前解释器写入插件内的 `mcp_config.json`，保留宿主变量 `${PLUGIN_ROOT}`、`${PLUGIN_DATA}`，无需编辑用户级 MCP 配置。移动解释器后请重装。相同内容重复安装返回 `changed=false`。旧版移到同级配置根下的 `agy-codex-install-backups`，未标记为本安装器所有的目录会保留。卸载时在原命令后加 `--uninstall`，保留任务数据。升级或卸载前先结束活动任务。

在 Antigravity 的 Customizations → Installed 启用插件，必要时重启宿主。新会话选择 agy-codex 主 Agent，调用 `codex_inspect` 核对工具发现，打开侧栏（`aux_pane`）核对运行列表。空目录下列表为空属正常。安装成功只说明文件已部署。

## 托管任务

用 `codex_submit` 启动，`codex_inspect` 查看进度和交付，`codex_control` 纠偏或中断，`codex_respond` 回复宿主请求，`codex_consult` 旁路提问。宿主可用 CLI `wait RUN_ID --after REV --data-dir DIR` 默认无限等待事件，先读返回的 `event`。所有 CLI 子命令均支持 `--data-dir DIR`。DIR 取 MCP 实际使用的数据目录，等效于 `AGY_CODEX_STATE_DIR`。超时事件 `timeout` 退出码为 3，任务仍可能运行。详见[宿主交互](skills/agy-codex/references/collaboration.md)、[运行时接口](docs/wave1-runtime.md)和[更新记录](CHANGELOG.md)。

## 使用与恢复

- 选择 [agy-codex 主 Agent](agents/agy-codex.md) 或调用 [`/agy-codex`](skills/agy-codex/SKILL.md)。Codex 负责项目写入，宿主核对授权和验收。未经明确授权不改 Git 元数据。
- 按需启用 `enable_host_actions`。宿主按 request_id 核对副作用，答复 fulfilled 或 declined。环境变量 `AGY_CODEX_IDLE_SECONDS` 默认 600 秒，`AGY_CODEX_ACTION_TIMEOUT` 默认 30 秒。
- 断线后按[恢复流程](skills/agy-codex/references/recovery.md)核对原运行。已停止但终态未确认时优先用 `codex_control(run_id="RUN_ID", action="reconcile")` 对账。只读复审使用 `blind_review: true`，可指定 review_of 或冻结的 review_diff，详见[复审指引](skills/agy-codex/references/review.md)。
- 无 MCP 时可独立执行 CLI。工作区、模型、预算、图像、线程操作、诊断与交付字段见[CLI 手册](skills/agy-codex/references/cli.md)。

```powershell
$CLI = (Resolve-Path 'skills/agy-codex/scripts/user_cli.py').Path
python $CLI doctor --json
python $CLI run --cwd 'D:\projects\example' --profile audit --prompt "只读定位配置导入失败" --json
```

## S3 / S4 安装验收

在源码根目录执行。下例使用全局安装，项目安装请将 $Plugin 换成安装结果中的 plugin 路径。S3 在临时目录中启动两个独立 stdio 会话，核对普通工具、应用工具、面板资源及版本。S4 使用已有托管运行，先读取 revision，等待一次事件后重新连接核对。两个探针均不提交模型任务。S4 输出中的 exit_code 是 wait 的退出码，探针自身成功时退出 0。

```powershell
$Plugin = Join-Path $HOME '.gemini/config/plugins/agy-codex'
python -B tools/probes/s3_mcp.py --plugin "$Plugin"
$DataDir = Read-Host '输入 codex_submit 返回的 data_dir'
$RunId = Read-Host '输入 codex_inspect 返回的 run_id'
python -B tools/probes/s4_wait.py --plugin "$Plugin" --data-dir "$DataDir" --run "$RunId" --timeout 5
```

**真机验收**。刷新 Antigravity 的 MCP 工具列表，确认模型仅看到五个 codex 工具。从侧栏和 `+` 菜单分别打开 AGY Codex，确认空参能载入总览。切换主题，检查窄屏显示。用已授权的测试目录提交一项 `profile=audit`、`enable_host_actions=true` 的任务，要求调用 `host_request_decision`，在等待期间保持 `blocking=true`。记录 submit 回执，在主 Agent 和 agy-codex Agent 中分别验证后台完成通知。

```powershell
$Rev = Read-Host '输入提交时的 revision'
$S4 = @('tools/probes/s4_wait.py','--plugin',$Plugin,'--data-dir',$DataDir,'--run',$RunId)
python -B @S4 --after $Rev --timeout 120 --expect escalation
# 在侧栏回传结果或拒绝，随后执行
python -B @S4 --timeout 180 --expect done
```

检查提前到达的待办也会立即返回。若请求已超时转异步且任务已结束，迟到回复只归档。运行中关闭侧栏、刷新 MCP 后按同一 run_id 重开，核对 revision 不回退。另用有交付文件的 Run 验证 fileView，确认切换任务后输入指令只发给所选 Run。只在专用测试任务中验证 Kill，并确认其他并行任务继续运行。

在没有宿主会话时，用以下命令分别跑 S3、S4 离线验收。测试自动安装到临时目录，S4 使用本地管理器和模拟运行记录。预期两个测试均为 OK，超时事件退出码 3，已结束运行退出码 0。

```powershell
python -B -m unittest discover -s tests -p test_wave2_install.py -k test_installed_stdio_panel
python -B -m unittest discover -s tests -p test_wave2_install.py -k test_installed_wait_shares_mcp_data
```

探针只能验证本地协议。进入真实宿主后还需核对侧栏渲染、交互和后台通知送达。

## 许可与出处

项目采用 [MIT 许可](LICENSE)。侧栏内嵌官方 `@modelcontextprotocol/ext-apps@2.2.0`，完整的 Apache-2.0 与 MIT 过渡许可声明随 HTML 分发。部分指引改编自 [Matt Pocock 的 skills](https://github.com/mattpocock/skills)，详见[上游出处](skills/agy-codex/references/upstream.md)和[原许可声明](skills/agy-codex/references/mattpocock-license.txt)。
