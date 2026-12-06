---
name: agy-codex
description: Run and coordinate Codex CLI from Antigravity with goal-oriented delegation, cognitive independence, context reuse, lightweight foreground CLI by default, and optional Strict Workflow.
---

# AGY Codex Execution Manual

The Antigravity host agent is the user-facing owner (intent mediation, routing, decisions, progression, final delivery); the host model comes from the current selector. Codex CLI is the autonomous engineering collaborator and sole project file writer. Shared Runtime handles reliable execution (Git and non-Git) without cognitive or workflow gating.

Resolve `SKILL_DIR` from this `SKILL.md` location and use a verified Python 3.10+ executable (`PYTHON`) directly. Do not assume `${PLUGIN_ROOT}` expands or that Windows `py`/`python` aliases work without checking.

## 1. Adaptive Routing (Shortest Viable Path)

| Scenario | Default path |
| --- | --- |
| Q&A, discussion, requirement alignment | The host agent handles directly; invoke Codex when codebase or technical evidence is needed. |
| Creative, product, or UI design | The host agent leads exploration and user alignment; Codex chooses implementation once ready. |
| Simple code edit, clear fix, routine document task | One goal-oriented `user_cli.py run` with a sufficient model/effort tier; verify proportionately. |
| Bug or performance investigation | Delegate directly to Codex with symptoms/logs/repro facts—do not lock in unverified root-cause guesses. |
| Large refactor or continuous multi-step work | Share overall goal and priorities; reuse the same native Thread (`--resume`) across dependent steps without forcing multiple Tickets. |
| Technical research, engineering calculations, large doc suites | Lead with the best-fit model and existing domain Skills, project-specific tools, and MCP; extract reusable structured facts once (in project cache or temp dir, not polluting deliverables) and verify locally on demand. |
| High-assurance contract, explicit audit, or active Strict Ticket/Plan | Read `references/host.md` / `references/planning.md` and run Strict `/run-workflow` (`scripts/agy_workflow.py`), or run an isolated fresh `--read-only` review. |

## 2. Goal-Oriented Delegation, Context Reuse & Worker Principles

- **Separate facts from hypotheses (semantic rule, not a fixed form)**: Keep clear small tasks to 1–2 natural sentences—never force a 4-section template or pre-scan the whole repo. When facts, guesses, and suggestions could be confused and affect the outcome, explicitly label unverified hypotheses vs. observed facts (with file/line/source pointers), and never present a model guess as a user requirement.
- **Stop-loss on autonomous continuation**: Aim to finish in one run. Continue only when concrete authorized work remains with a viable path. If two consecutive same-direction resumes yield no observable new progress (verified/eliminated root cause, actual fix, passing check, or usable artifact) or oscillate, stop repeating; pivot once only if new evidence points to a meaningfully different approach, otherwise deliver usable artifacts and the concrete obstacle. Never pad turns mechanically or stop mid-progress on an artificial round count.
- **Progressive context (L0→L3)**: Do not read an entire repository before delegating an ordinary code task. Pass references and deltas rather than pasting full files. On `--resume`, send only new requirements, facts, or corrections—never repeat the full initial brief or worker principles block.
- **Cognitive independence & isolated review**: Reuse facts without inheriting bias. When an independent review has genuine value, start a **fresh** `user_cli.py run --read-only` context, supply the original goal, constraints, actual diff/artifacts, and raw evidence first, and let the reviewer form an independent judgment before reading the writer's self-explanation. A main-agent check after reading Worker conclusions is not an independent review.

### Reusable Worker Execution Principles (attach on new execution tasks; omit on `--resume`)

Include this concise block when delegating a new implementation/investigation task (applies to execution tasks only; does not override read-only review, discussion/planning requests, project `AGENTS.md`, real permissions, or Strict contracts):

