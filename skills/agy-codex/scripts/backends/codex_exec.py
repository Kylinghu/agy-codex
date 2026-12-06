"""Noninteractive Codex exec backend adapter (Git & non-Git)."""
from runtime import FIRST_ACTIVITY_TIMEOUT, FirstActivity, atomic_json, codex_exec_flags, now, run_process


def run(ws, state, save_fn, launcher, requested, artifact_dir, prompt, on_line, *,
        sandbox="workspace-write", output_schema_path=None, timeout=900, cancel=None,
        extra_env=None, first_activity_timeout=FIRST_ACTIVITY_TIMEOUT):
    argv = [*launcher, "-a", "never", "-s", sandbox, "exec"]
    thread_id = state.get("thread_id")
    if thread_id:
        argv.append("resume")
    argv += codex_exec_flags(requested)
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
        "sandbox": sandbox, "started_at": now(), "codex_requested": requested,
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
