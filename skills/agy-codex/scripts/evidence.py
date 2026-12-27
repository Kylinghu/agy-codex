"""File provenance, snapshot-bound checks and durable run checkpoints."""
from __future__ import annotations

import hashlib
import mimetypes
import os
from pathlib import Path
import re

from common import WorkflowError, atomic_json, now, read_json
from workspace import delta_files

IDENTITY = ("git_head", "index_sha256", "worktree_fingerprint")


def observed_paths(root, observed):
    """Keep event paths even when the tool operated in another worktree."""
    root = Path(root).resolve()
    paths = {}
    for name in observed:
        if not name:
            continue
        path = Path(os.path.abspath(root / str(name).replace("\\", "/")))
        label = path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()
        paths.setdefault(os.path.normcase(label), label)
    return list(paths.values())


def file_ledger(root, observed, before, after):
    delta = delta_files(before, after)
    # Snapshot paths are relative. A deletion counts as a deliverable too.
    unavailable = set((after or {}).get("unavailable_files", ())) | set((before or {}).get("unavailable_files", ()))
    delivery = [p for p in delta if p not in unavailable and not
                {".tmp", ".git"}.intersection(p.replace("\\", "/").casefold().split("/"))]
    return {"observed_files": observed_paths(root, observed), "workspace_delta_files": delta,
            "delivery_files": delivery}


def snapshot_identity(snapshot):
    snap = snapshot or {}
    return {key: snap.get(key) for key in (*IDENTITY, "is_git")}


def _compare(before, after):
    if not before or not after:
        return "unknown"
    keys = IDENTITY if before.get("is_git") is not False else ("worktree_fingerprint",)
    if any(before.get(k) is not None and after.get(k) is not None and
           before[k] != after[k] for k in keys):
        return "stale"
    return "fresh" if all(before.get(k) and after.get(k) for k in keys) else "unknown"


def record_check(check_id, result, before, after, extra_refs=None):
    """An observation that changed mid-check can never become a fresh pass."""
    refs = (before or {}).get("extra_refs", {}) if extra_refs is None else extra_refs
    validity = _compare(before, after)
    if "extra_refs" in (after or {}) and after["extra_refs"] != refs:
        validity = "stale"
    elif (before or {}).get("extra_refs") and "extra_refs" not in (after or {}) and validity == "fresh":
        validity = "unknown"
    return {"check_id": check_id, "result": result, "checked_at": now(),
            **snapshot_identity(before), "extra_refs": dict(refs or {}), "validity": validity}


def freshness(check, current, extra_refs=None):
    """Re-evaluate evidence against current facts, independently of its result."""
    original = check.get("validity", "unknown")
    if original == "stale":
        return "stale"
    comparison = _compare(check, current)
    refs = check.get("extra_refs") or {}
    if extra_refs is None:
        extra_refs = (current or {}).get("extra_refs")
    if comparison == "stale" or (extra_refs is not None and refs != extra_refs):
        return "stale"
    if original != "fresh" or (refs and extra_refs is None):
        return "unknown"
    return comparison


def image_refs(images, cwd):
    refs = []
    for value in images or ():
        path = (Path(cwd) / Path(value).expanduser()).resolve()
        if not path.is_file():
            raise WorkflowError(f"--image must identify a local file: {path}")
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
            stat = os.fstat(source.fileno())
        refs.append({"type": "localImage", "path": str(path),
                     "size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                     "media_type": mimetypes.guess_type(path.name)[0],
                     "sha256": digest.hexdigest()})
    return refs


def objective_id(value):
    if value is not None and (not isinstance(value, str) or
                              not re.fullmatch(r"[\w-][\w.-]{0,95}", value) or value.endswith(".")):
        raise WorkflowError("Invalid --objective ID. Use letters, numbers, dots, hyphens or underscores.")
    return value


