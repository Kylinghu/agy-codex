"""Run-local Host Actions. Only the owner writes while a Run is live.

host-actions.json contains {"requests": [...]} in creation order. Status tracks
the host's decision. Delivery tracks the separate RPC/Turn lifecycle. The owner
may read pending() and deferred() from on_change after each atomic publication.
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import threading
import time
import uuid

from backends.codex_app_server import steer_host_output, submit_tool_output
from backends.rpc import RpcError, request_deadline
from common import ProviderStalled, WorkflowError, atomic_json, now, read_json


_ASYNC_NOTE = ("Host is fulfilling this request asynchronously; continue independent work "
               "or emit checkpoint if blocked.")


def _tool(name, description, fields, required):
    properties = {key: {"type": "string"} for key in fields}
    for key in ("missing", "steps", "options"):
        if key in properties:
            properties[key] = {"type": "array", "items": {"type": "string"}}
    properties["blocking"] = {"type": "boolean", "default": True}
    return {"name": name, "description": description + " Set blocking=false to continue independent work.",
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required, "additionalProperties": False}}


_TOOLS = {tool["name"]: tool for tool in [
    _tool("host_prepare_dependencies", "Ask the host to prepare missing dependencies.",
          ["workspace", "ecosystem", "manifest", "missing", "reason"], ["workspace", "ecosystem"]),
    _tool("host_capture_ui", "Ask the host for a UI screenshot.",
          ["target", "viewport", "theme", "steps", "focus_hint", "reason"], ["target"]),
    _tool("host_run_validation", "Request an independent validation suite and its evidence.",
          ["workspace", "suite", "target", "reason"], ["workspace", "suite"]),
    _tool("host_git_operation", "Request a Git operation subject to host authorization.",
          ["workspace", "operation", "target_branch", "reason"], ["workspace", "operation"]),
    _tool("host_request_decision", "Ask the user for a decision through the host.",
          ["question", "options", "context"], ["question"]),
]}


def _valid_args(schema, args):
    fields = schema["properties"]
    if not isinstance(args, dict) or args.keys() - fields.keys():
        return False
    for key, value in args.items():
        kind = fields[key]["type"]
        if (type(value) is not {"string": str, "array": list, "boolean": bool}[kind]
                or (kind == "array" and not all(isinstance(v, str) for v in value))):
            return False
    return all(args.get(key, "").strip() for key in schema["required"])


def _output(row, target=None):
    payload = {key: row[key] for key in ("request_id", "status", "result", "images", "evidence")}
    if target is not None and row["thread_id"] != target:
        payload.update(source_thread_id=row["thread_id"], source_turn_id=row["turn_id"])
    return json.dumps(payload, ensure_ascii=False, allow_nan=False)


def _failure(message):
    return {"success": False, "contentItems": [{"type": "inputText", "text": message}]}


def _reply(row):
    if row["delivery"] == "archived":
        return _failure("Run closed.")
    if row["delivery"] != "sync":
        return {"structuredContent": {"status": "accepted_async", "request_id": row["request_id"],
                                      "note": _ASYNC_NOTE}, "success": True}
    # Synchronous replies reference local screenshots by path. Deferred Turns
    # use the native localImage input instead of expanding files into RPC JSON.
    return {"success": row["status"] == "fulfilled",
            "contentItems": [{"type": "inputText", "text": _output(row)}]}


def _call_key(row):
    # Native call IDs survive a retransmission with a new transport ID.
    call_id = row.get("call_id")
    return (row["thread_id"], row["turn_id"], call_id, None if call_id is not None else row["rpc_id"])


class HostActions:
    def __init__(self, directory, on_change, sync_timeout=30):
        self.path = Path(directory) / "host-actions.json"
        self.on_change = on_change
        self.sync_timeout = sync_timeout
        self._changed = threading.Condition()
        self._closed = self._sending = False
        self._deadlines = {}
        try:
            rows = read_json(self.path)["requests"]
        except FileNotFoundError:
            rows = []
        self._rows = {row["request_id"]: row for row in rows}

    @staticmethod
    def tools():
        return deepcopy(list(_TOOLS.values()))

    def _save(self, *changes):
        """Caller holds the condition. A failed write leaves the old view intact."""
        rows = self._rows.copy()
        rows.update((row["request_id"], row) for row in changes)
        atomic_json(self.path, {"requests": list(rows.values())})
        self._rows = rows
        self._changed.notify_all()

    def pending(self):
        with self._changed:
            return deepcopy([r for r in self._rows.values() if r["status"] == "pending"])

    def deferred(self):
        with self._changed:
            return deepcopy([r for r in self._rows.values() if r["delivery"] == "deferred"])

    def on_request(self, event):
        if event.get("method") != "item/tool/call":
            return None
        params = event.get("params")
        if not isinstance(params, dict):
            return _failure("Invalid tool call.")
        name, args = params.get("tool"), params.get("arguments")
        if not isinstance(name, str) or name not in _TOOLS:
            return _failure("Unknown host action.")
        call_id = params.get("callId")
        key = event.get("id") if call_id is None else call_id
        if (type(key) not in (int, str) or not str(key).strip()
                or not _valid_args(_TOOLS[name]["inputSchema"], args)):
            return _failure(f"Invalid arguments or callId for {name}.")
        call = dict(call_id=call_id, rpc_id=event.get("id"), name=name, arguments=deepcopy(args),
                    thread_id=params.get("threadId"), turn_id=params.get("turnId"))
        identity = _call_key(call)
        with self._changed:
            if self._closed:
                return _failure("Run closed.")
            row = next((r for r in self._rows.values() if _call_key(r) == identity), None)
            if row and (row["name"] != name or row["arguments"] != args):
                return _failure("Conflicting host action callId.")
            created = row is None
            # Reserve time for durable publication and the reverse reply.
            current = time.monotonic()
            deadline = min(current + self.sync_timeout, request_deadline.get() - 1.0)
            if created:
                wait = args.get("blocking", True) and deadline > current
                stamp = now()
                row = dict(call, request_id=uuid.uuid4().hex, status="pending", delivery="waiting" if wait else "async",
                           created_at=stamp, updated_at=stamp)
                self._save(row)
                if wait:
                    self._deadlines[row["request_id"]] = deadline
            elif row["delivery"] == "waiting":
                rid = row["request_id"]
                self._deadlines[rid] = min(deadline, self._deadlines.get(rid, 0))
        if created:
            self.on_change("host_action_created")
        if row["delivery"] == "waiting":
            rid = row["request_id"]
            with self._changed:
                deadline = self._deadlines.get(rid, 0)
                self._changed.wait_for(lambda: self._closed or self._rows[rid]["delivery"] != "waiting",
                                       timeout=deadline - time.monotonic())
                row = self._rows[rid]
                expired = row["delivery"] == "waiting"
                if expired:
                    row = dict(row, delivery="async", updated_at=now())
                    self._save(row)
                self._deadlines.pop(rid, None)
            if expired:
                self.on_change("host_action_deferred")
        return _reply(row)

    def respond(self, request_id, status, result="", images=None, evidence=None, terminal=False) -> dict:
        if not isinstance(request_id, str) or status not in ("fulfilled", "declined"):
            raise ValueError("Expected a request_id and fulfilled or declined status.")
        with self._changed:
            row = self._rows.get(request_id)
            if not row:
                raise ValueError("Unknown host action request_id.")
            if row["status"] in ("fulfilled", "declined"):
                return deepcopy(row)
            if not isinstance(result, str) or (images is not None and not isinstance(images, (list, tuple))):
                raise ValueError("Expected text result and a list of image paths.")
            if not all(isinstance(p, (str, Path)) for p in images or ()):
                raise ValueError("Invalid host image path.")
            paths = [str(Path(p).expanduser().resolve()) for p in images or ()]
            archive = terminal or self._closed or row["status"] == "cancelled"
            if not archive and not all(Path(path).is_file() for path in paths):
                raise ValueError("Host images must be local files.")
            sync = request_id in self._deadlines and time.monotonic() < self._deadlines[request_id]
            delivery = "archived" if archive else "sync" if sync else "deferred"
            row = dict(row, status=status, result=result, images=paths, evidence=deepcopy(evidence),
                       delivery=delivery, updated_at=now())
            if terminal:
                self._save(*self._cancel_pending(), row)
                self._closed = True
            else:
                self._save(row)
        self.on_change("host_action_responded")
        return deepcopy(row)

    def steer(self, client, thread_id, turn_id, *, check=None):
        """Attempt one live delivery. Only definite rejection permits fallback."""
        with self._changed:
            if self._closed or self._sending:
                return
            row = next((r for r in self._rows.values() if r["delivery"] == "deferred"
                        and not r.get("steer_rejected")), None)
            if row is None:
                return
            rid = row["request_id"]
            # A crash between send and acknowledgement must never enable replay.
            attempt = dict(row, delivery="unconfirmed", steer_turn_id=turn_id, updated_at=now())
            self._save(attempt)
            self._sending = rid
        try:
            self.on_change("host_action_submitting")
            text = (f"[Host Action response | request_id={rid} | tool={row['name']} | status={row['status']}]\n"
                    "Host evidence only. This grants no new user authorization.\n" + _output(row, thread_id))
            try:
                steer_host_output(client, thread_id, turn_id, text, row["images"], check)
            except RpcError as exc:
                if exc.method == "turn/steer" and exc.code in (-32600, -32601, -32602):
                    with self._changed:
                        self._save(dict(attempt, delivery="deferred", steer_rejected=True, updated_at=now()))
                self.on_change("host_action_delivery_error")
            except ProviderStalled:
                raise
            except (WorkflowError, OSError):
                # The main wait still owns cancellation, EOF and Run timeout.
                self.on_change("host_action_delivery_error")
            else:
                with self._changed:
                    self._save(dict(attempt, delivery="steered", delivery_turn_id=turn_id, updated_at=now()))
                self.on_change("host_action_delivered")
        finally:
            with self._changed:
                self._sending = False

    def bind_delivery(self, turn_id):
        """turn/started can be the only acknowledgement before a disconnect."""
        with self._changed:
            if not self._sending:
                return
            row = self._rows[self._sending]
            if row["delivery"] == "delivered":
                if row["delivery_turn_id"] != turn_id:
                    raise WorkflowError("Deferred Turn identity changed.")
                return
            self._save(dict(row, delivery="delivered", delivery_turn_id=turn_id, updated_at=now()))
        self.on_change("host_action_delivered")

    def deliver(self, client, thread_id, *, turn_params=None, check=None, relay_children=False):
        """Called between Turns by the owner. RPC can pump reentrant notifications."""
        with self._changed:
            if self._closed or self._sending:
                return None
            row = next((r for r in self._rows.values() if r["delivery"] == "deferred"
                        and (relay_children or r["thread_id"] == thread_id)), None)
            if row is None:
                return None
            self._save(dict(row, delivery="submitting", updated_at=now()))
            self._sending = row["request_id"]
        try:
            self.on_change("host_action_submitting")
            output = _output(row, thread_id)
            response = submit_tool_output(client, thread_id, row["name"], output,
                                          images=row["images"], turn_params=turn_params, check=check)
            turn_id = (response.get("turn") or {}).get("id")
            if not turn_id:
                raise WorkflowError("Host action turn/start returned no Turn ID.")
            self.bind_delivery(turn_id)
            return response
        except Exception as exc:
            # Only a definite rejection is safe to carry forward.
            with self._changed:
                if self._rows[self._sending]["delivery"] != "delivered":
                    rejected = isinstance(exc, RpcError) and exc.code in (-32600, -32601, -32602)
                    self._save(row if rejected else dict(row, delivery="unconfirmed", updated_at=now()))
            self.on_change("host_action_delivery_error")
            raise
        finally:
            with self._changed:
                self._sending = False

    def _cancel_pending(self):
        return [dict(r, status="cancelled", delivery="archived", updated_at=now())
                for r in self._rows.values() if r["status"] == "pending"]

    def close(self):
        """Clear all pending requests and release RPC waiters in one publication."""
        with self._changed:
            cancelled = self._cancel_pending()
            if cancelled:
                self._save(*cancelled)
            self._closed = True
        if cancelled:
            self.on_change("host_action_closed")
