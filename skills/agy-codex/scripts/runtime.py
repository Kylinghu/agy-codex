#!/usr/bin/env python3
"""One Run owner, one process tree and a durable record of the observed outcome."""
from __future__ import annotations

import json
import hashlib
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time
import uuid

from common import (
    FIRST_ACTIVITY_TIMEOUT, VERSION, Interrupted, ProviderStalled, WorkflowError, atomic_json, now, read_json,
)
import config
from config import SANDBOX_MODES, default_timeout_for, validate_sandbox
import evidence
import inbox
from platform_windows import (
    _lock_is_free, current_codex_home, isolated_temp_dir, isolated_temp_env,
    pid_alive, plugin_state_root, resolve_codex, resolve_codex_info, run_process,
    worktree_lock,
)
import routing
from workspace import (
    Workspace, _mutex_base, _persist_workspace_meta, acquire_writer_lease,
    git, resolve_read_only_dirs, resolve_workspace, snapshot,
    thread_cwd_matches_workspace,
)


class EventSummary:
    def __init__(self):
        self.data = {"session_id": None, "completed": False, "failed": False,
                     "invalid_lines": 0, "errors": [], "usage": {}}

    def feed(self, raw):
        try:
            event = raw if isinstance(raw, dict) else json.loads(raw)
            if not isinstance(event, dict):
                raise ValueError("event must be an object")
        except (ValueError, UnicodeError):
            self.data["invalid_lines"] += 1
            return None
        kind = event.get("type")
        if kind == "thread.started":
            session = event.get("thread_id")
            if not isinstance(session, str) or not session:
                self.data["invalid_lines"] += 1
            elif self.data["session_id"] and self.data["session_id"] != session:
                self.data["failed"] = True
                self.data["errors"].append("Multiple session IDs in one invocation")
            else:
                self.data["session_id"] = session
        elif kind == "turn.completed":
            self.data["completed"] = True
            self.data["usage"] = event.get("usage", {})
        elif kind in {"turn.failed", "error"}:
            if kind == "turn.failed":
                self.data["failed"] = True
            self.data["errors"].append(str(event.get("error", event.get("message", event)))[:1200])
            if kind == "turn.failed":
                self.data["terminal_error"] = event.get("error", event.get("message"))
        return event


def classify_failure(state, terminal_error=None, exc=None):
    error = terminal_error if terminal_error is not None else str(exc or "")
    raw = error if isinstance(error, dict) else {"message": str(error)}
    message = str(raw.get("message") or error or "Codex execution failed")[:1200]
    text = (str(raw) + " " + str(exc or "")).lower().replace("_", "").replace(" ", "")
    if "contextwindowexceeded" in text or "contextlength" in text or "maximumcontext" in text:
        reason = "context_window_exceeded"
    elif "usagelimitexceeded" in text or "ratelimit" in text or "quotaexceeded" in text:
        reason = "usage_limit_exceeded"
    elif isinstance(exc, ProviderStalled):
        reason = "provider_stalled"
    elif "timeout" in text or "timedout" in text:
        reason = "timeout"
    elif ("startup" in text or "toolexecutionunavailable" in text
          or type(exc).__name__ == "StartupUnavailable" or isinstance(exc, FileNotFoundError)):
        reason = "tool_execution_unavailable"
    elif isinstance(exc, (Interrupted, KeyboardInterrupt)):
        reason = "interrupted"
    elif "missingfinal" in text:
        reason = "missing_final_answer"
    else:
        reason = "turn_failed"
    action = {"context_window_exceeded": "handoff", "usage_limit_exceeded": "change_route_or_wait",
              "provider_stalled": "retry_or_handoff", "timeout": "inspect_progress",
              "tool_execution_unavailable": "check_launcher"}.get(reason, "inspect_error")
    if state.get("turn_pending") or state.get("status") == "unknown":
        action = "reconcile"
    return {"failure_reason": reason, "next_action": action,
            "backend_error": {k: v for k, v in raw.items() if k in ("message", "codexErrorInfo", "code")}, "error": message}


def _valid_run_id(run_id):
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", run_id):
        raise WorkflowError("Run ID must contain only letters, digits, underscore, hyphen (1-64 characters).")
    return run_id


def run_dir_for(ws, run_id):
    return ws.state_dir / "runs" / _valid_run_id(run_id)


def load_run(ws, run_id):
    return read_json(run_dir_for(ws, run_id) / "run.json")


def save_run(ws, state, event=None, *, before_publish=None):
    state["updated_at"] = now()
    state["revision"] = state.get("revision", 0) + 1
    if event:
        state.setdefault("event_revisions", {})[event] = state["revision"]
    directory = run_dir_for(ws, state["run_id"])
    if before_publish:
        before_publish()
    atomic_json(directory / "run.json", state)
    if event:
        with (directory / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "at": now(), "event": event, "revision": state["revision"], "status": state.get("status"),
                "thread_id": state.get("thread_id"), "turn_id": state.get("active_turn_id"),
            }, ensure_ascii=False) + "\n")
            f.flush(); os.fsync(f.fileno())


