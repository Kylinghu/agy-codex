"""Noninteractive Codex exec backend adapter (Git & non-Git)."""
import json

from common import FIRST_ACTIVITY_TIMEOUT, FirstActivity, WorkflowError, atomic_json, now
from platform_windows import run_process
from config import codex_exec_flags


def run(ws, state, save_fn, launcher, requested, artifact_dir, prompt, on_line, *,
        sandbox="workspace-write", output_schema_path=None, timeout=900, cancel=None,
        extra_env=None, first_activity_timeout=FIRST_ACTIVITY_TIMEOUT):
    argv = [*launcher, "-a", "never", "-s", sandbox, "exec"]
    thread_id = state.get("thread_id")
    if thread_id:
        argv.append("resume")
    argv += codex_exec_flags(requested)
    network = state.get("network", "restricted")
    if sandbox == "workspace-write" and network != "inherit":
        argv += ["-c", "sandbox_workspace_write.network_access=" + json.dumps(network == "enabled")]
    if sandbox == "read-only" and network == "enabled":
        raise WorkflowError("Read-only with enabled network requires App Server.")
    for key, field in (("max_subagents", "max_concurrent_threads_per_session"),
                       ("subagent_effort", "default_subagent_reasoning_effort")):
        if state.get(key) is not None:
            argv += ["-c", f"agents.{field}=" + json.dumps(state[key])]
    for ref in state.get("evidence_refs", ()):
        if ref["type"] == "localImage":
            argv += ["--image", ref["path"]]
    if not ws.is_git:
        argv.append("--skip-git-repo-check")
    argv += ["--json", "-o", str(artifact_dir / "last-message.md")]
    if output_schema_path is not None:
        argv += ["--output-schema", str(output_schema_path)]
    if thread_id:
        argv.append(thread_id)
    argv.append("-")
    atomic_json(artifact_dir / "invocation.json", {
        "backend": "exec", "argv": argv, "cwd": str(ws.root_path),
        "sandbox": sandbox, "network": network, "started_at": now(), "codex_requested": requested,
    })
    state["backend"] = "exec"
    save_fn()
    activity = FirstActivity(first_activity_timeout)

    def observe_line(raw):
        event = on_line(raw)
        if not event:
            return
        kind = event.get("type")
        if kind == "turn.started":
            state["effort_confirmation"] = "accepted_not_reported"
            activity.bind()
        elif kind in ("turn.completed", "turn.failed"):
            activity.observe()
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item") or {}
            if item.get("type") and item["type"] != "user_message":
                activity.observe()

    def on_pid(pid, started):
        if started:
            state["child_pid"] = pid
            save_fn("process_started")
        else:
            state["last_child_pid"] = pid
            state["child_pid"] = None
            save_fn()

    return run_process(
        ws.root_path, argv, prompt,
        artifact_dir / "codex.jsonl", artifact_dir / "stderr.log",
        on_line=observe_line, on_pid=on_pid, timeout=timeout, cancel=cancel,
        extra_env=extra_env, check=activity.check,
    )
