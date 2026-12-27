"""On-demand local run directory and condition-based event observer.

The manager never owns a worker. Its index contains locators, not credentials.
A newly started manager can read the same snapshots and contact surviving owners.
"""
from __future__ import annotations

import argparse
import contextlib
import math
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import evidence
import doctor
import runtime
from bridge import ipc, views
from bridge.actions import HostActions
from common import WorkflowError, atomic_json, now, read_json
from platform_windows import _lock_is_free, pid_alive, plugin_state_root, worktree_lock
from workspace import _mutex_base

HERE = Path(__file__).resolve().parent
DEFAULT_EVENTS = ("escalation", "done")


def _connect(path):
    try:
        info = read_json(path)
        if pid_alive(info["pid"]):
            return ipc.connect(info), info
    except (FileNotFoundError, ConnectionError, TimeoutError, ValueError, KeyError):
        pass
    return None


def _start(root):
    path = root / "manager.json"
    with worktree_lock(root / "start.lock", wait_seconds=12):
        existing = _connect(path)
        if existing:
            return existing
        child = ipc.detach(HERE / "manager.py", "--data-dir", root)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            connection = _connect(path)
            if connection:
                return connection
            if child.poll() is not None:
                break
            time.sleep(.025)
        raise OSError(f"Could not start AGY manager in {root} (exit={child.poll()})")


def request(data_dir, method, params=None):
    """Only retry *connecting*. A lost submit response is not permission to replay."""
    root = Path(data_dir or plugin_state_root()).expanduser().resolve()
    try:
        sock, info = _connect(root / "manager.json") or _start(root)
    except WorkflowError as exc:
        raise OSError(str(exc)) from exc
    return ipc.exchange(sock, info, method, params or {}, timeout=None if method == "wait" else 165)


def wait(run_id, after=0, notify_on=DEFAULT_EVENTS, timeout=None, *, cwd=None, data_dir=None):
    return request(data_dir, "wait", dict(run_id=run_id, after=after, notify_on=notify_on,
                                          timeout=timeout, cwd=str(Path(cwd).expanduser().resolve()) if cwd else None))


def _record(directory, name):
    try:
        return read_json(directory / name)
    except FileNotFoundError:
        return {}


def _location(state):
    directory = Path(state["artifact_dir"])
    return dict(views.overview(state), state_dir=str(directory.parent.parent),
                artifact_dir=str(directory), owner_pid=state.get("owner_pid"),
                managed=state.get("managed", False), started_ns=state.get("started_ns", 0))


def _release_lost_lease(state):
    """Only prune this dead owner's registration after the OS releases its lock."""
    root = _mutex_base()
    if not (root / "active-writers.json").exists():
        return
    with worktree_lock(root / "registry.lock", wait_seconds=5):
        registry = _record(root, "active-writers.json")
        for key, row in registry.items():
            if (row["run_id"] == state["run_id"] and row["pid"] == state.get("owner_pid")
                    and not pid_alive(row["pid"]) and _lock_is_free(row["lock_path"])):
                del registry[key]
                atomic_json(root / "active-writers.json", registry)
                break


