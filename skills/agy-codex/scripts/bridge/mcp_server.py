#!/usr/bin/env python3
"""MCP stdio adapter. Runs and their lifetimes belong to the manager."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
from bridge import manager
from bridge.actions import HostActions
from common import VERSION
from platform_windows import plugin_state_root


PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PANEL_URI = "ui://agy-codex/panel.html"
PANEL_PATH = Path(__file__).with_name("panel.html")
PANEL_MIME = "text/html;profile=mcp-app"
AGY_UI = "com.google.antigravity/ui"
MAX_RESULT_BYTES = 1024 * 1024
MAX_TEXT_BYTES = 4096
MAX_HTML_BYTES = 10 * 1024 * 1024
MAX_FRAME_BYTES = 8 * 1024 * 1024


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _size(value):
    return len(_json(value).encode("utf-8"))


def _metrics(row):
    usage = row.get("usage") or {}
    total = usage.get("observed_total") or usage
    children = usage.get("descendant_threads") or {}
    counts = {"input_m": total.get("input_tokens"), "cached_m": total.get("cached_input_tokens"),
              "output_m": total.get("output_tokens"), "subagent_input_m": children.get("input_tokens")}
    tokens = {key: round(n / 1_000_000, 4) for key, n in counts.items() if type(n) is int}
    if tokens:
        yield "usage", tokens

    context = (row.get("progress") or {}).get("context") or row.get("context") or {}
    ratio = context.get("estimated_utilization")
    if type(ratio) in (int, float):
        yield "context", {"context_pct": round(100 * ratio, 1)}

    quota = row.get("quota") or {}
    if row.get("quota_applies", quota.get("quota_applies")) is False:
        yield "quota", {"quota_applies": False}
    else:
        windows = {}
        for window, prefix in (("primary", "quota"), ("secondary", "secondary")):
            used = quota.get(window + "_used_percent")
            if type(used) not in (int, float):
                continue
            windows[prefix + "_used_pct"] = used
            observed = quota.get(window + "_observed_at", quota.get("observed_at"))
            if type(observed) in (int, float):
                windows[prefix + "_age_s"] = max(0, int(time.time() - observed))
        if windows:
            yield "quota", windows

    keys = ("subagent_effort", "max_subagents")
    for key in keys:
        if row.get(key) is not None:
            yield key, row[key]
    sources = row.get("provenance") or {}
    if any(key in sources for key in keys):
        yield "provenance", {key: sources[key] for key in keys if key in sources}
    if isinstance(row.get("spawn_efforts"), dict):
        yield "spawn_efforts", row["spawn_efforts"]


def _summary(data):
    """Keep handles first. Logs, evidence and full arguments belong in structuredContent."""
    row = data.get("selected") or data
    summary = {}
    if "runs" in data:
        summary["run_count"] = len(data["runs"])
    for key in ("run_id", "request_id", "status", "activity", "revision", "thread_id", "id",
                "turn_id", "last_turn_id", "sourceTurnId", "responseId", "action", "delivery", "turn_pending",
                "pending_actions", "async_host_actions", "objective_id"):
        if key in row and _size(row[key]) <= 1024 and _size({**summary, key: row[key]}) <= MAX_TEXT_BYTES:
            summary[key] = row[key]
    for key, value in _metrics(row):
        if _size({**summary, key: value}) <= MAX_TEXT_BYTES:
            summary[key] = value
    requests = []
    for req in row.get("requests", []):
        if req.get("status") == "pending":
            item = {k: req[k] for k in ("request_id", "name", "status") if k in req}
            if _size({**summary, "requests": requests + [item]}) > MAX_TEXT_BYTES - 128:
                break
            requests.append(item)
    if requests:
        summary["requests"] = requests
    if data.get("runs"):
        # Text-only clients also need a way to select another Run.
        ids = [r["run_id"] for r in data["runs"][:10] if "run_id" in r]
        if _size({**summary, "run_ids": ids}) <= MAX_TEXT_BYTES - 256:
            summary["run_ids"] = ids
    for key in ("error", "failure_reason", "next_action", "workspace", "data_dir", "message", "text", "answer",
                "result", "last_message", "file_counts"):
        if key not in row:
            continue
        value = row[key]
        if isinstance(value, str):
            excerpt = value[:2048]
            while excerpt:
                preview = excerpt if excerpt == value else excerpt + "…"
                if _size({**summary, key: preview}) <= MAX_TEXT_BYTES:
                    summary[key] = preview
                    break
                excerpt = excerpt[:len(excerpt) // 2]
        elif _size({**summary, key: value}) <= MAX_TEXT_BYTES:
            summary[key] = value
    return summary


def tool_result(data, *, error=False):
    summary = _summary(data)
    result = {"content": [{"type": "text", "text": _json(summary)}],
              "structuredContent": data, "isError": error}
    # Measure the serialized CallToolResult, including the escaped text and wrapper.
    if _size(result) >= MAX_RESULT_BYTES:
        reduced = {"truncated": True, **summary}
        if "selected" in data:
            selected = summary if data["selected"] else None
            reduced = {"truncated": True, "selected": selected, "runs": [selected] if selected else []}
        result["structuredContent"] = reduced
    return result


def _tool(name, description, properties, required=(), *, meta=None):
    schema = {"type": "object", "properties": properties, "required": list(required),
              "additionalProperties": False}
    result = {"name": name, "description": description, "inputSchema": schema}
    if meta:
        result["_meta"] = meta
    return result


def _choice(values):
    return {"type": "string", "enum": list(values)}


STRING = {"type": "string"}
ID = {"type": "string", "minLength": 1}
BOOL = {"type": "boolean"}
POSITIVE = {"type": "integer", "minimum": 1}
PATHS = {"type": "array", "items": ID}
RUN = {"run_id": ID}
CONTROL = {"action": _choice(("steer", "queue", "interrupt", "kill", "compact", "reconcile")), "text": STRING, "images": PATHS}
SUBMIT = {
    "cwd": ID, "prompt": STRING, "resume": ID, "handoff_from": ID, "fork_from": ID,
    "blind_review": BOOL, "review_of": ID, "review_diff": STRING,
    "worktree": ID, "images": PATHS, "profile": _choice(config.PROFILES),
    "sandbox": _choice(config.SANDBOX_MODES), "network": _choice(config.NETWORK_MODES),
    "enable_host_actions": BOOL,
    "trace": _choice(config.TRACE_MODES), "model": ID, "effort": ID, "provider": ID, "tier": ID,
    "timeout": {**POSITIVE, "description": "Seconds. Explicit timeout > effort > profile. Omit unless required "
                                           "to avoid overriding deep-build or persistent budgets."},
    "objective_id": ID, "max_subagents": POSITIVE, "subagent_effort": ID,
}
RESPOND = {**RUN, "request_id": ID, "status": _choice(("fulfilled", "declined")),
           "result": STRING, "images": PATHS, "evidence": {"type": "object"}}
ENTRYPOINT = {"ui": {"resourceUri": PANEL_URI},
              AGY_UI: {"entrypoints": [
                  {"type": "aux_pane", "title": "AGY Codex", "hideFloatingComposer": True},
                  {"type": "global", "title": "AGY Codex"}]}}
TOOLS = [
    _tool("codex_submit", "Start a background Run. "
          'For routine heavy builds use effort="high", subagent_effort="medium", max_subagents=3. '
          "Reserve persistent for complex architecture or hard root causes. "
          "Choose at most one continuation source. "
          "For blind review supply review_of or frozen review_diff text.", SUBMIT),
    _tool("codex_inspect", "List Runs and inspect the selected Run, including usage, quota, "
          "spawn efforts and pending Host Actions.",
          RUN, meta=ENTRYPOINT),
    _tool("codex_control", "Steer, queue, interrupt, kill or compact a Run. "
          "For an inactive unknown or turn_pending Run use reconcile with run_id only, without replay.", {**RUN, **CONTROL},
          ("run_id", "action")),
    _tool("codex_respond", "Return a Host Action result after checking authority and side effects. "
          "Async evidence is sent immediately via turn/steer during an active Turn.",
          RESPOND, ("run_id", "request_id", "status")),
    _tool("codex_consult", "Ask a question about a persisted Thread without adding a Turn.",
          {**RUN, "question": ID, "effort": ID, "allow_in_progress": BOOL},
          ("run_id", "question")),
    _tool("panel_snapshot", "Refresh the AGY Codex side panel.", RUN, meta={"ui": {"visibility": ["app"]}}),
    _tool("panel_action", "Refresh, control a Run or answer a pending Host Action.",
          {**RESPOND, **CONTROL, "action": _choice(("refresh", "steer", "queue", "interrupt", "kill", "respond"))},
          ("action",),
          meta={"ui": {"visibility": ["app"]}}),
]
RESOURCE = {"uri": PANEL_URI, "name": "AGY Codex", "mimeType": PANEL_MIME,
            "_meta": {"ui": {"prefersBorder": False}}}


def _validate(schema, args):
    for key in schema["required"]:
        if key not in args:
            raise ValueError(f"Missing {key}")
    types = {"string": str, "integer": int, "boolean": bool, "object": dict, "array": list}
    for key, value in args.items():
        field = schema["properties"].get(key)
        if not field:
            raise ValueError(f"Unknown argument: {key}")
        if (type(value) is not types[field["type"]]
                or ("enum" in field and value not in field["enum"])
                or ("minimum" in field and value < field["minimum"])
                or ("minLength" in field and not value.strip())
                or ("items" in field and not all(isinstance(p, str) and p.strip() for p in value))):
            raise ValueError(f"Invalid {key}")


def _panel_action(data_dir, args):
    action = args.pop("action")
    if action == "refresh":
        if args.keys() - {"run_id"}:
            raise ValueError("Unexpected refresh arguments")
        return manager.request(data_dir, "inspect", args)
    run_id = args.get("run_id")
    if not run_id:
        raise ValueError("Missing run_id")
    if action != "respond":
        if args.keys() - {"run_id", "text", "images"} or (args.get("images") and action != "steer"):
            raise ValueError("Unexpected control arguments")
        return manager.request(data_dir, "control", dict(args, action=action))
    request_id = args.get("request_id")
    if not request_id or "status" not in args or "text" in args:
        raise ValueError("Expected request_id, status and optional result")
    # Bind the reply to the manager's pending action, never to a caller-supplied name.
    selected = manager.request(data_dir, "inspect", {"run_id": run_id}).get("selected")
    allowed = {tool["name"] for tool in HostActions.tools()}
    if not selected or selected.get("run_id") != run_id or not any(
        req.get("request_id") == request_id and req.get("status") == "pending"
        and req.get("name") in allowed for req in selected.get("requests", ())
    ):
        raise ValueError("No matching pending Host Action")
    return manager.request(data_dir, "respond", args)


def call_tool(data_dir, tool, arguments):
    _validate(tool["inputSchema"], arguments)
    args = dict(arguments)
    name = tool["name"]
    if name == "codex_control" and args["action"] == "reconcile" and args.keys() - {"run_id", "action"}:
        raise ValueError("reconcile accepts only run_id and action")
    if name == "panel_action":
        return _panel_action(data_dir, args)
    if name == "codex_submit":
        if not args:
            return manager.request(data_dir, "inspect", {})
        if "cwd" in args or args.keys().isdisjoint({"resume", "fork_from", "handoff_from", "review_of"}):
            args["cwd"] = str(Path(args.get("cwd", ".")).expanduser().resolve())
        if args.get("sandbox") == "danger-full-access":
            cfg = config.load(Path(args.get("cwd", ".")))
            if cfg.get("sandbox") != "danger-full-access":
                raise ValueError("danger-full-access requires sandbox='danger-full-access' in AGY Codex config.json")
    method = "inspect" if name == "panel_snapshot" else name.removeprefix("codex_")
    return manager.request(data_dir, method, args)


def _error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


class Server:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.protocol = None

    def handle(self, message):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)
                or ("id" in message and type(message["id"]) not in (int, str))):
            return _error(None, -32600, "Invalid request")
        # Notifications never perform tool calls, including malformed calls without an id.
        if "id" not in message:
            return None
        rid, method = message["id"], message["method"]
        params = message.get("params", {})
        if not isinstance(params, dict):
            return _error(rid, -32602, "Expected an object for params")
        if method == "ping":
            result = {}
        elif method == "initialize":
            version = params.get("protocolVersion")
            caps = params.get("capabilities", {})
            if not isinstance(version, str) or not isinstance(caps, dict):
                return _error(rid, -32602, "Invalid initialization parameters")
            if self.protocol:
                return _error(rid, -32600, "Already initialized")
            self.protocol = version if version in PROTOCOLS else PROTOCOLS[0]
            result = {"protocolVersion": self.protocol, "serverInfo": {"name": "agy-codex", "version": VERSION},
                      "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}}}
        elif not self.protocol:
            return _error(rid, -32002, "Initialize first")
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            tool = next((t for t in TOOLS if t["name"] == params.get("name")), None)
            args = params.get("arguments", {})
            if not tool or not isinstance(args, dict):
                return _error(rid, -32602, "Unknown tool or invalid arguments")
            try:
                result = tool_result(call_tool(self.data_dir, tool, args))
            except ValueError as exc:
                result = tool_result({"error": str(exc)}, error=True)
            except OSError as exc:
                result = tool_result({"error": str(exc) or "Manager unavailable",
                                      "next_action": "Reconnect and inspect before repeating a write."}, error=True)
        elif method == "resources/list":
            result = {"resources": [RESOURCE]}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "resources/read":
            if params.get("uri") != PANEL_URI:
                return _error(rid, -32002, "Resource not found")
            path = Path(os.environ.get("AGY_CODEX_PANEL_HTML") or PANEL_PATH)
            try:
                with path.open("rb") as stream:
                    raw = stream.read(MAX_HTML_BYTES + 1)
                if len(raw) > MAX_HTML_BYTES:
                    return _error(rid, -32002, "Panel HTML exceeds 10 MiB")
                html = raw.decode("utf-8")
            except (ValueError, OSError):
                return _error(rid, -32002, "Panel HTML unavailable")
            result = {"contents": [{**RESOURCE, "text": html}]}
        else:
            return _error(rid, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": rid, "result": result}


def _invalid_constant(value):
    raise ValueError("Invalid JSON number")


def _read_frame(stream, first, framed):
    if framed:
        length = int(first.split(b":", 1)[1])
        if not 0 < length <= MAX_FRAME_BYTES:
            raise ValueError("Invalid Content-Length")
        while True:
            header = stream.readline(8192)
            if header in (b"\r\n", b"\n"):
                break
            if not header or b":" not in header:
                raise ValueError("Invalid header")
        raw = stream.read(length)
        if len(raw) != length:
            raise ValueError("Incomplete frame")
    else:
        if len(first) > MAX_FRAME_BYTES:
            while first and not first.endswith(b"\n"):
                first = stream.readline(MAX_FRAME_BYTES)
            raise ValueError("Oversized frame")
        raw = first
    message = json.loads(raw.decode("utf-8"), parse_constant=_invalid_constant)
    # Escaped lone surrogates cannot be relayed over either UTF-8 transport.
    if b"\\u" in raw:
        _json(message).encode("utf-8")
    return message


def serve(data_dir, reader, writer):
    server = Server(data_dir)
    while first := reader.readline(MAX_FRAME_BYTES + 1):
        if not first.strip():
            continue
        framed = first.lower().startswith(b"content-length:")
        try:
            message = _read_frame(reader, first, framed)
        except (ValueError, RecursionError):
            response = _error(None, -32700, "Parse error")
        else:
            try:
                response = server.handle(message)
            except Exception:
                response = _error(message.get("id"), -32603, "Internal error")
        if response is None:
            continue
        raw = _json(response).encode("utf-8")
        if framed:
            writer.write(b"Content-Length: %d\r\n\r\n" % len(raw) + raw)
        else:
            writer.write(raw + b"\n")
        writer.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path)
    args = parser.parse_args(argv)
    directory = args.data_dir.expanduser().resolve() if args.data_dir else plugin_state_root()
    try:
        serve(directory, sys.stdin.buffer, sys.stdout.buffer)
    except BrokenPipeError:
        pass  # The observing client disconnected. Never stop the manager here.


if __name__ == "__main__":
    main()
