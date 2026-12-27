#!/usr/bin/env python3
"""Run, observe and review Codex work in Git worktrees and plain directories."""
from __future__ import annotations

import argparse
import codecs
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading

import config
import evidence
import inbox
import routing
import runtime
from backends import codex_app_server as native
from common import WorkflowError, atomic_json, read_json
from platform_windows import plugin_state_root
from runtime import latest_run, list_runs, load_run, resolve_codex, resolve_workspace


def _read_prompt(args):
    if args.prompt_file:
        return Path(args.prompt_file).expanduser().read_text(encoding="utf-8-sig")
    if args.prompt == "-":
        return sys.stdin.read()
    if args.prompt or args.prompt_text:
        return args.prompt or args.prompt_text
    if args.resume:
        return "Continue the current task within its existing scope."
    if args.image:
        return ""
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise WorkflowError("Provide prompt text, --prompt-file, or stdin.")


def _json(value):
    ascii_only = codecs.lookup(sys.stdout.encoding or "utf-8").name != "utf-8"
    return json.dumps(value, ensure_ascii=ascii_only, separators=(",", ":"))


def compact_json(value, *, budget=4094):
    """Bound the encoded JSON including escaping. Reserve two bytes for Windows CRLF."""
    def fits(data):
        return len(_json(data).encode("utf-8")) <= budget

    if fits(value):
        return _json(value)
    if isinstance(value, list):
        value = {"items": value, "count": len(value)}
    out = {"truncated": True}
    priority = ("status", "run_id", "revision", "quota_warning", "turn_pending", "failure_reason", "next_action",
                "thread_id", "activity", "pending_actions", "result_kind", "latest_run",
                "file_counts", "unresolved_commands", "sandbox", "network", "profile", "provenance",
                "requested_effort", "reported_turn_effort", "effort_confirmation", "timeout_seconds",
                "timeout_source", "result_path", "checkpoint_path", "isolation_mode", "progress",
                "usage", "context", "quota_status", "sandbox_probe", "snapshot_status", "error",
                "models", "items")
    previews = ("changed_files", "text", "result_excerpt")
    for key in dict.fromkeys((*priority, *(k for k in value if k not in previews), *previews)):
        if key not in value:
            continue
        item = value[key]
        if key == "quota_warning" and isinstance(item, dict):
            item = {k: item[k] for k in ("level", "primary_used_percent", "secondary_used_percent",
                                         "ordinary_usage_allowed", "message") if k in item}
            if item.get("message"):
                item["message"] = item["message"][:220]
            if not fits({**out, key: item}):
                item.pop("message", None)
        if key == "latest_run" and item:
            item = json.loads(compact_json(item, budget=min(2800, budget)))
        if fits({**out, key: item}):
            out[key] = item
        elif isinstance(item, (str, list)):
            lo, hi = 0, len(item)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fits({**out, key: item[:mid]}):
                    lo = mid
                else:
                    hi = mid - 1
            if lo:
                out[key] = item[:lo]
    return _json(out)


def _run_summary(state, summary_data=None, *, full=False):
    directory = Path(state["artifact_dir"])
    path = directory / "progress.json"
    progress = read_json(path) if path.is_file() else {}
    if full:
        summary = directory / "summary.json"
        data = summary_data or (read_json(summary) if summary.is_file() else {})
        out = {**data, **state, "progress": progress}
    else:
        keys = (
            "run_id", "thread_id", "continued_from", "handed_off_from", "forked_from", "status", "activity",
            "revision", "enable_host_actions", "blind_review", "isolation_mode",
            "pending_actions", "backend", "model_provider", "backend_model", "reported_turn_model", "codex_requested",
            "requested_effort", "reported_turn_effort", "effort_confirmation", "provenance",
            "profile", "sandbox", "network", "trace", "read_only_dirs", "timeout_seconds",
            "timeout_source", "turn_pending", "active_turn_id", "last_turn_id", "inbox_window",
            "elapsed_seconds", "result_kind", "result_path", "checkpoint_path", "artifact_dir",
            "failure_reason", "next_action", "error", "context", "quota_applies", "quota_warning",
            "route_scope", "objective_id", "auto_reconciled", "auto_reconcile_error", "cleanup_status",
            "residual_count", "first_error_type", "git_snapshot_error", "snapshot_status", "verified_checks",
        )
        out = {k: state[k] for k in keys if k in state}
        out["usage"] = state.get("usage") or {}
        out["progress"] = {k: progress.get(k) for k in (
            "running", "stage", "commands_total", "commands_running", "commands_failed",
            "agents_active", "agents_completed", "agents_failed", "agents_peak", "remaining_seconds",
            "last_snapshot_at", "updated_at") if k in progress}
        files = state.get("delivery_files", state.get("changed_files", []))
        out["progress"]["changed_file_count"] = len(files)
        out["changed_files"] = files[:6]
        out["file_counts"] = {k: len(state.get(k, [])) for k in
                              ("observed_files", "workspace_delta_files", "delivery_files")}
        out["unresolved_commands"] = len(state.get("unresolved_commands") or [])
        quota = state.get("quota") or {}
        if quota:
            out["quota"] = {k: quota[k] for k in ("level", "primary_used_percent", "observed_at", "trend") if k in quota}
    out.update(kind="run", workspace=state.get("cwd"), is_git=state.get("is_git"))
    result = state.get("result_path")
    if result and Path(result).is_file():
        with Path(result).open(encoding="utf-8", errors="replace") as src:
            if full:
                out["result"] = src.read()
            else:
                out["result_excerpt"] = src.read(1800)
    else:
        out["result_path"] = None
    return out


