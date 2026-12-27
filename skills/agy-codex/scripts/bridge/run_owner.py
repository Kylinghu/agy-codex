"""Detached per-Run process. Only this process holds the lease and worker Job."""
from __future__ import annotations

import contextlib
import math
import os
from pathlib import Path
import signal
import sys
import threading
import time
from types import SimpleNamespace

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import evidence
import inbox
import runtime
from backends import codex_app_server as native
from bridge import ipc
from bridge.actions import HostActions
from common import now, read_json


def idle_operation(state, method, params, launcher):
    """Use the CLI's verified cold-thread path, including its queue check."""
    from user_cli import _thread_command
    if state.get("blind_review") or not state.get("thread_id"):
        raise ValueError("No persistent source Thread")
    ws = runtime.resolve_workspace(state["cwd"])
    if runtime.run_dir_for(ws, state["run_id"]) != Path(state["artifact_dir"]):
        raise ValueError("Workspace has changed")
    args = SimpleNamespace(action="consult" if method == "consult" else "compact",
                           run=state["run_id"], target=None, timeout=150, prompt=None,
                           question=params.get("question"), effort=params.get("effort"), model=None,
                           expected_turn_id=None, allow_in_progress_turn=params.get("allow_in_progress", False))
    return _thread_command(args, ws, launcher or runtime.resolve_codex())