def list_runs(ws, limit=20):
    runs_root = ws.state_dir / "runs"
    if not runs_root.is_dir():
        return []
    items = []
    for path in runs_root.glob("*/run.json"):
        try:
            data = read_json(path)
        except (OSError, ValueError):
            continue
        items.append(data)
    items.sort(key=lambda r: (r.get("started_ns", 0), r.get("started_at", ""), r.get("run_id", "")), reverse=True)
    return items[:limit] if limit else items


def latest_run(ws):
    ptr = ws.state_dir / "latest-run.json"
    if ptr.is_file():
        rid = read_json(ptr).get("run_id")
        if rid and (run_dir_for(ws, rid) / "run.json").is_file():
            return load_run(ws, rid)
    items = list_runs(ws, limit=1)
    return items[0] if items else None


def _ensure_reconcilable_chain(runs_for_thread):
    for r in runs_for_thread:
        if r.get("turn_pending") or r.get("status") in {"running", "unknown"}:
            raise WorkflowError(
                f"Run {r['run_id']} on this Thread is {r.get('status')} (turn_pending={bool(r.get('turn_pending'))}). "
                "Reconcile or finish it before starting another follow-up Run."
            )


def resolve_resume(ws, resume_spec, *, requested_provider=None):
    """Resolve --resume <RUN_ID|THREAD_ID|last> with lineage and provenance checks."""
    if resume_spec is None:
        return {"thread_id": None, "continued_from": None, "prior_provider": None, "external": False}
    if not isinstance(resume_spec, str) or not resume_spec.strip():
        raise WorkflowError("Resume target must be a nonempty Run ID, Thread ID, or 'last'.")
    target = resume_spec.strip()
    all_runs = list_runs(ws, limit=0)
    host = socket.gethostname()
    codex_home = current_codex_home()

    def _validate_run(run):
        if run.get("host") and run["host"] != host:
            raise WorkflowError(f"Run {run['run_id']} belongs to a different host ({run['host']}).")
        if run.get("codex_home") and run["codex_home"] != codex_home:
            raise WorkflowError(f"Run {run['run_id']} used a different CODEX_HOME; cannot safely resume.")
        if not run.get("thread_id"):
            raise WorkflowError(f"Run {run['run_id']} has no recorded native Thread ID to resume.")
        same_thread = [r for r in all_runs if r.get("thread_id") == run["thread_id"]]
        _ensure_reconcilable_chain(same_thread)
        # A failed startup may contain requested overrides that never reached a Turn.
        latest = next((r for r in same_thread if r.get("turn_accepted", True)), None)
        if not latest:
            raise WorkflowError("No accepted Turn on this Thread. Start a new Run or use --handoff-from.")
        prior_provider = latest.get("model_provider")
        if prior_provider and requested_provider not in (None, prior_provider):
            raise WorkflowError("Cannot change provider inside an existing Session.")
        return {"thread_id": run["thread_id"], "continued_from": run["run_id"],
                "prior_provider": prior_provider, "prior_run": latest, "external": False}

    if target == "last":
        if not all_runs:
            raise WorkflowError("No saved Run exists in this workspace to resume.")
        newest = all_runs[0]
        if newest.get("turn_pending") or newest.get("status") in {"running", "unknown"}:
            raise WorkflowError(
                f"Latest Run {newest['run_id']} is {newest.get('status')} (turn_pending={bool(newest.get('turn_pending'))}). "
                "Cannot skip an unreconciled Run; reconcile it first."
            )
        return _validate_run(newest)

    by_id = next((r for r in all_runs if r.get("run_id") == target), None)
    if by_id is not None:
        return _validate_run(by_id)

    # Otherwise treat as native Thread ID; if owned locally, enforce full lineage checks.
    by_thread = [r for r in all_runs if r.get("thread_id") == target]
    if by_thread:
        return _validate_run(by_thread[0])

    # External native Thread ID: App Server must verify original cwd, idle status, and provider allowlist.
    return {"thread_id": target, "continued_from": None, "prior_provider": requested_provider, "external": True}


def summarize_changed_files(files, *, max_chars=1200):
    """Keep small lists readable and summarize large directories within a fixed budget."""
    from collections import Counter
    clean = list(dict.fromkeys(str(p).replace("\\", "/") for p in files if isinstance(p, str) and p))
    rendered = ", ".join(clean)
    if len(rendered) <= max_chars:
        return rendered
    counts = Counter(p.rsplit("/", 1)[0] if "/" in p else "." for p in clean)
    parts = [f"{directory}/ ({count} files)" for directory, count in counts.most_common()]
    suffix = " … see summary.json for full list"
    result = ""
    for part in parts:
        addition = (", " if result else "") + part
        if len(result) + len(addition) + len(suffix) > max_chars:
            break
        result += addition
    return result + suffix