def write_checkpoint(directory, state, activity):
    """Publish a self-contained recovery view even when there was no final answer."""
    path = Path(directory) / "checkpoint.json"
    checkpoint = {k: state[k] for k in (
        "run_id", "thread_id", "active_turn_id", "last_turn_id", "turn_pending",
        "status", "activity", "pending_actions", "async_host_actions", "failure_reason", "error", "next_action",
        "spawn_efforts", "subagent_effort", "max_subagents", "provenance", "cleanup_status", "residual_count",
        "revision", "event_revisions", "host_results", "owner_pid", "child_pid", "cwd", "workspace_key",
        "objective_id", "evidence_refs", "context", "usage", "quota", "quota_warning",
        "last_snapshot_at", "snapshot", "snapshot_status", "git_snapshot_error", "result_kind",
        "workspace_delta_files", "delivery_files", "verified_checks", "reconcile_history",
    ) if k in state}
    checkpoint.update(
        updated_at=now(),
        running=activity.get("running", state.get("status") == "running"),
        commands_running=activity.get("commands_running", 0),
        last_failed_command=activity.get("last_failed_command"),
        unresolved_commands=activity.get("unresolved_commands") or activity.get("active_commands") or [],
        remaining_seconds=max(0, state.get("timeout_seconds", 0) + state.get("grace_seconds_added", 0)
                              - state.get("elapsed_seconds", 0)),
    )
    checkpoint.setdefault("verified_checks", [])
    checkpoint.setdefault("workspace_delta_files", [])
    atomic_json(path, checkpoint)
    return checkpoint


def link_objective(state_dir, state):
    """An older concurrent run finishing later must not replace the newest pointer."""
    from platform_windows import worktree_lock

    oid = objective_id(state.get("objective_id"))
    if oid is None:
        return
    path = Path(state_dir) / "objectives" / oid / "latest-checkpoint.json"
    with worktree_lock(path.with_suffix(".lock"), wait_seconds=5):
        try:
            previous = read_json(path)
        except (FileNotFoundError, ValueError):
            previous = None
        if (isinstance(previous, dict) and isinstance(previous.get("started_ns"), int)
                and previous["started_ns"] > state["started_ns"]):
            return
        atomic_json(path, {"run_id": state["run_id"], "started_ns": state["started_ns"],
                           "checkpoint_path": str(Path(state["artifact_dir"]) / "checkpoint.json")})


def review_diff(ws, current, source=None):
    """Give reviewers the selected paths, never the worker's report or conversation."""
    from workspace import git

    if not ws.is_git:
        if source and not source.get("delivery_files"):
            return "No workspace delta recorded."
        raise WorkflowError("Provide --diff FILE for a non-Git review.")
    paths = (source or {}).get("delivery_files", current["dirty_files"])
    if not paths:
        return "No workspace delta recorded."
    parts = []
    if source and source.get("preexisting_dirty_files"):
        parts.append("Diff base is HEAD. See the snapshot for paths already dirty before the Run.")
    if current["git_head"] != "unborn":
        parts.append(git(ws.root_path, "--literal-pathspecs", "diff", "--no-ext-diff",
                         "--no-textconv", "HEAD", "--", *paths).decode("utf-8", "replace"))
        untracked = git(ws.root_path, "ls-files", "--others", "--exclude-standard", "-z")
        additions = set(map(os.fsdecode, untracked.split(b"\0"))) & set(paths)
    else:
        additions = set(paths) & current["files"].keys()
    for name in sorted(additions):
        path = ws.root_path / name
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(ws.root_path):
            parts.append(f"Added {name} (link or unavailable)")
            continue
        with path.open("rb") as f:
            data = f.read(1024 * 1024 + 1)
        if b"\0" in data or len(data) > 1024 * 1024:
            parts.append(f"Added {name} (binary or over 1 MiB, content omitted)")
        else:
            parts.append(f"Added {name}\n{data.decode('utf-8', 'replace')}")
    return "\n".join(parts)