class Owner:
    def __init__(self, root, rid, ws, enabled):
        self.root, self.rid, self.ws = root, rid, ws
        self.directory = runtime.run_dir_for(ws, rid)
        self.cancel = threading.Event()
        self.lock = threading.RLock()
        self.client = None
        self.revision = 0
        self.events = {}
        timeout = float(os.environ.get("AGY_CODEX_ACTION_TIMEOUT", 30))
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("Invalid Host Action timeout")
        self.actions = HostActions(self.directory, self.action_changed, timeout) if enabled else None

    def signal(self):
        # A dead manager is not an execution failure. The next connection
        # recovers from run.json and the action journal, including missed signals.
        with contextlib.suppress(OSError, ValueError):
            ipc.call(self.root / "manager.json", "changed", {"run_id": self.rid}, timeout=.5)

    def write_state(self, ws, state, event, *, before_publish=None):
        # RPC callbacks have their own threads. They publish changes from the
        # last durable snapshot, never serialize the backend's mutable dict.
        with self.lock:
            state.update(revision=self.revision, event_revisions=self.events.copy(), managed=True,
                         enable_host_actions=bool(self.actions))
            if self.actions:
                pending = self.actions.pending() if state["status"] == "running" else []
                blocking = sum(row["delivery"] == "waiting" for row in pending)
                state.update(pending_actions=len(pending), async_host_actions=len(pending) - blocking,
                             host_results=self.actions.deferred())
                if blocking:
                    state["activity"] = "waiting_host_action"
                elif state.get("activity") == "waiting_host_action":
                    state["activity"] = "wrapping_up" if state.get("soft_brake_attempted") else "worker"
            if self.cancel.is_set() and state["status"] != "running":
                state.update(status="interrupted", activity="idle", failure_reason="killed",
                             error="Stopped by explicit kill", next_action="reconcile" if state.get("turn_pending")
                             else "inspect_progress")
                event = "run_interrupted"
            runtime.save_run(ws, state, event, before_publish=before_publish)
            self.revision, self.events = state["revision"], state["event_revisions"]

    def action_changed(self, event):
        with self.lock:
            state = runtime.load_run(self.ws, self.rid)

            def prepare():
                path = self.directory / "progress.json"
                if state["status"] == "running":
                    evidence.write_checkpoint(self.directory, state, read_json(path) if path.exists() else {})
                else:
                    summary = self.directory / "summary.json"
                    runtime._write_summary(state, read_json(summary) if summary.exists() else {},
                                           runtime.terminal_progress(state))
            self.write_state(self.ws, state, event, before_publish=prepare)
        self.signal()

    def bind(self, client):
        self.client = client
        if self.actions:
            if client:
                # Leave time for the callback to publish accepted_async before
                # the transport's independent reverse-RPC watchdog expires.
                client.request_timeout = self.actions.sync_timeout + 5
            else:
                self.actions.close()

    def _force_exit(self):
        # Explicit kill only. If the main thread is stuck in an unmanaged
        # filesystem call, never ask another process to kill a potentially
        # recycled PID. The owner's own exit closes its Windows Job handle.
        if os.name != "nt":
            proc = getattr(self.client, "p", None)
            if proc and proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
        os._exit(130)

    def dispatch(self, method, params, connection):
        if params.pop("run_id") != self.rid:
            raise ValueError("Wrong Run Owner")
        if method == "control" and params.get("action") == "kill":
            if not self.cancel.is_set():
                (self.root / "owners" / (self.rid + ".kill")).touch()
                self.cancel.set()
                watchdog = threading.Timer(8, self._force_exit)
                watchdog.daemon = True
                watchdog.start()
            return {"run_id": self.rid, "activity": "stopping"}
        state = runtime.load_run(self.ws, self.rid)
        if method == "respond" and self.actions:
            return self.actions.respond(**params, terminal=self.cancel.is_set() or state["status"] != "running")
        if method == "consult" and params.get("question"):
            client = self.client
            if not client:
                raise ValueError("No live Thread")
            return native.sample_thread(client, state["thread_id"], state.get("active_turn_id")
                                        or state.get("last_turn_id"), params["question"],
                                        effort=params.get("effort"),
                                        allow_in_progress_turn=params.get("allow_in_progress", False))
        if method == "control" and params.get("action") in inbox.ACTIONS:
            state["inbox_dir"] = str(self.directory / "inbox")
            return inbox.publish(runtime.inbox_for(self.ws, state), params["action"],
                                 params.get("text", ""), images=params.get("images", ()))
        raise ValueError("Unsupported action for this Run. Compaction requires an idle Thread.")

    def execute(self, args, launcher):
        prompt = args.get("prompt") or ""
        if not prompt and args.get("review_of"):
            source = runtime.load_run(self.ws, args["review_of"])
            prompt = runtime._origin_prompt(Path(source["artifact_dir"]))
        if not prompt and args.get("blind_review") and args.get("review_diff"):
            prompt = "Independently check this frozen change for defects and missing validation."
        if not prompt and (args.get("resume") or args.get("fork_from") or args.get("handoff_from")):
            prompt = "Continue the current task within its existing scope."
        codex = {key: args[k] for k, key in (("model", "model"), ("effort", "reasoning_effort"),
                                              ("provider", "model_provider")) if args.get(k)}
        keys = ("resume", "handoff_from", "fork_from", "blind_review", "review_of", "review_diff",
                "tier", "profile", "network", "images", "max_subagents", "subagent_effort", "timeout", "trace")
        if args.get("sandbox") in ("read-only", "workspace-write", "danger-full-access"):
            keys += ("sandbox",)
        runtime.execute_run(
            self.ws, prompt, run_id=self.rid, codex=codex, codex_cmd=launcher, backend_override="app-server",
            objective=args.get("objective_id"), progress="quiet", cancel=self.cancel, auto_reconcile=True,
            on_client=self.bind, state_writer=self.write_state, on_state_sync=lambda *_: self.signal(),
            on_request=self.actions.on_request if self.actions else None,
            dynamic_tools=self.actions.tools() if self.actions else (), deferred_actions=self.actions,
            **{key: args[key] for key in keys if key in args})

    def fail(self, exc):
        if self.actions:
            self.actions.close()
        try:
            state = runtime.load_run(self.ws, self.rid)
        except FileNotFoundError:
            state = dict(run_id=self.rid, cwd=str(self.ws.root_path), workspace_key=self.ws.workspace_key,
                         owner_pid=os.getpid(), artifact_dir=str(self.directory), thread_id=None,
                         started_at=now(), started_ns=time.time_ns())
        state.update(status="unknown" if state.get("turn_pending") else "failed", activity="idle",
                     pending_actions=0, ended_at=now())
        state.update(runtime.classify_failure(state, exc=exc))
        self.write_state(self.ws, state, "run_" + state["status"],
                         before_publish=lambda: runtime._write_summary(state, {}, runtime.terminal_progress(state)))
        self.signal()


def main(root, rid):
    runtime._valid_run_id(rid)
    spec = root / "owners" / (rid + ".submit")
    data = read_json(spec)
    spec.unlink()
    ws = runtime.resolve_workspace(data["cwd"])
    if str(ws.state_dir) != data["state_dir"]:
        raise ValueError("Workspace changed before launch")
    args = data["args"]
    owner = Owner(root, rid, ws, args.get("enable_host_actions", False))
    with ipc.Server(spec.with_suffix(".json"), owner.dispatch).running():
        owner.signal()
        try:
            owner.execute(args, data["launcher"])
        except Exception as exc:
            owner.fail(exc)
        finally:
            owner.bind(None)
    spec.with_suffix(".kill").unlink(missing_ok=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