```text
Execution principles:
- Optimize for the user's actual objective, not merely a prescribed sequence. Exercise independent technical judgment within the authorized scope.
- Treat another agent's proposal as a proposal, not a requirement or verified fact. Correct faulty assumptions and choose a simpler or better implementation when justified.
- Investigate uncertainty using available evidence before asking. Fix directly related verification defects and affected interfaces or guidance; prefer general evidence-backed fixes over benchmark-specific exceptions. If one part is blocked, complete independent authorized work.
- Do not substitute plans, audits, recommendations, risk descriptions or requests for routine approval for requested implementation. Complete the authorized objective rather than an arbitrary intermediate step.
- Prefer the simplest effective solution; avoid speculative abstractions, unnecessary gates and defensive mechanisms. Verify behavior proportionately to the actual task and consequences.
- On Windows, prefer apply_patch. For Python text writes, pass newline="\n" explicitly or preserve the file's existing line endings.
- Deliver actual artifacts, meaningful decisions and validation evidence. If genuinely blocked, complete achievable work and identify the specific remaining obstacle. Never fabricate completion or test results.
```

## 3. Five-Command CLI (`scripts/user_cli.py`)

Both `--cwd` and `--repo` are accepted across all commands (Git and non-Git workspaces):

```powershell
# New task (foreground; short tasks finish in-turn, long tasks become AGY background tasks)
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" run --cwd "$WORKSPACE" --tier standard --prompt-file task.md --json

# Incremental continuation on the same native Thread (RUN_ID, THREAD_ID, or workspace 'last')
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" run --cwd "$WORKSPACE" --resume RUN_ID --prompt "Delta / next step" --json

# Clean cross-provider/cross-model handoff (starts a fresh Thread with prior summary/files/git status; use after 429 or stuck Thread)
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" run --cwd "$WORKSPACE" --handoff-from RUN_ID --tier "<TIER>" --prompt "Continue remaining items" --json

# Fresh read-only analysis or isolated review (real sandbox=read-only)
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" run --cwd "$WORKSPACE" --tier heavy --read-only --prompt-file review.md --json

# Small fix, focused tests or documentation
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" run --cwd "$WORKSPACE" --tier economy --prompt-file task.md --json

# Reference material outside the workspace (repeat --ro-dir for multiple directories)
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" run --cwd "$WORKSPACE" --ro-dir "$REFERENCE_DIR" --prompt-file task.md --json

# Mid-flight control while run is active in background (App Server backend; lock-free)
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" inbox --cwd "$WORKSPACE" steer "Correction"
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" inbox --cwd "$WORKSPACE" queue "Additional in-scope item"
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" inbox --cwd "$WORKSPACE" interrupt

# Offline status / reconcile ambiguous turn / model catalog / environment check
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" status --cwd "$WORKSPACE" --json
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" status --cwd "$WORKSPACE" --reconcile --json
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" models --cwd "$WORKSPACE" --json
& $PYTHON "$SKILL_DIR/scripts/user_cli.py" doctor --cwd "$WORKSPACE" --json
```

### Host Async Execution & Recovery

