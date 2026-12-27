"""Offline Codex 0.180 stdio peer. No model, network or command execution.

Set AGY_FAKE_CONTROL_DIR to a disposable directory. fake-app-control.json is
read once per launch, fake-app-calls.jsonl records incoming frames (including
reverse replies), fake-app-thread.json holds persisted threads, latest first.

Flags: reject_capabilities, init_error, approval, ambiguous, not_loaded,
replay_previous_usage, swarm (child finishes first with matching turn ID),
child_failed, sparse_quota, commentary_only, unphased, isolated_unsupported,
isolated_nested, review_invalid_calls, compact_failed. Set reported_effort,
final_text, command_result, sample_text, queue_data or quota_updates for custom
results. context_window defaults to 475000. On each model
turn, main and child input/cached/output increments are 12/2/8 and 7/1/3.
hold waits for steer/interrupt, optionally hold_all, hold_start_reply,
held_activity=command|usage|reasoning, silent_noise or finish_after (seconds).
"""
import json
import os
from pathlib import Path
import sys
import subprocess
import threading
import uuid


TOOLS = ("read_requirement", "read_diff", "read_snapshot", "read_test_evidence")


def uid():
    return str(uuid.uuid4())


def emit(**frame):
    print(json.dumps(frame), flush=True)


def reply(rid, result):
    emit(id=rid, result=result)


def error(rid, message, code=-32600):
    emit(id=rid, error={"code": code, "message": message})