class Manager:
    def __init__(self, root, *, launcher=None, idle=600):
        self.root, self.launcher, self.idle = root, launcher, idle
        self.index = _record(root, "run-index.json")
        self.changed = threading.Condition()
        self.recovering = set()
        self.last_used = time.monotonic()
        self.clients = 0
        self.waiters = 0
        self.stopping = False

    def _index(self, state):
        key = state["run_id"]
        entry = _location(state)
        if self.index.get(key) != entry:
            atomic_json(self.root / "run-index.json", {**self.index, key: entry})
            self.index[key] = entry
            self.changed.notify_all()

    def _workspace(self, state):
        ws = runtime.resolve_workspace(state["cwd"])
        if runtime.run_dir_for(ws, state["run_id"]) != Path(state["artifact_dir"]):
            raise ValueError("Run workspace changed")
        return ws

    def _recover(self, state, *, reconcile=True, automatic=False):
        """Serialize this Run only. Native history reads must never hold the global condition."""
        rid = state["run_id"]
        self.recovering.add(rid)
        self.changed.release()
        try:
            ws = self._workspace(state)
            if reconcile:
                if pid_alive(state.get("owner_pid")):
                    raise WorkflowError("Run Owner has not exited yet.")
                state = runtime.reconcile_run(ws, rid, codex_cmd=self.launcher, timeout=25)
            if state.get("temp_dir") and not state.get("turn_pending") and state.get("cleanup_status") != "cleaned":
                directory = runtime.run_dir_for(ws, rid)
                with worktree_lock(directory / "evidence.lock", wait_seconds=5):
                    state = runtime.load_run(ws, rid)
                    cleanup = doctor.cleanup_orphan(ws, state)
                    if cleanup:
                        runtime.amend_evidence(ws, state, "temp_cleanup", **cleanup)
        except (WorkflowError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            if not automatic:
                raise
        finally:
            self.changed.acquire()
            self.recovering.remove(rid)
            self.changed.notify_all()
        self._index(state)
        return state

    def _lost(self, state):
        rid = state["run_id"]
        directory = Path(state["artifact_dir"])
        owner = self.root / "owners" / (rid + ".json")
        killed = owner.with_suffix(".kill").is_file()
        state.update(status="interrupted" if killed and not state.get("turn_pending") else "unknown",
                     activity="idle", pending_actions=0, async_host_actions=0,
                     next_action="reconcile", failure_reason="killed" if killed else "owner_lost",
                     error="Owner stopped by kill" if killed else "Run Owner exited without a confirmed outcome",
                     ended_at=now(), updated_at=now())
        if state["managed"]:
            owner.unlink(missing_ok=True)
            owner.with_suffix(".submit").unlink(missing_ok=True)
            owner.with_suffix(".kill").unlink(missing_ok=True)
            _release_lost_lease(state)
            # Do not recreate a moved workspace or write into a different repository.
            if directory.is_dir():
                with contextlib.suppress(WorkflowError, OSError, ValueError, subprocess.SubprocessError):
                    ws = self._workspace(state)
                    actions = HostActions(directory, lambda _: None)
                    actions.close()
                    state["host_results"] = actions.deferred()
                    state.setdefault("thread_id", None)
                    runtime.publish_terminal(ws, state, "owner_lost")
                    return self._recover(state, reconcile=state["status"] == "unknown", automatic=True)
        state["revision"] += 1
        return state

    def _state(self, rid, cwd=None):
        """Called under changed. Always recheck disk, including on first wait."""
        runtime._valid_run_id(rid)
        self.changed.wait_for(lambda: rid not in self.recovering)
        entry = self.index.get(rid)
        if cwd:
            ws = runtime.resolve_workspace(cwd)
            if entry and Path(entry["state_dir"]) != ws.state_dir:
                raise ValueError("Run does not belong to this workspace")
            if not entry:
                record = _record(runtime.run_dir_for(ws, rid), "run.json")
                if record and record.get("workspace_key") == ws.workspace_key and record.get("run_id") == rid:
                    record.update(managed=False, cwd=str(ws.root_path), artifact_dir=str(runtime.run_dir_for(ws, rid)))
                    self._index(record)
                    entry = self.index[rid]
        if not entry:
            raise ValueError(f"Unknown Run: {rid}")
        directory = Path(entry["state_dir"]) / "runs" / rid
        try:
            state = _record(directory, "run.json")
        except ValueError:
            state = {}
        state = state or _record(directory, "checkpoint.json") or dict(entry)
        if entry["status"] != "running" and state.get("revision", 0) < entry["revision"]:
            state = dict(entry)
        if state.get("run_id") != rid or directory != Path(entry["artifact_dir"]):
            raise ValueError("Run locator mismatch")
        state.update(cwd=entry["workspace"], artifact_dir=str(directory), managed=entry["managed"])
        state.setdefault("owner_pid", entry.get("owner_pid"))
        state.setdefault("started_ns", entry.get("started_ns", 0))
        state.setdefault("started_at", entry.get("started_at"))
        state.setdefault("revision", entry.get("revision", 0))
        if state.get("activity") == "starting" and not state.get("owner_pid"):
            # Recovery during the gap between durable reservation and spawn.
            info = _record(self.root / "owners", rid + ".json")
            if not info and time.time_ns() - state["started_ns"] < 10_000_000_000:
                return state
            state["owner_pid"] = info.get("pid")
        if state["status"] == "running" and not pid_alive(state.get("owner_pid")):
            state = self._lost(state)
        self._index(state)
        return state

    def submit(self, params):
        args = dict(params)
        cwd = args.pop("cwd", None)
        source = args.get("resume") or args.get("fork_from") or args.get("handoff_from") or args.get("review_of")
        if not cwd and source:
            with self.changed:
                cwd = self.index.get(source, {}).get("workspace")
        if not cwd:
            raise ValueError("Provide a workspace cwd")
        ws = runtime.resolve_workspace(cwd, worktree=args.pop("worktree", None))
        if not args.get("prompt") and not args.get("images") and not source and not args.get("review_diff"):
            raise ValueError("Provide a task prompt or image")
        if sum(bool(args.get(k)) for k in ("resume", "fork_from", "handoff_from", "blind_review")) > 1:
            raise ValueError("Choose one submission mode")
        if args.get("blind_review") and (args.get("enable_host_actions") or args.get("images")):
            raise ValueError("Blind review accepts frozen evidence only")
        if not args.get("blind_review") and ("review_of" in args or "review_diff" in args):
            raise ValueError("Review evidence requires blind_review")
        objective = evidence.objective_id(args.get("objective_id"))
        with self.changed:
            rid = runtime.make_run_id()
            directory = runtime.run_dir_for(ws, rid)
            if rid in self.index or directory.exists():
                raise ValueError("Run ID already exists")
            spec = self.root / "owners" / (rid + ".submit")
            state = dict(run_id=rid, cwd=str(ws.root_path), owner_pid=None, managed=True,
                         artifact_dir=str(directory), status="running", activity="starting", revision=0,
                         objective_id=objective, started_at=now(), started_ns=time.time_ns(), updated_at=now())
            self._index(state)
            try:
                ipc.private_json(spec, dict(args=args, cwd=str(ws.cwd), state_dir=str(ws.state_dir),
                                            launcher=self.launcher))
                child = ipc.detach(HERE / "run_owner.py", self.root, rid)
            except OSError:
                spec.unlink(missing_ok=True)
                self._index(dict(state, status="failed", activity="idle", revision=1))
                raise
            state["owner_pid"] = child.pid
            self._index(state)
            return dict(views.overview(state), data_dir=str(self.root))

    def inspect(self, run_id=None, cwd=None):
        with self.changed:
            if run_id:
                self._state(run_id, cwd)
            recent = sorted(self.index.values(), key=lambda r: r.get("started_ns", 0), reverse=True)
            rows = [r for i, r in enumerate(recent) if i < 20 or r["status"] == "running" or r["run_id"] == run_id]
            for r in rows:
                if r["status"] == "running" and r["run_id"] not in self.recovering:
                    self._state(r["run_id"])
            rows = sorted((self.index[r["run_id"]] for r in rows), key=lambda r: r["status"] != "running")
            state = self._state(run_id or rows[0]["run_id"]) if rows else None
            summaries = [views.overview(self.index[r["run_id"]]) for r in rows]
        return dict(runs=summaries, selected=dict(views.detail(state), data_dir=str(self.root)) if state else None)

    def wait(self, run_id, after=0, notify_on=DEFAULT_EVENTS, timeout=None, cwd=None, *, connection=None):
        if type(after) is not int or after < 0 or not isinstance(notify_on, (tuple, list)) or not notify_on:
            raise ValueError("Invalid event cursor or notify_on")
        if not all(isinstance(key, str) and key.isidentifier() for key in notify_on):
            raise ValueError("Expected event names")
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0):
            raise ValueError("Expected a nonnegative timeout")
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.changed:
            while True:
                state = self._state(run_id, cwd)
                cwd = None
                revision = state["revision"]
                result = dict(run_id=run_id, revision=revision, run_status=state["status"], requests=[])
                if state["status"] != "running":
                    return dict(result, event="done")
                actions = _record(Path(state["artifact_dir"]), "host-actions.json")
                pending = [r for r in actions.get("requests", ()) if r["status"] == "pending"]
                if pending:
                    return dict(result, event="escalation", requests=pending)
                events = state.get("event_revisions", {})
                for key in notify_on:
                    # Escalation is level-triggered above. A resolved request
                    # must not wake a re-armed observer with an empty batch.
                    cursor = revision if key in ("progress", "milestone") else events.get(key, 0)
                    if cursor > after:
                        return dict(result, event=key)
                left = deadline - time.monotonic() if deadline is not None else 1.
                if left <= 0:
                    return dict(result, event="timeout")
                if connection and select.select([connection], [], [], 0)[0]:
                    raise ConnectionError("Observer disconnected")
                # wait() atomically releases changed. Owner signals take this same
                # lock after publication. The timed recheck also covers abrupt death.
                self.changed.wait(min(left, 1.))

    def _route(self, method, params):
        rid = params.pop("run_id")
        reconcile = method == "control" and params.get("action") == "reconcile"
        if reconcile and set(params) != {"action"}:
            raise ValueError("Reconcile accepts only run_id and action")
        with self.changed:
            state = self._state(rid, params.pop("cwd", None))
            if not state.get("managed"):
                raise ValueError("This Run is observable only")
            live = state["status"] == "running"
            if reconcile:
                if live:
                    raise ValueError("Cannot reconcile an active Run")
                if state["status"] == "unknown" or state.get("turn_pending"):
                    state = self._recover(state)
                return dict(views.overview(state), turn_pending=bool(state.get("turn_pending")),
                            last_turn_id=state.get("last_turn_id"), next_action=state.get("next_action"))
            if not live and method == "respond":
                return self._archive(state, params)
        if live:
            owner = self.root / "owners" / (rid + ".json")
            with self.changed:
                self.changed.wait_for(lambda: owner.exists() or not pid_alive(state["owner_pid"]), timeout=5)
            try:
                result = ipc.call(owner, method, dict(params, run_id=rid))
            except OSError:
                # A response can race the owner's final close. Never replay
                # control operations. Host Action replies are keyed and idempotent.
                if method == "respond":
                    with self.changed:
                        state = self._state(rid)
                        if state["status"] != "running":
                            return self._archive(state, params)
                raise
            if method == "control" and params.get("action") == "kill":
                with self.changed:
                    deadline = time.monotonic() + 15
                    while pid_alive(state["owner_pid"]) and time.monotonic() < deadline:
                        self.changed.wait(.05)
                    if pid_alive(state["owner_pid"]):
                        raise OSError("Owner cancellation requested, process exit is not yet confirmed")
                    state = self._state(rid)
                    if state.get("temp_dir") and state.get("cleanup_status") != "cleaned":
                        state = self._recover(state, reconcile=False, automatic=True)
                    result = views.overview(state)
            return result
        if method == "consult" or (method == "control" and params.get("action") == "compact"):
            from bridge.run_owner import idle_operation
            return idle_operation(state, method, params, self.launcher)
        raise ValueError("Run is no longer active")

    def _archive(self, state, params):
        ws = self._workspace(state)
        directory = Path(state["artifact_dir"])
        if not directory.is_dir():
            raise ValueError("No saved Host Actions for this Run")
        with worktree_lock(directory / "evidence.lock", wait_seconds=5):
            # A blind review may have just appended a check to this same Run.
            current = self._state(state["run_id"])

            def changed(event):
                runtime.amend_evidence(ws, current, event)
                self._index(current)

            return HostActions(directory, changed).respond(**params, terminal=True)

    def dispatch(self, method, params, connection=None):
        with self.changed:
            if self.stopping:
                raise OSError("Manager is exiting")
            self.clients += 1
            self.waiters += method == "wait"
        try:
            if method == "ping":
                return {"pid": os.getpid(), "waiters": self.waiters}
            if method == "submit":
                return self.submit(params)
            if method == "inspect":
                return self.inspect(**params)
            if method == "wait":
                return self.wait(**params, connection=connection)
            if method in ("control", "respond", "consult"):
                return self._route(method, dict(params))
            with self.changed:
                if method == "changed":
                    self._state(params["run_id"])
                    self.changed.notify_all()
                    return {}
                if method == "stop_if_idle":
                    self.stopping = self.clients == 1 and not self.active()
                    return {"stopping": self.stopping}
            raise ValueError("Unsupported manager operation")
        finally:
            with self.changed:
                self.clients -= 1
                self.waiters -= method == "wait"
                self.last_used = time.monotonic()
                self.changed.notify_all()

    def active(self):
        return any(r["status"] == "running" for r in self.index.values())

    def run(self):
        with self.changed:
            while not self.stopping:
                for entry in list(self.index.values()):
                    if (entry["status"] == "running" and entry["run_id"] not in self.recovering
                            and not pid_alive(entry.get("owner_pid"))):
                        try:
                            self._state(entry["run_id"])
                        except (OSError, ValueError, WorkflowError, KeyError):
                            self._index(dict(entry, status="unknown", activity="idle", revision=entry["revision"] + 1))
                if self.active() or self.clients:
                    self.last_used = time.monotonic()
                    self.changed.wait(.5)
                else:
                    remaining = self.last_used + self.idle - time.monotonic()
                    if remaining <= 0:
                        self.stopping = True
                    else:
                        self.changed.wait(remaining)


def serve(root, *, launcher=None, idle=None):
    root = Path(root).resolve()
    os.environ["AGY_CODEX_STATE_DIR"] = str(root)
    if idle is None:
        idle = float(os.environ.get("AGY_CODEX_IDLE_SECONDS", 600))
    if not math.isfinite(idle) or idle <= 0:
        raise ValueError("Invalid manager idle timeout")
    with worktree_lock(root / "manager.lock"):
        manager = Manager(root, launcher=launcher, idle=idle)
        with ipc.Server(root / "manager.json", manager.dispatch).running():
            manager.run()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=plugin_state_root())
    serve(parser.parse_args().data_dir)