def _run(args, ws):
    launch = resolve_codex(args.codex) if args.codex else None
    cancel = threading.Event()
    original = {}

    def warn(warning):
        if not args.quiet:
            print(f"[agy-codex quota {warning['level']}] {warning['message']}", file=sys.stderr, flush=True)

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            original[sig] = signal.signal(sig, lambda *_: cancel.set())
    try:
        state, summary = runtime.execute_run(
            ws, _read_prompt(args), resume=args.resume, handoff_from=args.handoff_from, read_only_dirs=args.ro_dir,
            codex={k: v for k, v in (("model", args.model), ("reasoning_effort", args.effort),
                                     ("model_provider", args.provider)) if v is not None},
            tier=args.tier, backend_override=args.backend, sandbox=args.sandbox, network=args.network,
            profile=args.profile, trace=args.trace, images=args.image, objective=args.objective,
            max_subagents=args.max_subagents, subagent_effort=args.subagent_effort,
            output_schema=read_json(args.schema) if args.schema else None, codex_cmd=launch, timeout=args.timeout,
            first_activity_timeout=args.first_activity_timeout, cancel=cancel, auto_reconcile=True,
            progress="quiet" if args.quiet else args.progress, stream=None if args.quiet else sys.stderr,
            on_quota_warning=warn,
        )
    finally:
        for sig, handler in original.items():
            signal.signal(sig, handler)
    return _run_summary(state, summary, full=args.json_full), state["status"] == "completed"


def _status(args, ws):
    state = load_run(ws, args.run) if args.run else latest_run(ws)
    if args.reconcile:
        if not state:
            raise WorkflowError("No saved Run to reconcile.")
        state = runtime.reconcile_run(ws, state["run_id"], codex_cmd=resolve_codex(args.codex) if args.codex else None)
    if state and state.get("verified_checks"):
        state["verified_checks"] = runtime.current_checks(ws, state)
    result = _run_summary(state, full=args.json_full) if state else None
    if args.run or args.reconcile:
        return result, not args.reconcile or state["status"] == "completed"
    recent = [{k: r.get(k) for k in ("run_id", "status", "activity", "started_at")}
              for r in list_runs(ws, limit=args.limit)]
    return {"workspace": str(ws.root_path), "is_git": ws.is_git, "state_directory": str(ws.state_dir),
            "latest_run": result, "recent_runs": recent}, True


def _resolve_inbox_target(ws, args):
    if args.run:
        return runtime.inbox_for(ws, load_run(ws, args.run))
    runs = list_runs(ws, limit=0)
    active = [r for r in runs if r.get("status") == "running"]
    if len(active) > 1:
        raise WorkflowError("Multiple active Runs. Specify the intended target with --run RUN_ID.")
    if active:
        return runtime.inbox_for(ws, active[0])
    if runs and args.operation == "status":
        return runtime.inbox_for(ws, runs[0])
    raise WorkflowError("No active Run in this workspace.")


def _inbox(args, ws):
    target = _resolve_inbox_target(ws, args)
    if args.operation == "status":
        return inbox.history(target)
    text = args.message if args.message is not None else args.text
    return inbox.publish(target, args.operation, text, images=args.image)