def build_handoff_context(ws, handoff_spec):
    """Carry task facts into an independent thread, without blindly resubmitting work."""
    if not isinstance(handoff_spec, str) or not handoff_spec.strip():
        raise WorkflowError("--handoff-from must be a nonempty Run ID or 'last'.")
    target = handoff_spec.strip()
    runs = list_runs(ws, limit=0)
    source = next((r for r in runs if target == "last" or r["run_id"] == target), None)
    if not source:
        raise WorkflowError(f"Saved Run not found in this workspace for handoff: {target}")
    _ensure_reconcilable_chain([r for r in runs if r is source or
                                (source.get("thread_id") and r.get("thread_id") == source["thread_id"])])
    art = Path(source["artifact_dir"])
    checkpoint = read_json(art / "checkpoint.json") if (art / "checkpoint.json").is_file() else {}
    lines = [f"[HANDOFF CONTEXT FROM {source['run_id']} (fresh Thread)]",
             f"- Prior status: {source.get('status')} | model: {source.get('backend_model')}"]
    if source.get("error"):
        lines.append(f"- Prior error/stop reason: {source['error']}")
    prompt = _origin_prompt(art)
    if prompt:
        lines.append(f"- Prior objective excerpt:\n{prompt[:1500]}")
    delta = checkpoint.get("workspace_delta_files", source.get("workspace_delta_files", source.get("changed_files")))
    if delta:
        lines.append("- Recorded changed files: " + summarize_changed_files(delta))
    if checkpoint.get("verified_checks"):
        checkpoint["verified_checks"] = current_checks(ws, checkpoint)
    if checkpoint.get("snapshot_status") in ("unavailable", "partial"):
        lines.append("- Latest workspace snapshot incomplete. Recheck all file changes.")
    for key in ("last_failed_command", "unresolved_commands", "verified_checks", "host_results"):
        if checkpoint.get(key):
            lines.append(f"- {key}: " + json.dumps(checkpoint[key], ensure_ascii=False)[:8192])
    journal = art / "host-actions.json"
    if journal.is_file():
        # Late replies live in the journal, not the already sealed checkpoint.
        archived = []
        for row in reversed(read_json(journal).get("requests", [])):
            if (row.get("status") == "fulfilled" and row.get("delivery") == "archived"
                    and not row.get("delivery_turn_id") and not row.get("consumed_at")):
                archived.append({key: row[key] for key in ("request_id", "name", "thread_id", "turn_id",
                                 "updated_at", "result", "evidence", "images") if key in row})
        if archived:
            lines.append("- Late Host Action evidence (read-only archive, verify before use, no new authorization):")
            lines.append(json.dumps(archived, ensure_ascii=False)[:8192])
    if checkpoint:
        lines.append(f"- Checkpoint: {art / 'checkpoint.json'}")
    if (art / "last-message.md").is_file():
        tail = (art / "last-message.md").read_text(encoding="utf-8", errors="replace")[-2000:]
        lines.append(f"- Prior worker message ({source.get('result_kind', 'unknown')}):\n{tail}")
    lines.append("[END HANDOFF CONTEXT. Verify current files before continuing.]\n")
    return source, "\n".join(lines)


def _origin_prompt(directory):
    for name in ("origin-task-prompt.txt", "task-prompt.txt", "prompt.txt"):
        if (directory / name).is_file():
            return (directory / name).read_text(encoding="utf-8")
    return ""


def current_checks(ws, record, current=None):
    """Re-assess persisted results for each consumer without rewriting history."""
    checks = record.get("verified_checks") or []
    if checks and current is None:
        try:
            current = snapshot(ws)
        except (WorkflowError, OSError, subprocess.SubprocessError):
            current = None
    return [dict(check, validity=evidence.freshness(check, current)) for check in checks]


def make_run_id():
    return f"RUN-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:6]}"


def inbox_for(ws, state, save=None):
    rid = state["run_id"]
    return inbox.InboxTarget(Path(state["inbox_dir"]), rid, lambda: load_run(ws, rid),
                             save or (lambda st, event=None: save_run(ws, st, event)))


def _write_summary(state, summary, progress):
    directory = Path(state["artifact_dir"])
    # An explicit kill can race the backend's final snapshot.
    if progress.get("result_status") != state["status"]:
        progress = terminal_progress(state)
    if state["status"] == "completed":
        for key in ("failure_reason", "next_action", "backend_error", "error", "runtime_error", "terminal_error"):
            summary.pop(key, None)
    summary.update(state)
    summary.update(session_id=state["thread_id"], completed=state["status"] == "completed",
                   failed=state["status"] == "failed")
    atomic_json(directory / "summary.json", summary)
    evidence.write_checkpoint(directory, state, progress)
    return summary


def record_reconciliation(state, active, status):
    """A resolved failure is history, never the current successful result."""
    state.setdefault("reconcile_history", []).append({
        "at": now(), "turn_id": active, "previous_status": state.get("status"),
        "failure_reason": state.get("failure_reason"), "error": state.get("error"),
        "next_action": state.get("next_action"), "outcome": status,
    })
    state.update(turn_pending=False, turn_accepted=True, last_turn_id=active, last_turn_status=status,
                 active_turn_id=None, status=status, child_pid=None)
    if status == "completed":
        for key in ("failure_reason", "next_action", "backend_error", "error", "auto_reconcile_error"):
            state.pop(key, None)


