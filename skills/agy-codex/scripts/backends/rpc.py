"""Multiplexed Codex App Server stdio transport (one JSON object per line)."""
from __future__ import annotations

from contextvars import ContextVar
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

from common import VERSION, Interrupted, WorkflowError
from platform_windows import WindowsJob, gated_command, hidden_subprocess_kwargs, stop_process


# Absolute watchdog limit for the current reverse callback. Run grace cannot
# extend an already armed timer. Keep this metadata off the wire and trace.
request_deadline = ContextVar("request_deadline", default=float("inf"))


class StartupUnavailable(WorkflowError):
    """Initialization failed before any Thread/Turn request was submitted."""


class RpcError(WorkflowError):
    def __init__(self, method, error):
        self.method = method
        self.code = error.get("code")
        self.message = str(error.get("message", "RPC error"))
        self.data = error.get("data")
        super().__init__(f"{method}: {self.code}: {self.message}")


_NOISY = {"turn/diff/updated", "item/commandExecution/outputDelta"}
_MILESTONES = {
    "error", "thread/started", "thread/status/changed", "thread/tokenUsage/updated",
    "account/rateLimits/updated", "turn/started", "turn/completed",
    "item/started", "item/completed", "serverRequest/resolved", "model/rerouted",
}


def should_trace(event, trace="normal"):
    """Select replay events, excluding auth notifications and raw RPC exchanges."""
    method = event.get("method")
    if not method:
        return "server_request" in event
    if "id" in event or (method.startswith("account/") and method != "account/rateLimits/updated"):
        return False
    if trace == "minimal":
        return method in _MILESTONES
    return trace == "full" or method not in _NOISY