def _thread_command(args, ws, launcher):
    target = args.run or args.target or "last"
    if args.action == "consult" and args.run and args.target and not args.question:
        args.question = args.target
    if args.action == "consult":
        state = latest_run(ws) if target == "last" else next(
            (r for r in list_runs(ws, limit=0) if target in (r["run_id"], r.get("thread_id"))), None)
        thread_id = state.get("thread_id") if state else target
    else:
        resolved = runtime.resolve_resume(ws, target)
        state, thread_id = resolved.get("prior_run"), resolved["thread_id"]
    if not thread_id or thread_id == "last":
        raise WorkflowError("No saved source Thread.")
    state = state or {}
    with tempfile.TemporaryDirectory(prefix="agy-thread-") as temp, native.Client(
            ws.root_path, launcher, temp, timeout=args.timeout, requested=state.get("codex_requested")) as rpc:
        thread = rpc.call("thread/read", {"threadId": thread_id, "includeTurns": False}).get("thread") or {}
        if thread.get("id") != thread_id or not runtime.thread_cwd_matches_workspace(ws, thread.get("cwd")):
            raise WorkflowError("Source Thread was not found in this workspace.")
        routing.verify_provider(ws.state_dir, thread.get("modelProvider"))
        if args.action == "fork":
            reply = native.fork_thread(rpc, thread_id, last_turn_id=args.last_turn_id,
                                       before_turn_id=args.before_turn_id)
            fork_id = (reply.get("thread") or {}).get("id")
            if not fork_id or fork_id == thread_id:
                raise WorkflowError("App Server returned no distinct forked Thread ID.")
            return {**(reply if args.json_full else {}), "thread_id": fork_id, "source_thread_id": thread_id}
        def load_cold(action_label):
            nonlocal thread
            status = (thread.get("status") or {}).get("type")
            if status == "notLoaded":
                # A cold resume can execute native queue items, so require an empty queue first.
                queue = rpc.call("thread/queue/list", {"threadId": thread_id, "limit": 1})
                if queue.get("data") != [] or queue.get("nextCursor"):
                    raise WorkflowError(f"Cannot {action_label} a Thread with queued submissions.")
                loaded = rpc.call("thread/resume", {"threadId": thread_id, "excludeTurns": True,
                                                    "approvalPolicy": "never", "sandbox": "read-only"})
                thread = loaded["thread"]
                status = (thread.get("status") or {}).get("type")
            return status

        if args.action == "compact":
            status = load_cold("compact")
            if status != "idle" or thread.get("id") != thread_id:
                raise WorkflowError("Compaction requires an idle source Thread.")
            turn = native.compact_thread(rpc, thread_id)
            return {"thread_id": thread_id, "turn_id": turn["id"], "status": turn["status"]}
        if thread.get("ephemeral") or thread.get("parentThreadId"):
            raise WorkflowError("Consult requires a persisted root Thread.")
        question = args.prompt or args.question
        if not question:
            raise WorkflowError("Provide a question with --prompt or after the source Run ID.")
        load_cold("consult")
        turn_id = args.expected_turn_id or state.get("active_turn_id")
        if not turn_id:
            # A later resume or compact may have advanced the shared Thread.
            page = rpc.call("thread/turns/list", {"threadId": thread_id, "sortDirection": "desc", "limit": 1})
            turn_id = next((item.get("id") for item in page.get("data", [])), None)
        return native.sample_thread(rpc, thread_id, turn_id, question, effort=args.effort, model=args.model,
                                    allow_in_progress_turn=args.allow_in_progress_turn)