def _resolve_turn(ws, state, codex_cmd, timeout, cancel):
    """Verify identity and consult native history without publishing an intermediate cursor."""
    from backends import codex_app_server
    directory = run_dir_for(ws, state["run_id"])
    if (directory != Path(state["artifact_dir"]) or state.get("workspace_key") != ws.workspace_key
            or Path(state["cwd"]) != ws.root_path or Path(state["inbox_dir"]) != directory / "inbox"):
        raise WorkflowError("Recovery requires the original Run workspace.")
    if state.get("host") and state["host"] != socket.gethostname():
        raise WorkflowError("Recovery requires the original host to verify the worker process.")
    if state.get("codex_home") and state["codex_home"] != current_codex_home():
        raise WorkflowError("Recovery requires the original CODEX_HOME to reconcile the saved Thread.")
    if ((state.get("status") == "running" and pid_alive(state.get("owner_pid")))
            or pid_alive(state.get("child_pid"), process_group=os.name != "nt")):
        raise WorkflowError("The saved worker/process group is still alive. No replacement was started.")
    target = inbox_for(ws, state, save=lambda *_: None)
    if state.get("turn_pending"):
        codex_app_server.reconcile_run(ws, state, directory, target, codex_cmd=codex_cmd,
                                       timeout=timeout, cancel=cancel)
    elif state.get("last_turn_status") in ("completed", "failed", "interrupted"):
        if state["last_turn_status"] == "completed" and (state.get("result_kind") != "final"
                                                        or not (directory / "last-message.md").is_file()):
            raise WorkflowError("Saved completed Turn has no verified final answer.")
        record_reconciliation(state, state.get("last_turn_id"), state["last_turn_status"])
    else:
        raise WorkflowError("No terminal turn evidence is available.")
    if state.get("inbox_window"):
        inbox.recover_window(target, state)


def terminal_progress(state):
    """Seal a crashed owner's last projection without discarding open commands."""
    directory = Path(state["artifact_dir"])
    progress_path = directory / "progress.json"
    progress = read_json(progress_path) if progress_path.exists() else dict(state.get("swarm") or {})
    status = state["status"]
    unresolved = list(progress.get("unresolved_commands") or state.get("unresolved_commands") or [])
    unresolved.extend(cmd for cmd in progress.get("active_commands", []) if cmd not in unresolved)
    progress.setdefault("primary_thread", {})["commands_running"] = 0
    for agent in progress.get("agents", []):
        agent["commands_running"] = 0
        if agent.get("status") in ("active", "running", "pendingInit", "inProgress"):
            agent["status"] = "interrupted" if status == "interrupted" else "unknown"
    progress.update(running=False, commands_running=0, active_commands=[], unresolved_commands=unresolved,
                    agents_active=0, stage=status, result_status=status, updated_at=now())
    state.update(activity="idle", pending_actions=0, async_host_actions=0, swarm=_swarm(progress),
                 spawn_efforts=progress.get("spawn_efforts", state.get("spawn_efforts", {})),
                 unresolved_commands=unresolved)
    atomic_json(progress_path, progress)
    return progress


def publish_terminal(ws, state, event):
    directory = Path(state["artifact_dir"])
    progress = terminal_progress(state)
    summary_path = directory / "summary.json"
    summary = read_json(summary_path) if summary_path.exists() else {}
    if state["status"] == "completed":
        summary.update(exit_code=0, invalid_lines=0)
    save_run(ws, state, event, before_publish=lambda: _write_summary(state, summary, progress))


def reconcile_run(ws, run_id, *, codex_cmd=None, timeout=30, cancel=None, on_state_sync=None):
    """Read-only reconciliation of a submitted turn. This never starts a new turn."""
    from backends.usage import observed
    directory = run_dir_for(ws, run_id)
    if not (directory / "run.json").is_file():
        raise WorkflowError("Missing original Run record.")
    with worktree_lock(directory / "evidence.lock", wait_seconds=5):
        state = load_run(ws, run_id)
        if state.get("run_id") != run_id:
            raise WorkflowError("Run identity mismatch.")
        if not state.get("turn_pending") and state.get("status") not in ("running", "unknown"):
            return state
        _resolve_turn(ws, state, codex_cmd, timeout, cancel)
        state.update(ended_at=state.get("ended_at") or now(),
                     usage=observed(directory) or state.get("usage") or {}, child_pid=None)
        publish_terminal(ws, state, "run_reconciled")
    if on_state_sync:
        on_state_sync(state, "run_reconciled")
    return state


def amend_evidence(ws, state, event, **fields):
    """Amend a sealed Run under evidence.lock without rebuilding its original projection."""
    state.update(fields)
    directory = run_dir_for(ws, state["run_id"])

    def prepare():
        for name in ("summary.json", "checkpoint.json"):
            path = directory / name
            if path.is_file():
                record = read_json(path)
                record.update(fields, revision=state["revision"], event_revisions=state["event_revisions"])
                atomic_json(path, record)

    save_run(ws, state, event, before_publish=prepare)


