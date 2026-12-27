"""Read-only, bounded projections for the manager's inspect and panel responses."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
import threading
import time

import evidence
import workspace
from common import WorkflowError
from progress import SPAWN_EFFORTS


_MAX_JSON = 1024 * 1024
_TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")
_COUNTS = ("total", "running", "completed", "failed")
_CHECK_WAIT = 1.0
_scanner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inspect-checks")
_scan_lock = threading.Lock()
_scans = {}


def _object(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    return value if isinstance(value, list) else []


def _fields(source, keys, limit=256):
    """Copy named scalar facts only. Do not forward arbitrary backend payloads."""
    result = {}
    for key in keys:
        if key in source:
            value = source[key]
            if isinstance(value, str):
                result[key] = value[:limit]
            elif value is None or isinstance(value, (int, float)):
                result[key] = value
    return result


def overview(state):
    """A list row requires no filesystem access, even for a historical run."""
    row = {key: state.get(key) for key in (
        "run_id", "status", "activity", "started_at", "updated_at", "objective_id", "thread_id")}
    row.update(workspace=state.get("cwd") or state.get("workspace"),
               revision=state.get("revision", 0), pending_actions=state.get("pending_actions", 0))
    if "async_host_actions" in state:
        row["async_host_actions"] = state["async_host_actions"] if row["status"] == "running" else 0
    return row


def _read(directory, name, run_id):
    if directory is None:
        return {}
    try:
        with (directory / name).open("rb") as stream:
            raw = stream.read(_MAX_JSON + 1)
        if len(raw) <= _MAX_JSON:
            value = json.loads(raw)
            if _object(value).get("run_id", run_id) == run_id:
                return value
    except (OSError, ValueError, RecursionError):
        pass  # Missing or mid-publication sidecars are retried on the next refresh.
    return {}


def _tail(directory):
    """Only the owner's milestone log. Raw RPC and exec traces contain prompts."""
    if directory is None:
        return []
    try:
        with (directory / "events.jsonl").open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, end - 16384))
            lines = stream.read(16384).decode("utf-8", "replace").splitlines()
        return [line[-512:] for line in lines[-12:]]
    except OSError:
        return []


def _excerpt(directory, name, limit=4096):
    if directory is None:
        return ""
    try:
        with (directory / name).open(encoding="utf-8-sig", errors="replace") as stream:
            text = stream.read(limit + 1)
        return text if len(text) <= limit else text[:limit - 1] + "…"
    except OSError:
        return ""


def _files(paths, cwd):
    # No resolve(), stat() or existence filter. Deletions are part of the ledger.
    links = []
    # Percent-encoding non-ASCII names can grow a URI far beyond its path.
    budget = 16 * 1024
    root = PureWindowsPath(cwd) if cwd and PureWindowsPath(cwd).is_absolute() else Path(cwd or "")
    for name in paths[:24]:
        if not isinstance(name, str) or not name or len(name) > 1024:
            continue
        if PureWindowsPath(name).anchor or ".." in PureWindowsPath(name).parts:
            continue
        path = root / name
        uri = path.as_uri() if path.is_absolute() else None
        budget -= len(name.encode("utf-8")) + len(uri or "")
        if budget < 0:
            break
        links.append({"path": name, "uri": uri})
    return links


def _capture(cwd):
    current = workspace.snapshot(workspace.resolve_workspace(cwd))
    # Retain only the identity, never the per-file hashes of a large workspace.
    return time.monotonic(), {**evidence.snapshot_identity(current), "captured_at": current.get("captured_at")}


def _current(cwd):
    """Share a slow scan across refreshes. Never queue a backlog of scans."""
    with _scan_lock:
        job = _scans.get(cwd)
        if job is None:
            if any(not other.done() for other in _scans.values()):
                return None
            _scans.clear()
            job = _scans[cwd] = _scanner.submit(_capture, cwd)
    try:
        finished, current = job.result(timeout=_CHECK_WAIT)
    except (TimeoutError, WorkflowError, OSError, subprocess.SubprocessError):
        return None
    finally:
        with _scan_lock:
            if job.done() and _scans.get(cwd) is job:
                del _scans[cwd]
    # A result left over from a disconnected panel cannot verify a new session.
    return current if time.monotonic() - finished <= 3 else None


def _checks(records, cwd):
    items = [c for c in _rows(records)[-24:] if isinstance(c, dict)]
    current = None
    if cwd and any(c.get("validity") != "stale" and any(c.get(k) for k in evidence.IDENTITY)
                   for c in items):
        # One live comparison for the entire batch. The saved run snapshot can
        # predate edits, including index-only changes after a successful check.
        current = _current(cwd)
    checks = [{**_fields(c, ("check_id", "result")), "freshness": evidence.freshness(c, current)}
              for c in items]
    return checks, (current or {}).get("captured_at")