def _wire(message):
    return (json.dumps(message, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")


class Client:
    """The entering thread owns notify(), pumped by call/wait/drain_notifications.

    Other callers have private response mailboxes. The reader never invokes user
    code. on_request runs independently and returns a result body (None delegates
    to the default deny/unsupported policy). It may itself call the server.
    """

    request_timeout = 30.0

    def __init__(self, cwd, launcher, directory, *, requested=None, timeout=900,
                 cancel=None, on_pid=None, extra_env=None, trace="normal",
                 opt_out_notification_methods=None, on_request=None):
        if trace not in ("normal", "full", "minimal"):
            raise ValueError(f"Unknown RPC trace mode: {trace}")
        self.cwd = Path(cwd)
        self.directory = Path(directory)
        self.argv = [*launcher, "app-server", "--listen", "stdio://"]
        provider = (requested or {}).get("model_provider")
        if provider:
            self.argv += ["-c", "model_provider=" + json.dumps(provider)]
        self.deadline = time.monotonic() + (timeout or 900)
        self.cancel = cancel or threading.Event()
        self.on_pid = on_pid
        self.extra_env = dict(extra_env or {})
        self.trace_mode = trace
        self.capabilities = {"experimentalApi": True}
        if opt_out_notification_methods is not None:
            self.capabilities["optOutNotificationMethods"] = list(opt_out_notification_methods)
        self.on_request = on_request
        self.notify = lambda event: None
        self.incoming = queue.SimpleQueue()
        self.outgoing = queue.SimpleQueue()
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._owner = threading.current_thread()
        self.seq = 0
        self.pending = {}
        self._deferred = {}
        self._requests = {}
        self._failure = None
        self._closed = False
        self.p = self.reader = self.writer = self.err = self.trace = None

    def __enter__(self):
        if self.cancel.is_set():
            raise Interrupted("App Server canceled before process startup.")
        self._owner = threading.current_thread()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.err = (self.directory / "app-server.stderr.log").open("wb")
        initializing = False
        try:
            gated = os.name == "nt"
            argv = gated_command(self.argv) if gated else self.argv
            opts = hidden_subprocess_kwargs() if gated else {"start_new_session": True}
            if gated:
                opts["creationflags"] = opts.get("creationflags", 0) | subprocess.CREATE_NEW_PROCESS_GROUP
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            env.update(self.extra_env)
            self.p = subprocess.Popen(argv, cwd=self.cwd, env=env, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=self.err, **opts)
            if gated:
                self.p._superagent_job = WindowsJob(self.p)
            if self.on_pid:
                self.on_pid(self.p.pid, True)
            self.trace = (self.directory / "rpc.jsonl").open("a", encoding="utf-8", newline="\n")
            self.reader = threading.Thread(target=self._read, name="rpc-reader", daemon=True)
            self.writer = threading.Thread(target=self._write, args=(gated,), name="rpc-writer", daemon=True)
            self.reader.start()
            self.writer.start()
            initializing = True
            info = {"name": "agy-codex", "version": VERSION}
            try:
                self.call("initialize", {"clientInfo": info, "capabilities": self.capabilities}, timeout=20)
            except RpcError as exc:
                message = exc.message.lower()
                fields = ("capabilities", "experimentalapi", "optoutnotificationmethods")
                invalid_params = exc.code == -32602 or (exc.code == -32600 and "invalid request" in message)
                if not invalid_params and not any(k in message for k in fields):
                    raise
                self.capabilities = {}
                self.call("initialize", {"clientInfo": info}, timeout=20)
            self.send({"method": "initialized", "params": {}})
            return self
        except (Exception, KeyboardInterrupt) as exc:
            self.close()
            if isinstance(exc, (Interrupted, KeyboardInterrupt)) or (self.p is not None and not initializing):
                raise
            raise StartupUnavailable(str(exc)) from exc

    def _fail(self, message):
        with self._lock:
            if self.stop.is_set():
                return
            self._failure = message
            self.stop.set()
            self.outgoing.put(None)
            for inbox in {self.incoming, *self.pending.values()}:
                inbox.put(None)
            for timer in self._requests.values():
                timer.cancel()
            self._requests.clear()

    def _read(self):
        try:
            for raw in self.p.stdout:
                if self.stop.is_set():
                    return
                event = json.loads(raw)
                if not isinstance(event, dict):
                    raise ValueError("Invalid App Server JSON-RPC object.")
                if "id" in event and type(event["id"]) not in (str, int):
                    raise ValueError("Invalid App Server request ID.")
                if "method" not in event:
                    with self._lock:
                        target = self.pending.get(event["id"])
                        if target is not None:  # Late replies to abandoned calls are harmless.
                            target.put(event)
                    continue
                if "id" in event:
                    self._server_request(event)
                    record = {"server_request": event["method"], "id": event["id"]}
                else:
                    if event["method"] == "serverRequest/resolved":
                        with self._lock:
                            timer = self._requests.pop(event["params"]["requestId"], None)
                            if timer:
                                timer.cancel()
                    record = event
                if should_trace(record, self.trace_mode):
                    self.trace.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
                    self.trace.flush()
                self.incoming.put(event)
        except Exception as exc:
            self._fail(f"App Server reader failed: {exc}")
        finally:
            self._fail("App Server transport closed before the requested result.")

    def _write(self, gated):
        try:
            if gated:
                self.p.stdin.write(b"1")
                self.p.stdin.flush()
            while not self.stop.is_set():
                entry = self.outgoing.get()
                if entry is None:
                    return
                rid, limit, raw = entry
                if rid is not None:
                    # A queued request is revocable until the writer starts I/O.
                    # Once writing begins the server may already have acted.
                    with self._lock:
                        if (rid not in self.pending or self.cancel.is_set() or self.stop.is_set()
                                or time.monotonic() >= min(limit, self.deadline)):
                            continue
                self.p.stdin.write(raw)
                self.p.stdin.flush()
        except (OSError, ValueError) as exc:
            self._fail(f"App Server writer failed: {exc}")

    def send(self, message, *, limit=float("inf")):
        raw = _wire(message)
        with self._lock:
            if self._failure:
                raise WorkflowError(self._failure)
            self.outgoing.put((message.get("id") if "method" in message else None, limit, raw))

    def _server_request(self, event):
        rid, method = event["id"], event["method"]
        handler = self.on_request

        def reply(**fields):
            body = _wire({"id": rid, **fields})
            with self._lock:
                if self._requests.get(rid) is not timer:
                    return  # Already resolved, timed out or closed.
                timer.cancel()
                del self._requests[rid]
                if self.cancel.is_set():
                    body = _wire({"id": rid, "error": {"code": -32800, "message": "Request canceled"}})
                self.outgoing.put((None, None, body))

        def invoke():
            token = request_deadline.set(limit)
            try:
                result = handler(event) if handler and not self.cancel.is_set() else None
                if result is not None:
                    reply(result=result)
                elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                    reply(result={"decision": "decline"})
                elif method == "item/permissions/requestApproval":
                    reply(result={"permissions": {}})
                else:
                    reply(error={"code": -32601, "message": "Unsupported server request"})
            except Exception:
                reply(error={"code": -32603, "message": "Server request handler failed"})
            finally:
                request_deadline.reset(token)

        current = time.monotonic()
        limit = min(self.deadline, current + self.request_timeout)
        duration = max(0.0, limit - current)
        timer = threading.Timer(duration, reply, kwargs={"error": {"code": -32000, "message": "Handler timeout"}})
        timer.daemon = True
        with self._lock:
            if self.stop.is_set():
                return
            self._requests[rid] = timer
        if handler:
            timer.start()
            threading.Thread(target=invoke, name="rpc-request", daemon=True).start()
        else:
            invoke()

    def _remaining(self, limit):
        if self.cancel.is_set():
            raise Interrupted("App Server canceled; inspect the saved Thread before continuing.")
        remaining = min(limit, self.deadline) - time.monotonic()
        if remaining <= 0:
            raise Interrupted("App Server RPC/Turn timeout; inspect the saved Thread before continuing.")
        return min(remaining, 0.05)

    def _pump(self, timeout):
        """Consume one owner message, preserving wire order even for nested calls."""
        try:
            event = self.incoming.get(timeout=timeout)
        except queue.Empty:
            if self._failure:
                raise WorkflowError(self._failure)
            return False
        if event is None:
            raise WorkflowError(self._failure)
        if isinstance(event, bytes):
            event = json.loads(event)
        if "method" in event:
            self.notify(event)
        else:
            with self._lock:
                if self.pending.get(event["id"]) is self.incoming:
                    self._deferred[event["id"]] = event
        return True

    def drain_notifications(self):
        """Dispatch queued events on the owner thread without waiting for new ones."""
        if threading.current_thread() is not self._owner:
            raise WorkflowError("Only the Client owner can dispatch notifications.")
        for _ in range(self.incoming.qsize()):
            if not self._pump(0):
                break

    def call(self, method, params, timeout=None, check=None):
        limit = time.monotonic() + timeout if timeout is not None else float("inf")
        self._remaining(limit)
        owner = threading.current_thread() is self._owner
        inbox = self.incoming if owner else queue.SimpleQueue()
        with self._lock:
            self.seq += 1
            rid = self.seq
            self.pending[rid] = inbox
        try:
            self.send({"id": rid, "method": method, "params": params}, limit=limit)
            while True:
                if owner and rid in self._deferred:
                    event = self._deferred.pop(rid)
                    break
                if check:
                    check()
                remaining = self._remaining(limit)
                if owner:
                    self._pump(remaining)
                else:
                    try:
                        event = inbox.get(timeout=remaining)
                    except queue.Empty:
                        continue
                    if event is None:
                        raise WorkflowError(self._failure)
                    break
            if "error" in event:
                if not isinstance(event["error"], dict):
                    raise WorkflowError("Invalid App Server RPC error.")
                raise RpcError(method, event["error"])
            if "result" not in event:
                raise WorkflowError("RPC response is missing result.")
            return event["result"]
        finally:
            with self._lock:
                del self.pending[rid]
                if owner:
                    self._deferred.pop(rid, None)

    def wait(self, predicate, tick=None, timeout=None):
        limit = time.monotonic() + timeout if timeout is not None else float("inf")
        next_tick = 0
        while not predicate():
            # Disk-backed inbox polling must not run once per output delta.
            if tick and not self.cancel.is_set() and time.monotonic() >= next_tick:
                tick()
                next_tick = time.monotonic() + 0.05
                if predicate():
                    return
            remaining = self._remaining(limit)
            if threading.current_thread() is self._owner:
                self._pump(remaining)
            elif self.stop.wait(remaining):
                raise WorkflowError(self._failure)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._fail("App Server transport closed before the requested result.")
        try:
            if self.p:
                stop_process(self.p)
                for thread in (self.reader, self.writer):
                    if thread and thread.ident is not None:
                        thread.join(timeout=2)
                self.p.stdin.close()
                self.p.stdout.close()
                if self.on_pid:
                    self.on_pid(self.p.pid, False)
        finally:
            if self.trace:
                self.trace.close()
            if self.err:
                self.err.close()

    def __exit__(self, *_):
        self.close()