def append_check(ws, run_id, check):
    """Attach a completed independent check without changing the worker's outcome."""
    directory = run_dir_for(ws, run_id)
    with worktree_lock(directory / "evidence.lock", wait_seconds=5):
        state = load_run(ws, run_id)
        _ensure_reconcilable_chain([state])
        amend_evidence(ws, state, "check_recorded", verified_checks=[*state.get("verified_checks", []), check])


def _usage_baselines(prior):
    if prior and prior.get("artifact_dir"):
        try:
            saved = read_json(Path(prior["artifact_dir"]) / "round-usage.json")
            latest = saved.get("latest") or {}
            if "input_tokens" in latest:  # Pre-v1 single-thread observation.
                return {prior["thread_id"]: latest}
            return {**saved.get("baselines", {}), **latest}
        except (OSError, ValueError):
            pass
    return {}


def execute_run(
    ws, prompt, *, run_id=None, resume=None, handoff_from=None, read_only_dirs=(),
    codex=None, tier=None, backend_override=None, sandbox=None, network=None, profile=None,
    trace=None, images=(), objective=None, max_subagents=None, subagent_effort=None,
    output_schema=None, codex_cmd=None, timeout=None, first_activity_timeout=FIRST_ACTIVITY_TIMEOUT,
    cancel=None, progress="stages", stream=None, on_quota_warning=None, on_event=None,
    on_state_sync=None, on_request=None, dynamic_tools=(), on_client=None,
    auto_reconcile=False, isolate_temp=None, state_writer=None, deferred_actions=None,
    fork_from=None, blind_review=False, review_of=None, review_diff=None,
):
    """Own a Run. on_client receives the live client, then None at teardown.

    Dynamic tools are declared at thread creation. A resume uses the persisted
    declaration. on_request receives reverse RPCs on independent callback threads.
    """
    from backends import codex_app_server, codex_exec
    from progress import Activity

    if not math.isfinite(first_activity_timeout) or first_activity_timeout < 0:
        raise WorkflowError("--first-activity-timeout must be nonnegative (0 disables it).")
    if not isinstance(prompt, str) or (not prompt.strip() and not images):
        raise WorkflowError("Provide a nonempty prompt or an image.")
    if sum(v is not None for v in (resume, handoff_from, fork_from)) + bool(blind_review) > 1:
        raise WorkflowError("Cannot combine --resume, --handoff-from, fork or blind review.")
    if blind_review:
        if images or dynamic_tools:
            raise WorkflowError("A blind review accepts only the frozen evidence packet.")
        sandbox = "read-only"
    cancel = cancel or threading.Event()
    cfg = config.load(ws.state_dir)
    policy = routing.policy(ws.state_dir)
    tier_settings = routing.select(ws.state_dir, tier)
    explicit_provider = (codex or {}).get("model_provider") or (tier_settings.get("model_provider") if tier else None)
    backend = backend_override or cfg.get("backend", "auto")
    if backend not in ("auto", "app-server", "exec"):
        raise WorkflowError("backend must be auto, app-server, or exec.")
    requires_server = bool(on_request or dynamic_tools or on_client or blind_review or fork_from)
    if backend == "exec" and requires_server:
        raise WorkflowError("Live RPC callbacks and dynamic tools require App Server.")
    resolved = resolve_resume(ws, fork_from if fork_from is not None else resume, requested_provider=explicit_provider)
    external = resolved["external"]
    prior = resolved.get("prior_run")
    fork_turn = None
    if fork_from and not external and fork_from in ("last", resolved["continued_from"]):
        # Fork a Run at its own boundary, even after later resumes of this Thread.
        prior = load_run(ws, resolved["continued_from"])
        fork_turn = prior.get("last_turn_id")
        if not fork_turn or not prior.get("turn_accepted", True):
            raise WorkflowError("Fork source has no confirmed Turn boundary.")
    if dynamic_tools and prior and not prior.get("host_tools_declared", prior.get("enable_host_actions")):
        raise WorkflowError("This Thread did not declare Host Actions. Use handoff_from to enable them.")
    if external and backend == "exec":
        raise WorkflowError("Cannot safely resume an unregistered external Thread ID via exec backend.")
    settings = config.resolve_execution(
        codex=codex, prior={} if external else prior, profile=profile, tier=tier,
        tier_settings=tier_settings, default_tier=policy["default_tier"],
        configured=cfg["codex"], configured_sandbox=cfg.get("sandbox"),
        configured_network=cfg.get("network"), sandbox=sandbox, network=network,
        timeout=timeout, trace=trace, max_subagents=max_subagents, subagent_effort=subagent_effort,
    )
    requested = settings["codex_requested"]
    sandbox = settings["sandbox"]
    timeout = settings["timeout_seconds"]
    if resolved["prior_provider"]:
        requested["model_provider"] = resolved["prior_provider"]
    if requested.get("model_provider") or (backend == "exec" and policy["allowed_providers"]):
        routing.verify_provider(ws.state_dir, requested.get("model_provider"))

    task_prompt = origin = prompt
    if prior and prior.get("artifact_dir"):
        original = _origin_prompt(Path(prior["artifact_dir"]))
        if original:
            origin = original if prompt == original else original + "\n\n[Follow-up]\n" + prompt
    if prior and prior.get("host_results"):
        prompt += "\n[Deferred Host Action evidence. Verify before using.]\n" + json.dumps(
            prior["host_results"], ensure_ascii=False)
    source = None
    if handoff_from is not None:
        source, header = build_handoff_context(ws, handoff_from)
        origin = _origin_prompt(Path(source["artifact_dir"])) or task_prompt
        prompt = header + "\n" + prompt
    inherited = (prior or source or {}).get("read_only_dirs") or []
    new_dirs = resolve_read_only_dirs(ws, read_only_dirs if prior else [*inherited, *read_only_dirs])
    directories = list(dict.fromkeys([*inherited, *new_dirs]))
    if new_dirs:
        prompt += ("\n\n[Authorized read-only reference directories]\n"
                   "Use these paths for reference only. Do not create, edit, or delete files there.\n"
                   + "\n".join(f"- {path}" for path in new_dirs))
    prior_scope = (prior or {}).get("route_scope")
    if prior and not prior_scope:
        prior_scope = routing.route_scope(prior.get("model_provider"), prior.get("backend_model"))
    resuming_account = prior_scope == "account" or bool((prior or {}).get("resuming_account_thread"))
    if prior and prior.get("failure_reason") == "context_window_exceeded" and stream:
        print("Previous context limit exceeded. Consider compact or --handoff-from.", file=stream)
    refs = evidence.image_refs(images, ws.cwd)
    oid = evidence.objective_id(objective)
    launcher = codex_cmd or resolve_codex()
    run_id = _valid_run_id(run_id) if run_id else make_run_id()
    directory = run_dir_for(ws, run_id)
    projector = Activity(directory / "progress.json", run_id, stream=stream, mode=progress, timeout=timeout)
    state = {
        "schema_version": 2, "run_id": run_id, "owner_pid": os.getpid(),
        "thread_id": None if external or fork_from else resolved["thread_id"],
        "requested_external_thread_id": resolved["thread_id"] if external else None,
        "continued_from": resolved["continued_from"], "handed_off_from": source["run_id"] if source else None,
        "workspace_key": ws.workspace_key, "cwd": str(ws.root_path), "is_git": ws.is_git,
        "worktree_path": ws.worktree_path, "base_commit": ws.base_commit, "branch": ws.branch,
        "codex_home": current_codex_home(), "host": socket.gethostname(), "backend": None,
        "model_provider": resolved["prior_provider"], "requested_tier": tier,
        "model_selection_source": ("explicit_model" if (codex or {}).get("model") else "resumed_thread"
                                   if prior else "explicit_tier" if tier else "configured_model"
                                   if cfg["codex"].get("model") else "default_tier" if tier_settings else "native_default"),
        **settings, "first_activity_timeout_seconds": first_activity_timeout,
        "requested_effort": requested.get("reasoning_effort"), "reported_turn_effort": None,
        "effort_confirmation": None, "result_kind": "none", "read_only_dirs": directories,
        "resuming_account_thread": resuming_account, "usage": {}, "verified_checks": [],
        "status": "running", "activity": "worker", "pending_actions": 0,
        "turn_pending": False, "turn_accepted": False, "active_turn_id": None,
        "last_turn_id": None, "last_turn_status": None,
        "inbox_window": None, "queue_turns": 0, "child_pid": None, "last_child_pid": None,
        "artifact_dir": str(directory), "inbox_dir": str(directory / "inbox"),
        "result_path": str(directory / "last-message.md"), "checkpoint_path": str(directory / "checkpoint.json"),
        "evidence_refs": refs, "started_at": now(), "started_ns": time.time_ns(),
        "ended_at": None, "elapsed_seconds": 0,
    }
    if oid:
        state["objective_id"] = oid
    if fork_from:
        state.update(forked_from=fork_from, fork_source_thread_id=resolved["thread_id"],
                     fork_turn_id=fork_turn, continued_from=None)
    if deferred_actions or (prior or {}).get("host_tools_declared"):
        state["host_tools_declared"] = not external
    if blind_review:
        state.update(blind_review=True, review_of=review_of)
    started = time.monotonic()
    summary = EventSummary()

    def capture():
        try:
            return snapshot(ws)
        except (WorkflowError, OSError, subprocess.SubprocessError) as exc:
            state["git_snapshot_error"] = str(exc)
            return None

    def files(current):
        observed = projector.snapshot()["observed_files"]
        if current is None and "workspace_delta_files" in state:
            # Keep the last known delta. A failed rescan is not an empty worktree.
            state["snapshot_status"] = "unavailable"
            state["observed_files"] = evidence.observed_paths(ws.root_path, observed)
            return
        state["snapshot_status"] = "unavailable"
        if current:
            state["snapshot"] = evidence.snapshot_identity(current)
            state["last_snapshot_at"] = current["captured_at"]
            state["unavailable_files"] = current.get("unavailable_files", [])
            if baseline:
                state["snapshot_status"] = ("partial" if state["unavailable_files"]
                                            or baseline.get("unavailable_files") else "complete")
                state.pop("git_snapshot_error", None)
        state.update(evidence.file_ledger(ws.root_path, observed, baseline, current))
        state["changed_files"] = state["delivery_files"]

    def publish(event, prepare):
        if state_writer:
            state_writer(ws, state, event, before_publish=prepare)
        else:
            save_run(ws, state, event, before_publish=prepare)
        if on_state_sync:
            on_state_sync(state, event)

    def save(event=None):
        state["elapsed_seconds"] = round(time.monotonic() - started, 2)
        checkpoint = None
        if event and state["status"] == "running":
            if event in ("heartbeat", "soft_brake_attempted"):
                files(capture())
            projector.feed({"kind": "heartbeat" if event == "heartbeat" else "snapshot",
                            "stage": state["activity"], "last_snapshot_at": state.get("last_snapshot_at"),
                            "context": state.get("context"), "quota": state.get("quota"),
                            "timeout_seconds": timeout + state.get("grace_seconds_added", 0)})
            view = projector.snapshot()
            state["swarm"] = _swarm(view)
            state["spawn_efforts"] = view.get("spawn_efforts", {})
            checkpoint = lambda: evidence.write_checkpoint(directory, state, view)
        publish(event, checkpoint)

    def record_route(provider, model):
        state["route_scope"] = routing.route_scope(provider, model)
        state["quota_applies"] = state["route_scope"] == "account" or resuming_account
        if state["quota_applies"]:
            warning = routing.cached_quota_warning(ws.state_dir, {"model_provider": provider, "model": model},
                                                   resuming_account_thread=resuming_account, launcher=launcher)
            if warning:
                state["quota_warning"] = warning
                if on_quota_warning:
                    on_quota_warning(warning)

    def on_line(raw):
        event = summary.feed(raw)
        if not event:
            return None
        if state["backend"] == "exec":
            if event.get("type") in ("turn.started", "turn.completed", "turn.failed"):
                state["turn_accepted"] = True
            projector.feed(event)
            if on_event:
                on_event(event)
        if event.get("type") == "thread.started":
            tid = event.get("thread_id")
            if not isinstance(tid, str) or not tid:
                raise WorkflowError("Codex emitted an invalid session ID.")
            if state["thread_id"] and state["thread_id"] != tid:
                raise WorkflowError("Resumed Codex returned a different Session ID. Original mapping retained.")
            state["thread_id"] = tid
            save("session_bound")
        return event

    def run_backend(temp_dir):
        if blind_review:
            from backends.usage import RoundUsage
            if not baseline:
                raise WorkflowError("Cannot freeze review evidence without a workspace snapshot.")
            subject = load_run(ws, review_of) if review_of else {}
            if subject:
                _ensure_reconcilable_chain([subject])
            packet = review_packet(ws, baseline, subject, prompt, review_diff)
            state.update(backend="app-server", activity="review")

            def review_pid(pid, started):
                state.update(child_pid=pid if started else None, last_child_pid=pid)
                save("process_started" if started else None)

            with codex_app_server.Client(ws.root_path, launcher, directory, cancel=cancel, on_pid=review_pid,
                                         requested=requested, timeout=timeout, trace="minimal") as rpc:
                usage = RoundUsage(directory)
                rpc.notify = usage.feed
                try:
                    result = codex_app_server.run_isolated_review(
                        rpc, ws.root_path, packet, model=requested.get("model"), effort=requested.get("reasoning_effort"),
                        verify_provider=lambda p: routing.verify_provider(ws.state_dir, p))
                    usage.primary_thread_id = result["thread_id"]
                finally:
                    usage.flush()
                    state["usage"] = usage.data
            state.update(isolation_mode=result["isolation_mode"], last_turn_id=result["turn_id"],
                         last_turn_status="completed", turn_accepted=True)
            on_line({"type": "thread.started", "thread_id": result["thread_id"]})
            refs = ({"review_diff_sha256": hashlib.sha256(review_diff.encode()).hexdigest()}
                    if review_diff is not None else None)
            check = evidence.record_check("review-" + run_id, "reviewed", baseline, capture(), refs)
            if refs and check["validity"] == "fresh":
                check["validity"] = "unknown"
            check["review_path"] = str(directory / "review.json")
            atomic_json(directory / "review.json", dict(result, check=check, source_run_id=review_of))
            state["verified_checks"].append(check)
            if subject:
                append_check(ws, review_of, check)
            (directory / "last-message.md").write_text(result["text"], encoding="utf-8")
            on_line({"type": "turn.completed", "usage": usage.data})
            return 0
        common = dict(ws=ws, state=state, save_fn=save, launcher=launcher, requested=requested,
                      artifact_dir=directory, prompt=prompt, on_line=on_line, timeout=timeout, cancel=cancel,
                      first_activity_timeout=first_activity_timeout, extra_env=isolated_temp_env(temp_dir, sandbox))
        if backend != "exec":
            try:
                return codex_app_server.run(
                    **common, inbox_target=inbox_for(ws, state, lambda st, event=None: save(event)),
                    projector=projector, output_schema=output_schema, verify_external_thread=external,
                    extra_writable_roots=[str(temp_dir)] if temp_dir else None, record_route=record_route,
                    on_quota_warning=on_quota_warning, usage_baselines=_usage_baselines(prior),
                    on_notification=on_event, on_request=on_request, dynamic_tools=dynamic_tools, on_client=on_client,
                    deferred_actions=deferred_actions,
                )
            except codex_app_server.StartupUnavailable as exc:
                if backend != "auto" or state["turn_pending"] or external or requires_server:
                    raise
                if policy["allowed_providers"]:
                    routing.verify_provider(ws.state_dir, requested.get("model_provider"))
                atomic_json(directory / "backend-fallback.json", {
                    "reason": str(exc), "from": "app-server", "to": "exec", "before_turn": True,
                })
        catalog = routing.cached_catalog(ws.state_dir, launcher=launcher) or {}
        state["model_provider"] = requested.get("model_provider")
        record_route(requested.get("model_provider") or catalog.get("default_provider") or "openai",
                     requested.get("model") or catalog.get("default_model"))
        return codex_exec.run(**common, sandbox=sandbox, output_schema_path=schema_path)

    with acquire_writer_lease(ws, run_id, sandbox=sandbox):
        _persist_workspace_meta(ws)
        directory.mkdir(parents=True, exist_ok=False)
        for name, text in (("prompt", prompt), ("task-prompt", task_prompt), ("origin-task-prompt", origin)):
            (directory / (name + ".txt")).write_text(text, encoding="utf-8", newline="\n")
        schema_path = directory / "worker-schema.json" if output_schema is not None else None
        if schema_path:
            atomic_json(schema_path, output_schema)

        baseline = capture()
        state["baseline"] = evidence.snapshot_identity(baseline)
        state["preexisting_dirty_files"] = (baseline or {}).get("dirty_files", [])
        files(baseline)
        data = summary.data
        try:
            projector.feed({"kind": "stage", "stage": "worker"})
            save("run_started")
            atomic_json(ws.state_dir / "latest-run.json", {"run_id": run_id, "updated_at": now()})
            evidence.link_objective(ws.state_dir, state)
            with isolated_temp_dir(run_id, sandbox=sandbox, enabled=isolate_temp, cleanup=state) as temp:
                state["isolated_temp"] = bool(temp)
                rc = run_backend(temp)
            data["exit_code"] = rc
            success = (rc == 0 and data["completed"] and not data["failed"] and not data["invalid_lines"]
                       and state["thread_id"] and data["session_id"] == state["thread_id"])
            if success and not (directory / "last-message.md").is_file():
                success = False
                data["terminal_error"] = {"message": "Missing final answer"}
            state["status"] = "completed" if success else "failed"
            if success:
                state["result_kind"] = "final"
            else:
                state.update(classify_failure(state, data.get("terminal_error")))
        except (Exception, KeyboardInterrupt) as exc:
            data["runtime_error"] = str(exc) or type(exc).__name__
            state["status"] = ("unknown" if state["turn_pending"] else "interrupted"
                               if isinstance(exc, (Interrupted, KeyboardInterrupt)) else "failed")
            state.update(classify_failure(state, data.get("terminal_error"), exc))

        if (auto_reconcile and state.get("failure_reason") == "timeout" and state["turn_pending"]
                and state["active_turn_id"] and not cancel.is_set()):
            # Keep the lease and the last running cursor until native evidence is checked.
            try:
                _resolve_turn(ws, state, launcher, 25, cancel)
                state["auto_reconciled"] = True
                if state["status"] == "completed":
                    data.update(exit_code=0, invalid_lines=0)
            except (WorkflowError, OSError, ValueError, subprocess.SubprocessError) as exc:
                state["auto_reconcile_error"] = str(exc)
        files(capture())
        state["usage"] = data.get("usage") or state["usage"]
        state.update(ended_at=now(), elapsed_seconds=round(time.monotonic() - started, 2))
        projector.feed({"kind": "snapshot", "last_snapshot_at": state.get("last_snapshot_at"),
                        "context": state.get("context"), "quota": state.get("quota")})
        view = projector.finish(state["status"])
        state.update(activity="idle", pending_actions=0, swarm=_swarm(view),
                     spawn_efforts=view.get("spawn_efforts", {}),
                     last_failed_command=view["last_failed_command"],
                     unresolved_commands=view["unresolved_commands"])

    # The durable terminal cursor itself can immediately trigger another
    # writer. Publish it only after checkpoint, summary and lease release.
    terminal_event = "run_" + state["status"]
    publish(terminal_event, lambda: _write_summary(state, data, view))
    return state, data


def review_packet(ws, before, source, requirement, diff=None, tests=None):
    return {"requirement": requirement,
            "diff": evidence.review_diff(ws, before, source) if diff is None else diff,
            "test_evidence": current_checks(ws, source, before) if tests is None else tests,
            "snapshot": {**evidence.snapshot_identity(before), "dirty_files": before["dirty_files"],
                         "preexisting_dirty_files": source.get("preexisting_dirty_files", []),
                         "delivery_files": source.get("delivery_files", [])}}


def _swarm(view):
    return {k: v for k, v in view.items() if k.startswith(("agents", "commands_")) or k == "primary_thread"}