def _requests(data):
    records = _object(data).get("requests", data)
    # Never turn a shortened identifier into a different actionable request.
    rows = [r for r in _rows(records) if isinstance(r, dict)
            and isinstance(r.get("request_id"), str) and 0 < len(r["request_id"]) <= 1024]
    # Creation order for outstanding decisions, newest first for history.
    pending = [r for r in rows if r.get("status") == "pending"]
    history = [r for r in reversed(rows) if r.get("status") != "pending"]
    result = []
    for item in (pending + history)[:12]:
        row = _fields(item, ("request_id", "name", "status", "delivery", "blocking"), 1024)
        args = item.get("arguments", {})
        if isinstance(_object(args).get("blocking"), bool):
            row.setdefault("blocking", args["blocking"])
        encoded = json.dumps(args, ensure_ascii=False)
        row["arguments"] = args if len(encoded) <= 2048 else {"truncated": True, "preview": encoded[:2048]}
        result.append(row)
    return result


def _usage(value):
    source = _object(value)
    usage = _fields(source, (*_TOKENS, "coverage"))
    for key in ("observed_total", "primary_thread", "descendant_threads"):
        if isinstance(source.get(key), dict):
            usage[key] = _fields(source[key], _TOKENS)
    return usage


def _quota(value):
    source = _object(value)
    quota = _fields(source, (
        "level", "limit_id", "ordinary_usage_allowed", "plan_type", "quota_applies",
        "observed_at", "last_read_at", "primary_observed_at", "secondary_observed_at",
        "primary_window_duration_mins", "secondary_window_duration_mins",
        "primary_resets_at", "secondary_resets_at", "primary_used_percent", "secondary_used_percent",
        "message"), 768)
    if isinstance(source.get("trend"), dict):
        quota["trend"] = _fields(source["trend"], (
            "samples", "burn_percent_per_min", "estimated_runway_mins", "confidence"))
    return quota or None


def _command(value, limit=512):
    if not isinstance(value, dict) or not value:
        return None
    command = _fields(value, ("thread_id", "item_id", "command", "duration_ms", "exit_code"))
    if isinstance(value.get("output_tail"), str):
        command["output_tail"] = value["output_tail"][-limit:]
    return command


def _thread(value, running):
    if not isinstance(value, dict):
        return None
    item = _fields(value, (
        "thread_id", "parent_thread_id", "spawn_item_id", "status", "model", "effort",
        "role", "last_failure_at", "successes_since_failure",
        "commands_total", "commands_running", "commands_failed"))
    item["last_command"] = _command(value.get("last_command"))
    if not running:
        item["commands_running"] = 0
    return item


def _activity(facts, progress, running):
    saved = _object(facts.get("swarm"))
    # The owner publishes progress between run.json saves. A finalized run
    # takes precedence over an old live progress file after reconciliation.
    source = {**saved, **progress} if running else {**progress, **saved}
    swarm = _fields(source, ("agents_active", "agents_peak", "agents_completed", "agents_failed"))
    swarm["primary_thread"] = _thread(source.get("primary_thread"), running)
    if facts.get("thread_id") and not (swarm["primary_thread"] or {}).get("thread_id"):
        swarm["primary_thread"] = {**(swarm["primary_thread"] or {}), "thread_id": facts["thread_id"]}
    swarm["agents"] = [_thread(a, running) for a in _rows(source.get("agents"))[:24]
                       if isinstance(a, dict)]
    commands = {k: source.get("commands_" + k, facts.get("commands_" + k)) for k in _COUNTS}
    active = _rows(progress.get("active_commands"))
    unresolved = _rows(facts.get("unresolved_commands", progress.get("unresolved_commands")))
    if not running:
        commands["running"] = 0
        swarm["agents_active"] = 0
        for agent in swarm["agents"]:
            if agent.get("status") == "active":
                agent["status"] = "interrupted" if facts.get("status") == "interrupted" else "unknown"
        if progress.get("running") and "unresolved_commands" not in facts:
            unresolved = active
        active = []
    elif "active_commands" in progress:
        # A live checkpoint also stores open commands under unresolved_commands.
        unresolved = _rows(progress.get("unresolved_commands"))
    for key, rows in (("active", active), ("unresolved", unresolved)):
        commands[key] = [_command(c) for c in rows[-6:] if isinstance(c, dict) and c]
    failure = facts.get("last_failed_command", progress.get("last_failed_command"))
    if running:
        failure = progress.get("last_failed_command") or failure
    failure = _command(failure, 2048)
    if failure:
        for thread in [swarm["primary_thread"], *swarm["agents"]]:
            if thread and thread.get("thread_id") == failure.get("thread_id"):
                failure.update(_fields(thread, ("last_failure_at", "successes_since_failure")))
                break
    return swarm, commands, failure