def _review(args, ws, launcher):
    source = None
    if args.run:
        source = latest_run(ws) if args.run == "last" else load_run(ws, args.run)
        if not source:
            raise WorkflowError("No saved Run to review.")
        runtime._ensure_reconcilable_chain([source])
    requirement = args.requirement
    if args.requirement_file:
        requirement = Path(args.requirement_file).read_text(encoding="utf-8-sig")
    elif not requirement and source:
        requirement = runtime._origin_prompt(Path(source["artifact_dir"]))
    if not requirement:
        raise WorkflowError("Supply --run, --requirement or --requirement-file for review.")
    before = runtime.snapshot(ws)
    packet = runtime.review_packet(ws, before, source or {}, requirement,
                                  Path(args.diff).read_text(encoding="utf-8-sig") if args.diff else None,
                                  Path(args.test_evidence).read_text(encoding="utf-8-sig") if args.test_evidence else None)
    directory = ws.state_dir / "reviews" / runtime.make_run_id()
    with native.Client(ws.root_path, launcher, directory, timeout=args.timeout, trace="minimal") as rpc:
        review = native.run_isolated_review(rpc, ws.root_path, packet, model=args.model, effort=args.effort,
                                             verify_provider=lambda p: routing.verify_provider(ws.state_dir, p))
    after = runtime.snapshot(ws)
    # A finished review is not an automatic acceptance of the changes.
    check = evidence.record_check("review-" + directory.name, "reviewed", before, after)
    check["review_path"] = str(directory / "review.json")
    review.update(check=check, source_run_id=args.run and source["run_id"])
    atomic_json(directory / "review.json", review)
    if source:
        runtime.append_check(ws, source["run_id"], check)
    return review


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", "--repo", dest="top_cwd")
    parser.add_argument("--codex", dest="top_codex")
    parser.add_argument("--data-dir", type=Path, help="Plugin state directory")
    commands = parser.add_subparsers(dest="action", required=True)

    def command(name, help_text):
        p = commands.add_parser(name, help=help_text)
        p.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS, help="Plugin state directory")
        p.add_argument("--cwd", "--repo")
        p.add_argument("--worktree", help="Target a host-prepared Git worktree root")
        p.add_argument("--codex", help="Explicit Codex launcher path")
        p.add_argument("--json", action="store_true", help="Compact JSON, at most 4 KiB")
        p.add_argument("--json-full", action="store_true", help="Unabridged JSON")
        return p

    run = command("run", "Start, resume or hand off a task")
    run.add_argument("prompt", nargs="?")
    run.add_argument("--prompt", dest="prompt_text")
    run.add_argument("--prompt-file")
    run.add_argument("--resume", metavar="RUN_OR_THREAD")
    run.add_argument("--handoff-from", metavar="RUN_ID")
    run.add_argument("--provider")
    run.add_argument("--tier")
    run.add_argument("--profile", choices=config.PROFILES)
    permissions = run.add_mutually_exclusive_group()
    permissions.add_argument("--sandbox", choices=runtime.SANDBOX_MODES)
    permissions.add_argument("--read-only", dest="sandbox", action="store_const", const="read-only")
    run.add_argument("--network", choices=config.NETWORK_MODES)
    run.add_argument("--trace", choices=config.TRACE_MODES)
    run.add_argument("--image", metavar="PATH", action="append", default=[])
    run.add_argument("--objective", metavar="ID")
    run.add_argument("--subagent-effort")
    run.add_argument("--max-subagents", type=int)
    run.add_argument("--ro-dir", metavar="DIR", action="append", default=[])
    run.add_argument("--schema", help="Output JSON Schema file")
    run.add_argument("--backend", choices=("auto", "app-server", "exec"))
    run.add_argument("--timeout", type=int)
    run.add_argument("--first-activity-timeout", type=float, default=runtime.FIRST_ACTIVITY_TIMEOUT)
    run.add_argument("--progress", choices=("stages", "detailed", "quiet"), default="stages")
    run.add_argument("--quiet", action="store_true")

    status = command("status", "Read saved status and optionally reconcile an unfinished turn")
    status.add_argument("--run")
    status.add_argument("--limit", type=int, default=10)
    status.add_argument("--reconcile", action="store_true")
    wait = commands.add_parser("wait", help="Observe a Run until a Host Action or terminal outcome")
    wait.add_argument("run_id")
    wait.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS, help="Same plugin data directory as the MCP server")
    wait.add_argument("--cwd")
    wait.add_argument("--after", type=int, default=0)
    wait.add_argument("--notify-on", default="escalation,done")
    wait.add_argument("--timeout", type=float)
    wait.add_argument("--json", action="store_true", help="Compact JSON (the default)")
    mail = command("inbox", "Send an instruction or read delivery acknowledgements")
    mail.add_argument("operation", choices=("queue", "steer", "interrupt", "status"))
    mail.add_argument("text", nargs="?", default="")
    mail.add_argument("--message", "--text", dest="message")
    mail.add_argument("--run")
    mail.add_argument("--image", metavar="PATH", action="append", default=[])

    fork = command("fork", "Fork a persisted Thread at a selected boundary")
    boundary = fork.add_mutually_exclusive_group()
    boundary.add_argument("--last-turn-id")
    boundary.add_argument("--before-turn-id")
    compact = command("compact", "Wait for native context compaction")
    consult = command("consult", "Sample a persisted root Thread without appending a Turn")
    for p in (fork, compact, consult):
        p.add_argument("target", nargs="?", help="Run ID, Thread ID or last")
        p.add_argument("--run")
        p.add_argument("--timeout", type=int, default=300)
    consult.add_argument("question", nargs="?")
    consult.add_argument("--prompt")
    consult.add_argument("--expected-turn-id", "--turn-id")
    consult.add_argument("--allow-in-progress-turn", action="store_true")

    review = command("review", "Review frozen evidence in a fresh isolated thread")
    review.add_argument("--run")
    requirement = review.add_mutually_exclusive_group()
    requirement.add_argument("--requirement")
    requirement.add_argument("--requirement-file")
    review.add_argument("--diff", metavar="FILE")
    review.add_argument("--test-evidence", metavar="FILE")
    review.add_argument("--timeout", type=int, default=1800)
    for p in (run, review, consult):
        p.add_argument("--model")
        p.add_argument("--effort", "--reasoning-effort")

    models = command("models", "Discover native models and quota")
    models.add_argument("--refresh", action="store_true")
    doctor = command("doctor", "Check the environment without starting a model Turn")
    doctor.add_argument("--require-git", action="store_true")
    doctor.add_argument("--sandbox", action="store_true", help="Probe tools with native command/exec")
    doctor.add_argument("--sandbox-mode", choices=runtime.SANDBOX_MODES, default="read-only")
    doctor.add_argument("--network", choices=config.NETWORK_MODES, default="restricted")
    doctor.add_argument("--profile", help="Comma-separated python,node,rust,hardware")
    doctor.add_argument("--clean-temp", action="store_true", help="Clean only confirmed inactive old scratch directories")
    return parser