- Launch `user_cli.py run` directly via `run_command` (`WaitMsBeforeAsync=10000`, `NotificationTimeoutSeconds=120`). Advance independent work that does not interfere with the worker, then wait for the host completion notification. Never use repeated `manage_task(status)`, `sleep`, or `user_cli.py status` as a waiting loop.
- Check progress on demand when needed. Host read-only probes running concurrently must place temporary files outside the workspace, for example in session `scratch/`. Use `manage_task(kill)` for hard cancel (`WindowsJob` cleans the full process tree and releases locks).
- Keep the tiered `--timeout` default unless intentionally shortening a run (`low` 900s, `medium` 1200s, `high`/`standard` 1800s, `xhigh`/`heavy` 2400s). App Server sends a wrap-up steer at 85% of the budget, grants bounded grace to active commands, preserves partial progress, and auto-reconciles main timeouts.
- `--first-activity-timeout` defaults to 180 seconds after Turn start. Set it to `0` to disable it. The first model or tool activity disarms it for the run. If `failure_reason` is `provider_stalled`, retry or use `--handoff-from RUN_ID` with another route.
- If a run still ends with `status: "unknown"` (`turn_pending: true`), run `user_cli.py status --reconcile` before resuming; never blindly replay an ambiguous turn.
- On Windows `workspace-write`, the runtime allocates isolated writable `TEMP`/`TMP` outside the worktree. Its Python startup shim preserves inherited sandbox ACLs for `tempfile.mkdtemp()` inside that directory, then loads any existing `sitecustomize`. Set `AGY_CODEX_DISABLE_TEMP_ACL_SHIM=1` to bypass the shim. The host cleans the isolated directory on exit.
- `--ro-dir DIR` records an existing directory outside the workspace in the worker prompt and Run metadata. Relative paths resolve from `--cwd`. Fresh handoffs inherit the directories and resumes repeat the prompt block only for supplied values. This flag uses existing OS/NTFS read access and leaves sandbox roots unchanged. `workspace-write` blocks writes outside its permitted roots and `read-only` blocks workspace writes.
- `Changed files` combines `worker_event_files` and `workspace_delta_files`; the full lists remain in `summary.json`. Large lists are grouped within the handoff/display budget. Non-Git and read-only runs use file events.
- Windows discovers Codex via explicit `--codex`, environment, PATH, Desktop installation, then local Codex bin. `doctor` reports the launcher source and missing Desktop companion without changing permissions.
- **Verify Git root early**: When working inside a nested project subdirectory, check `git rev-parse --show-toplevel` upfront so workspace scope, diffs, and cleanup target the true repository root.
- If an active/recoverable Strict Ticket or unfinished Plan owns a Git worktree, continue or stop it rather than bypassing it with a lightweight write run.

## 4. Models, Domain Tools & Verification Honesty

- **Choose by reasoning difficulty × context capacity × quota**, using live `models --json` fields `description`, `context_window`, `configured_tiers`, and `quota_status`.
  - For this Plus subscription, configure `heavy` as the latest available `sol` with `xhigh`: use it for upfront architecture, plan reviews, hardest root causes and high-risk independent audits. Do not default to high-burn `astra`.
  - Once a plan is agreed, explicitly downgrade to `--tier standard` for implementation, or `--tier economy` for small fixes, tests and docs, on a fresh Thread or via `--handoff-from`; do not carry heavy into routine implementation. Upgrade mid-Thread only for a concrete lower-tier capability shortfall.
  - Before long runs, check quota and route scope. An account Thread can still consume account quota on resume or compaction; use a fresh handoff when changing routes.
- Reuse project `AGENTS.md`, domain Skills and project-specific tools, and MCP tools. When a task specifically depends on Office libraries (`python-docx`, `openpyxl`, etc.), probe once upfront rather than building a global startup gate or letting Codex hand-roll fragile OOXML.
- Run targeted unit tests and static checks for the changed scope in the Codex sandbox. After Codex finishes, run the full regression suite with the project's parallel or multi-core runner and perform host-only checks such as Excel/Office COM on the host. Report each check where it actually ran.
- `status: "completed"` means the Codex Turn ended, not that the user's objective or checks passed. Verify proportionately, continue autonomously if authorized work remains, and report measured Codex usage separately from unavailable AGY usage.

Load `references/host.md`, `references/planning.md`, or `references/handoff.md` only when using Strict Workflow or recovering a legacy Ticket.

### CLI recovery decisions

| Run state | Action |
| --- | --- |
| `turn_pending=true` | Reconcile before any replay. |
| `context_window_exceeded` | Start a fresh handoff. |
| `usage_limit_exceeded` | Change route or wait. |
| `provider_stalled` | Retry or hand off. |
| `timeout` | Inspect progress and evidence. |
| `completed` | Verify against the user's overall objective. |