def detail(state):
    """Enrich one run without replacing its status, revision or host-action state."""
    row = overview(state)
    root = state.get("artifact_dir") or state.get("run_dir")
    directory = Path(root) if root else None

    def read(name):
        return _read(directory, name, row["run_id"])

    running = row["status"] == "running"
    summary = _object(read("summary.json")) if not running else {}
    review = _object(read("review.json")) if not running else {}
    checkpoint = _object(read("checkpoint.json"))
    facts = {**review, **summary, **checkpoint, **state}
    progress = _object(read("progress.json")) or _object(state.get("progress"))
    elapsed = facts.get("elapsed_seconds")
    if running and isinstance(progress.get("elapsed_seconds"), (int, float)):
        elapsed = max(elapsed or 0, progress["elapsed_seconds"])
    info = _fields(progress, ("stage", "updated_at", "remaining_seconds", "last_event_at",
                              "last_heartbeat_at", "last_snapshot_at"))
    info.setdefault("stage", row["activity"])
    info.setdefault("last_snapshot_at", facts.get("last_snapshot_at"))
    if not running:
        info.update(stage=row["status"], remaining_seconds=None)
    elif info["stage"] == "waiting_host_action" or row["activity"] == "waiting_host_action":
        info["stage"] = row["activity"]
    info.update(running=running, elapsed_seconds=elapsed)
    info["recent_files"] = [s[:512] for s in _rows(progress.get("recent_files"))[-3:] if isinstance(s, str)]
    context = progress.get("context") or facts.get("context")
    info["context"] = _fields(_object(context), (
        "model_context_window", "context_window_source", "last_input_tokens",
        "remaining_tokens", "estimated_utilization")) or None
    usage = state.get("usage") or checkpoint.get("usage") or summary.get("usage")
    if running or not usage:
        usage = _object(read("round-usage.json")).get("usage") or usage
    swarm, commands, failure = _activity(facts, progress, running)
    efforts = progress.get("spawn_efforts", facts.get("spawn_efforts"))
    row["spawn_efforts"] = {key: count for key, count in _object(efforts).items()
                            if key in SPAWN_EFFORTS and type(count) is int and count > 0}
    row["provenance"] = _fields(_object(facts.get("provenance")), (
        "model", "effort", "sandbox", "network", "timeout", "subagent_effort", "max_subagents"))
    quota = facts.get("quota") or facts.get("quota_warning")
    live_quota = _object(progress.get("quota"))
    live_time = live_quota.get("observed_at")
    saved_time = _object(quota).get("observed_at")
    if live_quota and (not quota or (running and isinstance(live_time, (int, float))
                                    and (not isinstance(saved_time, (int, float)) or live_time >= saved_time))):
        quota = live_quota
    checks = facts.get("verified_checks") or ([facts["check"]] if facts.get("check") else [])
    row["checks"], row["checks_as_of"] = _checks(checks, row["workspace"])
    # Do not export prompt.txt, which can include the injected handoff and evidence packet.
    original = (_excerpt(directory, "origin-task-prompt.txt", 2048)
                or _excerpt(directory, "task-prompt.txt", 2048))
    message = _excerpt(directory, "last-message.md")
    if not message and facts.get("isolation_mode") and isinstance(facts.get("text"), str):
        message = facts["text"][:4096]
    row.update(
        elapsed_seconds=elapsed, timeout_seconds=facts.get("timeout_seconds"), progress=info,
        usage=_usage(usage), quota=_quota(quota),
        swarm=swarm, commands=commands, recent_failure=failure,
        requests=_requests(read("host-actions.json") or state.get("requests")),
        tail=_tail(directory), last_message=message, original_prompt=original,
    )
    row.update(_fields(facts, (
        "result_kind", "turn_pending", "snapshot_status", "last_snapshot_at", "quota_applies",
        "enable_host_actions", "ended_at", "subagent_effort", "max_subagents",
        "blind_review", "review_of", "source_run_id", "isolation_mode", "turn_id", "last_turn_id",
        "last_turn_status", "active_turn_id", "continued_from", "handed_off_from", "forked_from",
        "fork_source_thread_id", "profile", "sandbox", "network", "exit_code",
        "backend", "model_provider", "backend_model", "reported_turn_model", "grace_seconds_added")))
    if row["status"] != "completed":
        row.update(_fields(facts, ("failure_reason", "error", "next_action"), 1200))
    row["file_counts"] = {}
    for key in ("delivery_files", "workspace_delta_files", "observed_files"):
        paths = _rows(facts.get(key))
        if key == "observed_files" and (running or key not in facts) and "observed_files" in progress:
            paths = evidence.observed_paths(row["workspace"] or ".", (
                path for path in _rows(progress[key]) if isinstance(path, str) and "\0" not in path))
        row["file_counts"][key] = len(paths)
        row[key] = _files(paths, row["workspace"])
    return row