def _dispatch(args):
    cwd = args.cwd or args.top_cwd or "."
    args.codex = args.codex or args.top_codex
    if args.action == "doctor":
        from doctor import doctor
        target = resolve_workspace(cwd, worktree=args.worktree).root_path if args.worktree else cwd
        report = doctor(target, resolve_codex(args.codex) if args.codex else None, require_git=args.require_git,
                        check_windows_sandbox=True, sandbox=args.sandbox, profile=args.profile,
                        sandbox_mode=args.sandbox_mode, network=args.network, clean_temp=args.clean_temp)
        return report, report["static_checks_passed"]
    if args.action == "status" and args.run and not (args.cwd or args.top_cwd or args.worktree):
        index = plugin_state_root() / "run-index.json"
        if index.is_file():
            entries = read_json(index)
            if not isinstance(entries, dict):
                raise WorkflowError("Invalid Run index.")
            if args.run in entries:
                entry = entries[args.run]
                if not isinstance(entry, dict) or not isinstance(entry.get("workspace"), str) or not entry["workspace"]:
                    raise WorkflowError("Invalid Run workspace locator.")
                cwd = entry["workspace"]
    ws = resolve_workspace(cwd, worktree=args.worktree)
    if args.action == "run":
        return _run(args, ws)
    if args.action == "status":
        return _status(args, ws)
    if args.action == "inbox":
        return _inbox(args, ws), True
    launcher = resolve_codex(args.codex)
    if args.action == "models":
        return routing.probe(ws, codex_cmd=launcher, refresh=args.refresh), True
    if args.action == "review":
        return _review(args, ws, launcher), True
    return _thread_command(args, ws, launcher), True


def _wait(args):
    from bridge import manager
    try:
        result = manager.wait(args.run_id, args.after, [s.strip() for s in args.notify_on.split(",")],
                              args.timeout, cwd=args.cwd or args.top_cwd, data_dir=args.data_dir)
        code = 3 if result["event"] == "timeout" else 0
    except (ValueError, WorkflowError, OSError) as exc:
        result = {"event": "error", "error": str(exc), "run_id": args.run_id}
        code = 3 if isinstance(exc, OSError) else 2
    if result.get("requests") and len(_json(result).encode()) > 4094:
        # Preserve the IDs of the entire batch before including any long arguments.
        result.update(truncated=True, pending_actions=len(result["requests"]))
        result["requests"] = [{k: row[k] for k in ("request_id", "name")} for row in result["requests"]]
    print(compact_json(result))
    return code


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = _parser().parse_args(argv)
    previous = os.environ.get("AGY_CODEX_STATE_DIR")
    try:
        if args.data_dir:
            os.environ["AGY_CODEX_STATE_DIR"] = str(args.data_dir.expanduser().resolve())
        if args.action == "wait":
            return _wait(args)
        data, ok = _dispatch(args)
    except (WorkflowError, OSError, ValueError, subprocess.SubprocessError) as exc:
        if not (args.json or args.json_full):
            print(str(exc), file=sys.stderr)
            return 2
        data, ok = {"status": "ERROR", "error": str(exc)}, False
    finally:
        if args.data_dir:
            if previous is None:
                os.environ.pop("AGY_CODEX_STATE_DIR", None)
            else:
                os.environ["AGY_CODEX_STATE_DIR"] = previous
    if args.json_full:
        print(_json(data))
    elif args.json:
        print(compact_json(data))
    elif args.action == "run":
        print(f"Run {data['run_id']} ({data['status']}) | Thread {data['thread_id']} | {data['elapsed_seconds']}s")
        for key in ("result_path", "error", "result_excerpt"):
            if data.get(key):
                print(data[key])
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
