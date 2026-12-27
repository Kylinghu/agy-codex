# Changelog

## 1.1.0 — 2026-12-27

- Host Action 同步等待受 RPC 预算约束，异步回执优先通过 turn/steer 投递，收尾时保留主交付报告。
- 托管超时或 Owner 丢失后尝试有限对账。新增 codex_control 的 reconcile 操作。CLI 各子命令支持 --data-dir，status 可按 Run ID 跨工作区查询。
- 侧栏区分同步阻塞和异步待办，折叠历史命令异常，显示子代理角色与实际命令摘要。
- codex_inspect 摘要增加用量、上下文、额度观测和调度来源。长任务定期刷新额度。
- 更新调度建议和事件等待示例，说明运行预算优先级。
- Windows 后台启动隐藏控制台，确认终态后按归属清理遗留临时目录。
- 补齐盲审用量、终态活动计数、证据修订号和迟到回执交接。

## 1.0.0 — 2026-12-27

### Wave 2

- Add a shared Run manager, five MCP tools, an aux_pane, host requests and blind review from a source Run or frozen diff.
- Add `wait RUN_ID --after REV --data-dir DIR` for event notifications. A timeout exits with code 3.
- Bind MCP to the installing interpreter and include the offline panel. Preserve backups and task state across upgrades and uninstall.

### Wave 1

- Replace the former workflow controller with one Run CLI. Use `run` for a new task, `--resume` for the same thread and `--handoff-from` for a fresh thread. Reconcile pending turns before either continuation.
- Add execution profiles, separate sandbox and network settings, per-run subagent limits, image input and parameter provenance. Resuming a read-only run preserves that boundary by default.
- Multiplex App Server requests and support `fork`, `compact`, `consult` and independent `review`. Report whether the server confirmed isolated evidence tools or the reviewer used a new read-only thread.
- Track commands and token deltas across observed threads. Separate operation paths, workspace changes and delivery candidates. Save failed and unresolved commands in checkpoints and bind check validity to the workspace and Git index.
- Separate quota observations from the model catalog, filter noisy traces and bound compact JSON output. Add sandbox command probes, Windows long-path cleanup and explicit maintenance of abandoned temporary directories.
- Add eight sanitized RPC replays. Move the developer smoke utility to `tools/`.

## 0.3.3 — 2026-12-06

- Isolate the installer platform predicate and test CODEX_HOME so offline tests do not depend on the host OS or existing Codex configuration.
- Capture CLI JSON output in the inbox alias test; validate it as JSON.
- Run the existing offline matrix on pushes and pull requests targeting main, while retaining manual dispatch.
- Align README and generic Skill guidance with the current runtime.

- Make installer output safe on non-UTF-8 consoles.

- Discover Windows Desktop launchers and report launcher diagnostics; keep quota discovery compatible with older App Servers and validate cache freshness.
- Preserve structured failures, recovery actions, partial progress, usage, context and separate file-change sources across runs.
- Fix deadline grace, soft-brake accounting, tier precedence and handoff objective retention.
- Clarify host-neutral orchestration, Plus tier selection and recovery decisions.

## 0.3.2 — 2026-12-02

- Interrupt silent Turns after `--first-activity-timeout` and report `provider_stalled`.
- Attribute quota to the effective model route and warn when an account window reaches 85%.
- Preserve inherited ACLs for Python scratch directories in isolated Windows TEMP.
- Include Git worktree changes from shell and Python edits in Run summaries and handoffs.
- Carry external reference directories across handoffs using repeatable `--ro-dir`.
- Document tiered timeouts, Windows line endings, and sandbox versus host verification.

## 0.3.1 — 2026-11-29

- Add tiered default timeouts, soft wrap-up, bounded grace and automatic App Server reconciliation.
- Add `--handoff-from` for fresh-Thread cross-model/provider continuation.
- Expose cached quota warnings and model catalog `cli_args`.
- Isolate Windows workspace-write TEMP/TMP outside the worktree.

## 0.3.0 — 2026-11-28

- Introduce the shared lightweight runtime for Git and non-Git workspaces, native Thread continuation and optional Strict Workflow.
- Add independent read-only Reviewer, isolate completed Worker reports, and reduce Strict preflight and snapshot overhead.
- Add TTL model catalog caching and the inbox `--message` alias.
- Add Windows Job Object lifecycle handling and installer in-place fallback for locked plugin directories.

## 0.2.0 — 2026-11-24

- Add native Codex App Server backend, model/provider routing and discovery, alongside exec compatibility.
- Add live queue, steer, interrupt and durable Inbox delivery evidence.
- Add active-turn usage attribution and native Thread reconciliation.

## 0.1.1 — 2026-11-21

### Fixed

- Match task scope from the repository root, with `**` spanning zero or more
  directories and ordinary wildcards staying within one path component.
- Include explicitly named ignored files in task baselines and review snapshots,
  so their changes invalidate stale evidence. Keep ignored dependency and build
  directories outside the default snapshot.
- Restore recorded user decisions and environment resolutions when a reviewer is
  recreated after later revisions, including older saved review packets.
- Include the project's `LICENSE` in Python-installer copies.

### Validation and documentation

- Run the offline test suite in GitHub Actions on Ubuntu and Windows with
  Python 3.10 and 3.12.
- Add regression coverage for task scope, ignored-file evidence, reviewer
  recovery, and installed license contents.
- Keep test fixtures portable across Windows temporary-path aliases and
  non-UTF-8 process encodings.
- Clarify the Python interpreter used by Antigravity workflows and place relevant
  final integration checks in plans that change coupled behavior.

## 0.1.0 — 2026-11-21

- Initial public release of the Antigravity plugin, serial Codex controller,
  persistent task and plan state, read-only review loop, and offline test suite.