def read(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def usage(count, child=False):
    inputs, cached, outputs = (7, 1, 3) if child else (12, 2, 8)
    return {"inputTokens": inputs * count, "cachedInputTokens": cached * count,
            "outputTokens": outputs * count, "reasoningOutputTokens": 0,
            "totalTokens": (inputs + outputs) * count}


def valid_input(params):
    items = params.get("input")
    if not isinstance(items, list):
        return False
    for item in items:
        if item.get("type") == "localImage" and not (
                isinstance(item.get("path"), str) and Path(item["path"]).is_file()):
            return False
    tool = params.get("toolOutput")
    if tool is None:
        return bool(items)
    return (isinstance(tool.get("name"), str) and "output" in tool
            and isinstance(tool.get("retain", True), bool))


class Server:
    def __init__(self, root):
        self.mode = read(root / "fake-app-control.json")
        self.path = root / "fake-app-thread.json"
        current = read(self.path)
        self.threads = current.pop("others", {})
        if current:
            self.threads[current["id"]] = current
        self.loaded = set()
        self.opt_out = set()
        self.active = {}
        self.pending = {}
        self.lock = threading.Lock()

    def save(self, thread):
        if thread.get("ephemeral"):
            return
        # Keep the original single-thread fixture fields available at the top level.
        others = {k: t for k, t in self.threads.items() if t is not thread and not t.get("ephemeral")}
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(dict(thread, others=others)), encoding="utf-8")
        tmp.replace(self.path)

    def notify(self, method, **params):
        if method not in self.opt_out:
            emit(method=method, params=params)

    def view(self, thread, include=True):
        tid = thread["id"]
        cold = self.mode.get("not_loaded") and tid not in self.loaded
        status = "active" if tid in self.active else "notLoaded" if cold else "idle"
        result = {"id": tid, "cwd": self.mode.get("thread_cwd") or thread["cwd"],
                  "modelProvider": self.mode.get("provider", thread.get("provider", "openai")),
                  "ephemeral": thread.get("ephemeral", False), "status": {"type": status}}
        if thread.get("parentThreadId"):
            result["parentThreadId"] = thread["parentThreadId"]
        if include:
            result["turns"] = thread["turns"]
        return result

    def open_thread(self, method, rid, p, source):
        mode = self.mode
        isolated = p.get("isolatedDynamicTools") is True
        if isolated:
            if mode.get("isolated_unsupported"):
                return error(rid, "unsupported isolatedDynamicTools", -32602)
            if not (p.get("ephemeral") is True and p.get("environments") == []
                    and p.get("baseInstructions") and p.get("developerInstructions") and p.get("dynamicTools")):
                return error(rid, "incomplete isolation parameters", -32602)
        if method == "thread/resume":
            thread = source
        else:
            turns = []
            if method == "thread/fork":
                if source.get("ephemeral") or (p.get("ephemeral") and not p.get("excludeTurns")):
                    return error(rid, "invalid ephemeral fork")
                turns = source["turns"].copy()
                through, before = p.get("lastTurnId"), p.get("beforeTurnId")
                if through and before:
                    return error(rid, "conflicting boundaries", -32602)
                if through or before:
                    ids = [t["id"] for t in turns]
                    if (through or before) not in ids:
                        return error(rid, "unknown fork boundary")
                    turns = turns[ids.index(through or before) + int(bool(before)):]
            thread = {"id": uid(), "cwd": p.get("cwd", source.get("cwd", str(Path.cwd()))),
                      "provider": mode.get("provider", p.get("modelProvider", source.get("provider", "openai"))),
                      "sandbox": source.get("sandbox", "workspace-write"), "turns": turns,
                      "ephemeral": p.get("ephemeral", False), "isolated": isolated, "count": 0}
            self.threads[thread["id"]] = thread
        if "sandbox" in p:
            thread["sandbox"] = p["sandbox"]
        self.loaded.add(thread["id"])
        self.save(thread)
        view = self.view(thread, not p.get("excludeTurns"))
        result = {"thread": view, "model": p.get("model", mode.get("default_model", "fixture-model")),
                  "modelProvider": view["modelProvider"], "reasoningEffort": "low",
                  "cwd": view["cwd"], "approvalPolicy": "never", "approvalsReviewer": "user",
                  "sandbox": {"type": "readOnly" if thread.get("sandbox") == "read-only" else "workspaceWrite"}}
        if isolated and mode.get("isolated_nested"):
            view["isolatedDynamicTools"] = True  # Deliberate malformed handshake.
        else:
            result["isolatedDynamicTools"] = isolated
        reply(rid, result)

    def report_usage(self, thread_id, turn_id, count, *, child=False):
        data = {"total": usage(count, child), "last": usage(1, child),
                "modelContextWindow": 8192 if child else self.mode.get("context_window", 475000)}
        # Duplicate totals on the wire exercise de-duplication on each thread.
        for _ in range(2):
            self.notify("thread/tokenUsage/updated", threadId=thread_id, turnId=turn_id, tokenUsage=data)

    def swarm(self, parent, turn):
        child = uid()
        self.notify("item/completed", threadId=parent, turnId=turn, item={
            "type": "collabAgentToolCall", "id": uid(), "tool": "spawnAgent", "status": "completed",
            "senderThreadId": parent, "receiverThreadIds": [child],
            "agentsStates": {child: {"status": "pendingInit"}}, "model": "worker", "reasoningEffort": "medium"})
        self.notify("turn/started", threadId=child, turn={"id": turn, "status": "inProgress"})
        failed = self.mode.get("child_failed")
        status = "failed" if failed else "completed"
        # The same item ID on two different threads must count as two commands.
        for tid in (parent, child):
            item = {"id": "cmd-" + turn, "type": "commandExecution", "command": "python -m unittest"}
            self.notify("item/started", threadId=tid, turnId=turn, item=dict(item, status="inProgress"))
            self.notify("item/commandExecution/outputDelta", threadId=tid, turnId=turn,
                        itemId=item["id"], delta="fixture output tail")
            self.notify("item/completed", threadId=tid, turnId=turn,
                        item=dict(item, status=status if tid == child else "completed",
                                  exitCode=1 if tid == child and failed else 0, durationMs=23))
        self.notify("turn/diff/updated", threadId=parent, turnId=turn, diff="fixture diff")
        self.notify("item/completed", threadId=child, turnId=turn, item={
            "type": "fileChange", "id": uid(), "status": "completed",
            "changes": [{"path": ".tmp/child.txt", "kind": {"type": "add"}, "diff": ""}]})
        self.report_usage(child, turn, 1, child=True)
        self.notify("turn/completed", threadId=child, turn={
            "id": turn, "status": status, "error": {"message": "child failed"} if failed else None,
            "items": [{"type": "agentMessage", "id": uid(), "phase": "final_answer", "text": "child only"}]})

    def schedule(self, thread, seconds):
        turn = self.active[thread["id"]]

        def complete():
            with self.lock:
                if self.active.get(thread["id"]) is turn:
                    self.finish(thread)

        timer = threading.Timer(seconds, complete)
        timer.daemon = True
        timer.start()

    def reverse_requests(self, thread, ids):
        if thread.get("isolated"):
            requests = [(name, ids["threadId"], {}, True) for name in TOOLS]
            if self.mode.get("review_invalid_calls"):
                requests.extend([("write_file", ids["threadId"], {}, False),
                                 ("read_diff", ids["threadId"], {"path": "other"}, False),
                                 ("read_snapshot", "other-thread", {}, False)])
            for name, target, args, allowed in requests:
                key = uid()
                self.pending[key] = (thread, allowed)
                emit(id=key, method="item/tool/call", params={"threadId": target, "turnId": ids["turnId"],
                     "callId": key, "tool": name, "arguments": args})
        else:
            self.pending["server-approval"] = (thread, None)
            emit(id="server-approval", method="item/commandExecution/requestApproval",
                 params=dict(ids, itemId="approval", command="test"))

    def receive_reply(self, msg):
        thread, expected = self.pending.pop(msg["id"])
        result = msg.get("result", {})
        if expected is None:
            ok = result == {"decision": "decline"}
        else:
            ok = result.get("success") is expected and (
                ("contentItems" in result or "structuredContent" in result) if expected else "errorMessage" in result)
        if not ok:
            raise ValueError(f"unexpected reverse response for {msg['id']}")
        if not any(t is thread for t, _ in self.pending.values()):
            if not self.mode.get("hold_after_host"):
                self.finish(thread)

    def begin(self, thread, rid, p, compact=False):
        mode = self.mode
        tid = thread["id"]
        if tid in self.active:
            return error(rid, "thread already has an active turn")
        if not compact and not valid_input(p):
            return error(rid, "invalid input or toolOutput", -32602)
        if not compact and mode.get("reject_turn"):
            return error(rid, "invalid turn parameters", -32602)
        if not compact and mode.get("silent_start"):
            return
        turn = {"id": uid(), "status": "inProgress", "items": [], "error": None}
        ids = {"threadId": tid, "turnId": turn["id"]}
        self.active[tid] = {"turn": turn, "params": p, "compact": compact}
        if compact:
            reply(rid, {})
            self.notify("turn/started", threadId=tid, turn=turn)
            self.schedule(thread, mode.get("compact_delay", 0.03))
            return
        count = thread.setdefault("count", len(thread["turns"]))
        if mode.get("replay_previous_usage") and thread["turns"]:
            self.report_usage(tid, thread["turns"][0]["id"], count)
        self.notify("turn/started", threadId=tid, turn=turn)
        if mode.get("rerouted_model"):
            self.notify("model/rerouted", **ids, fromModel=p.get("model"), toModel=mode["rerouted_model"],
                        reason="fixture")
        if mode.get("swarm"):
            self.swarm(tid, turn["id"])
        if mode.get("sparse_quota"):
            self.sparse_sent = True
            self.notify("account/rateLimits/updated", rateLimits={"primary": {"usedPercent": 91}})
            self.notify("account/rateLimits/updated", rateLimits={
                "primary": None, "planType": None, "secondary": {"usedPercent": 32}})
        for update in mode.get("quota_updates", []):
            self.notify("account/rateLimits/updated", **update)
        if mode.get("spawn_child") and not thread["turns"]:
            child = subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(120)"])
            (Path.cwd() / "child.pid").write_text(str(child.pid))
        if mode.get("host_calls") and not thread["turns"]:
            reply(rid, {"turn": turn})
            for call in mode["host_calls"]:
                key = uid()
                self.pending[key] = (thread, True)
                emit(id=key, method="item/tool/call", params={**ids, "callId": uid(), **call})
            return
        if mode.get("hold_tool_reply") and p.get("toolOutput"):
            self.active[tid]["pending_start"] = rid
            return
        if mode.get("hold") and (not thread["turns"] or mode.get("hold_all")):
            if mode.get("hold_start_reply"):
                self.active[tid]["pending_start"] = rid
            else:
                reply(rid, {"turn": turn})
            if mode.get("silent_noise"):
                self.notify("item/agentMessage/delta", **ids, delta="")
                self.notify("item/completed", **ids, item={"type": "userMessage"})
                self.notify("thread/tokenUsage/updated", **ids, tokenUsage={})
            activity = mode.get("held_activity")
            if activity == "reasoning":
                self.notify("item/reasoning/summaryTextDelta", **ids, delta="Planning the changes")
            elif activity == "command":
                self.notify("item/started", **ids, item={"type": "commandExecution", "id": "cmd", "command": "long test"})
            elif activity == "usage":
                self.report_usage(tid, turn["id"], count + 1)
            if mode.get("finish_after"):
                self.schedule(thread, mode["finish_after"])
            return
        self.report_usage(tid, turn["id"], count + 1)
        self.active[tid]["usage_sent"] = True
        if mode.get("ambiguous"):
            self.finish(thread, ambiguous=True)
            return error(rid, "ambiguous submission", -32603)
        if mode.get("approval") and not thread.get("isolated"):
            self.active[tid]["pending_start"] = rid
            return self.reverse_requests(thread, ids)
        reply(rid, {"turn": turn})
        if thread.get("isolated"):
            self.reverse_requests(thread, ids)
        else:
            self.finish(thread)

    def finish(self, thread, *, interrupted=False, ambiguous=False):
        mode, tid = self.mode, thread["id"]
        active = self.active.pop(tid)
        turn, p = active["turn"], active["params"]
        ids = {"threadId": tid, "turnId": turn["id"]}
        if "pending_start" in active:
            reply(active["pending_start"], {"turn": turn})
        if active["compact"]:
            turn["items"] = [{"id": uid(), "type": "contextCompaction"}]
            failure = {"message": "fixture compaction failed"} if mode.get("compact_failed") else None
        else:
            thread["count"] += 1
            if not active.get("usage_sent"):
                self.report_usage(tid, turn["id"], thread["count"])
            failure = mode.get("terminal_error")
            if mode.get("fail_on_turn") not in (None, thread["count"]):
                failure = None
            if mode.get("reported_effort"):
                turn["effort"] = mode["reported_effort"]
            if not interrupted:
                read_only = (thread.get("sandbox") == "read-only"
                             or p.get("sandboxPolicy", {}).get("type") == "readOnly")
                if not read_only:
                    self.edit_files(thread["count"])
                if failure and mode.get("failure_delta"):
                    self.notify("item/agentMessage/delta", **ids, delta=mode["failure_delta"])
                if not failure:
                    report = {"outcome": "done", "summary": "Fixture implementation",
                              "changes": [] if read_only else ["value.py"], "checks": [], "issue": None}
                    message = {"id": uid(), "type": "agentMessage", "phase": "final_answer",
                               "text": mode.get("final_text", json.dumps(report))}
                    if p.get("toolOutput") and "receipt_text" in mode:
                        message["text"] = mode["receipt_text"]
                    if mode.get("commentary_only"):
                        message.update(phase="commentary", text="Still working")
                    elif mode.get("unphased"):
                        message.pop("phase")
                    turn["items"].append(message)
                if not read_only and not ambiguous:
                    path = str(Path.cwd() / "value.py") if mode.get("absolute_event_path") else "value.py"
                    self.notify("item/completed", **ids, item={"type": "fileChange", "status": "completed",
                                "id": uid(), "changes": [{"path": path, "kind": {"type": "update"}, "diff": ""}]})
        turn.update(status="interrupted" if interrupted else "failed" if failure else "completed", error=failure)
        thread["turns"].insert(0, turn)
        self.save(thread)
        if not ambiguous:
            for item in turn["items"]:
                self.notify("item/completed", **ids, item=item)
            self.notify("turn/completed", threadId=tid, turn=turn)

    def edit_files(self, count):
        edits = {"value.py": f"VALUE = {count}\n", **self.mode.get("script_edits", {})}
        for name, value in edits.items():
            path = (Path.cwd() / name).resolve()
            relative = path.relative_to(Path.cwd().resolve())
            if any(part.lower() == ".git" for part in relative.parts):
                raise ValueError("invalid fixture edit")
            if value is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value, encoding="utf-8", newline="\n")

    def live_action(self, thread, method, rid, p):
        active = self.active.get(thread["id"])
        steer = method == "turn/steer"
        expected = p.get("expectedTurnId" if steer else "turnId")
        stale = "no active turn to steer" if steer else "no active turn"
        if not active or active["turn"]["id"] != expected:
            return error(rid, stale)
        if active["compact"]:
            return error(rid, "compaction in progress")
        if steer and not valid_input(p):
            return error(rid, "invalid input", -32602)
        if "pending_start" in active:
            reply(active.pop("pending_start"), {"turn": active["turn"]})
        if steer and self.mode.get("disconnect_after_completion"):
            self.finish(thread)
            raise SystemExit(0)
        if not steer and self.mode.get("unconfirmed_interrupt"):
            reply(rid, {})
            if self.mode.get("disconnect_after_interrupt_ack"):
                raise SystemExit(0)
        elif self.mode.get("stale_steer" if steer else "stale_interrupt"):
            if steer:
                self.finish(thread)
            error(rid, stale)
            if not steer:
                self.finish(thread)
        elif self.mode.get("other_steer_error" if steer else "other_interrupt_error"):
            error(rid, "invalid input")
            self.finish(thread)
        else:
            reply(rid, {"turnId": expected} if steer else {})
            self.finish(thread, interrupted=not steer)

    def dispatch(self, msg):
        method, rid, p = msg.get("method"), msg.get("id"), msg.get("params") or {}
        mode = self.mode
        thread = self.threads.get(p.get("threadId"))
        if method is None:
            self.receive_reply(msg)
        elif method == "initialize":
            if mode.get("init_error"):
                return error(rid, "not supported", -32601)
            if mode.get("reject_capabilities") and "capabilities" in p:
                return error(rid, "unsupported capabilities", -32602)
            self.opt_out = set(p.get("capabilities", {}).get("optOutNotificationMethods", []))
            reply(rid, {"codexHome": "fixture", "userAgent": "codex-cli/0.180.0"})
        elif method == "initialized":
            return
        elif method == "config/read":
            reply(rid, {"config": {"model": mode.get("default_model", "fixture-model"), "model_provider": None,
                                   "model_reasoning_effort": "low", "secret": "NOT_FOR_LOGS"}})
        elif method == "modelProvider/list":
            reply(rid, {"data": [{"id": "openai"}, {"id": "proxy"}], "defaultProviderId": "openai"})
        elif method == "model/list":
            reply(rid, {"data": [{"id": name, "model": name, "supportedReasoningEfforts": [
                {"reasoningEffort": "low"}, {"reasoningEffort": "high"}]}
                for name in mode.get("models", ("fixture-model", "fixture-upgrade"))], "nextCursor": None})
        elif method == "account/rateLimits/read":
            rates = {"limitId": "codex", "planType": "prolite", "secondary": None, "primary": {
                "usedPercent": mode.get("primary_used", 4), "windowDurationMins": 10080, "resetsAt": 1893456000}}
            if getattr(self, "sparse_sent", False):
                rates["primary"]["usedPercent"] = 91
                rates["secondary"] = {"usedPercent": 32}
            reply(rid, {"ordinaryUsageAllowed": True, "rateLimits": rates, "rateLimitsByLimitId": {"codex": rates}})
        elif method == "account/usage/read":
            reply(rid, {"dailyUsageBuckets": None, "threadUsage": None, "summary": dict.fromkeys((
                "lifetimeTokens", "peakDailyTokens", "longestRunningTurnSec", "currentStreakDays", "longestStreakDays"))})
        elif method == "windowsSandbox/readiness":
            reply(rid, {"status": "ready"})
        elif method == "command/exec":
            if not isinstance(p.get("command"), list) or not p["command"]:
                return error(rid, "expected command argv", -32602)
            reply(rid, mode.get("command_result", {"exitCode": 0, "stdout": "OK_SANDBOX\n", "stderr": ""}))
        elif method == "thread/start":
            self.open_thread(method, rid, p, {})
        elif method == "thread/read":
            reply(rid, {"thread": self.view(thread, p.get("includeTurns", True)) if thread else None})
        elif method == "thread/queue/list":
            reply(rid, {"data": mode.get("queue_data", [])})
        elif not thread and method.startswith(("thread/", "turn/")):
            error(rid, "bad thread")
        elif method in ("thread/resume", "thread/fork"):
            self.open_thread(method, rid, p, thread)
        elif method == "thread/turns/list":
            turns = thread["turns"]
            offset = int(p.get("cursor") or 0)
            end = offset + (mode.get("turns_page_size") or p.get("limit") or len(turns))
            reply(rid, {"data": turns[offset:end], "nextCursor": str(end) if end < len(turns) else None})
        elif method == "thread/sample":
            if mode.get("not_loaded") and thread["id"] not in self.loaded:
                return error(rid, "thread/sample requires a loaded source")
            active = self.active.get(thread["id"])
            latest = active["turn"] if active else next(iter(thread["turns"]), {})
            if (thread.get("ephemeral") or thread.get("parentThreadId")
                    or not latest or not isinstance(p.get("prompt"), str)):
                return error(rid, "sample requires a persisted root thread, turn and prompt")
            if p.get("expectedTurnId") != latest["id"] or (active and not p.get("allowInProgressTurn")):
                return error(rid, "unexpected or in-progress source turn")
            reply(rid, {"sourceTurnId": latest["id"], "responseId": "resp_" + uid(),
                        "text": mode.get("sample_text", "Fixture consultation"),
                        "inputTokens": 5, "cachedInputTokens": 1, "outputTokens": 2})
        elif method in ("thread/compact/start", "turn/start"):
            self.begin(thread, rid, p, compact=method == "thread/compact/start")
        elif method in ("turn/steer", "turn/interrupt"):
            self.live_action(thread, method, rid, p)
        else:
            error(rid, "unsupported fixture request", -32601)


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:2] != ["app-server"]:
        probes = {("--version",): "codex-cli 0.180.0", ("login", "status"): "Logged in using ChatGPT",
                  ("exec", "--help"): "--json --output-last-message --output-schema",
                  ("exec", "resume", "--help"): "--json --output-last-message --output-schema"}
        if tuple(sys.argv[1:]) in probes:
            print(probes[tuple(sys.argv[1:])])
            return 0
        from fake_codex import main as exec_main
        return exec_main()
    root = Path(os.environ.get("AGY_FAKE_CONTROL_DIR") or Path.cwd() / ".git")
    if root.resolve() == Path(__file__).resolve().parents[1] / ".git":
        raise ValueError("Use AGY_FAKE_CONTROL_DIR outside the source repository")
    root.mkdir(parents=True, exist_ok=True)
    server = Server(root)
    for line in sys.stdin:
        msg = json.loads(line)
        with (root / "fake-app-calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(msg) + "\n")
        with server.lock:
            server.dispatch(msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
