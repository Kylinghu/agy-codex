"""Offline v2 stdio protocol double; no external calls."""
import json
import os
from pathlib import Path
import sys
import time
import uuid


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:2] != ["app-server"]:
        from fake_codex import main as exec_main
        return exec_main()
    ctrl_env = os.environ.get("AGY_FAKE_CONTROL_DIR")
    root = Path(ctrl_env) if ctrl_env else (Path.cwd() / ".git")
    root.mkdir(parents=True, exist_ok=True)
    control = root/"fake-app-control.json"
    mode = json.loads(control.read_text(encoding="utf-8")) if control.exists() else {}
    state_path = root/"fake-app-thread.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    ledger = root/"fake-app-calls.jsonl"
    pending = None
    pending_start = None
    loaded = False
    active = None
    def emit(value):
        print(json.dumps(value), flush=True)
    def record(request):
        with ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps(request) + "\n")
    def response(rid, result):
        emit({"id": rid, "result": result})
    def error(rid, code, message):
        emit({"id": rid, "error": {"code": code, "message": message}})
    def notify(method, **params):
        emit({"method": method, "params": params})
    def save():
        state_path.write_text(json.dumps(state), encoding="utf-8")
    def thread():
        return {
            "id": state.get("id"),
            "cwd": mode.get("thread_cwd") or state.get("cwd"),
            "modelProvider": mode.get("provider", state.get("provider", "openai")),
            "status": {"type": "notLoaded" if mode.get("not_loaded") and not loaded else "idle"},
            "turns": state.get("turns", []),
        }
    def finish(rid, params):
        tid = str(uuid.uuid4())
        report = {"outcome": "done", "summary": "Fixture implementation",
                  "changes": ["value.py"], "checks": [], "issue": None}
        (Path.cwd()/"value.py").write_text("VALUE = " + str(len(state["turns"])+1) + "\n", encoding="utf-8")
        for name, value in mode.get("script_edits", {}).items():
            path = Path.cwd() / name
            if value is None:
                path.unlink()
            else:
                path.write_text(value, encoding="utf-8", newline="\n")
        failure = mode.get("terminal_error")
        if mode.get("fail_on_turn") is not None and len(state["turns"]) + 1 != mode["fail_on_turn"]:
            failure = None
        turn = {"id": tid, "status": "failed" if failure else "completed", "error": failure, "items": [
            {"type": "agentMessage", "phase": "final_answer", "text": json.dumps(report)}]}
        state["turns"].insert(0, turn)
        save()
        notify("turn/started", threadId=state["id"], turn={"id": tid, "status": "inProgress"})
        report_usage(tid)
        if mode.get("ambiguous"):
            error(rid, -32603, "ambiguous submission")
            return
        response(rid, {"turn": {"id": tid, "status": "inProgress"}})
        if failure and mode.get("failure_delta"):
            notify("item/agentMessage/delta", threadId=state["id"], turnId=tid, delta=mode["failure_delta"])
        notify("item/completed", threadId=state["id"], turnId=tid, item={
            "type": "fileChange", "changes": [{"path": str(Path.cwd() / "value.py")
                                              if mode.get("absolute_event_path") else "value.py", "kind": "update"}]})
        notify("turn/completed", threadId=state["id"], turn=turn)
    def report_usage(tid):
        total = {"inputTokens": 100 + 12*len(state["turns"]), "cachedInputTokens": 20+2*len(state["turns"]), "outputTokens": 50+8*len(state["turns"])}
        for _ in range(2):
            notify("thread/tokenUsage/updated", threadId=state["id"], turnId=tid,
                   tokenUsage={"total": total, "last": {"inputTokens": 12, "cachedInputTokens": 2, "outputTokens": 8},
                               "modelContextWindow": mode.get("context_window", 1000)})
    def finish_active(status="completed"):
        nonlocal active
        tid = active
        items = []
        if status == "completed":
            report = {"outcome": "done", "summary": "Fixture implementation",
                      "changes": ["value.py"], "checks": [], "issue": None}
            (Path.cwd()/"value.py").write_text("VALUE = " + str(len(state["turns"])+1) + "\n", encoding="utf-8")
            items = [{"type": "agentMessage", "phase": "final_answer", "text": json.dumps(report)}]
        turn = {"id": tid, "status": status, "error": None, "items": items}
        state["turns"].insert(0, turn)
        save()
        active = None
        report_usage(tid)
        notify("turn/completed", threadId=state["id"], turn=turn)
    for line in sys.stdin:
        msg = json.loads(line)
        record(msg)
        method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method is None:
            if pending:
                if msg.get("result") != {"decision": "decline"}:
                    return 64
                rid, params = pending
                pending = None
                finish(rid, params)
            continue
        if method == "initialize":
            if mode.get("init_error"):
                error(rid, -32601, "not supported")
            else:
                response(rid, {"codexHome": "fixture"})
        elif method == "initialized":
            continue
        elif method == "config/read":
            response(rid, {"config": {"model": "fixture-model", "model_provider": None,
                                      "model_reasoning_effort": "low", "secret": "NOT_FOR_LOGS"}})
        elif method == "modelProvider/list":
            response(rid, {"data": [{"id": "openai"}, {"id": "proxy"}], "defaultProviderId": "openai"})
        elif method == "model/list":
            response(rid, {"data": [{"id": name, "model": name,
                                    "supportedReasoningEfforts": [{"reasoningEffort": "low"},
                                                                 {"reasoningEffort": "high"}]}
                                   for name in mode.get("models", ("fixture-model", "fixture-upgrade"))], "nextCursor": None})
        elif method == "account/rateLimits/read":
            response(rid, {"ordinaryUsageAllowed": True, "rateLimits": {
                "primary": {"usedPercent": mode.get("primary_used", 4), "windowDurationMins": 300},
                "secondary": {"usedPercent": 29, "windowDurationMins": 10080}, "planType": "plus"}})
        elif method in ("thread/start", "thread/resume"):
            if method == "thread/start":
                state = {"id": str(uuid.uuid4()), "cwd": params.get("cwd"), "provider": mode.get("provider", "openai"), "turns": []}
                save()
            elif params.get("threadId") != state.get("id"):
                error(rid, -32600, "bad thread")
                continue
            loaded = True
            response(rid, {"thread": thread(), "model": params.get("model", mode.get("default_model", "fixture-model")),
                            "modelProvider": mode.get("provider", "openai"), "reasoningEffort": "low"})
        elif method == "thread/read":
            if params.get("threadId") != state.get("id"):
                response(rid, {"thread": None})
            else:
                t = thread()
                if not params.get("includeTurns", True):
                    t = {k: v for k, v in t.items() if k != "turns"}
                response(rid, {"thread": t})
        elif method == "thread/turns/list":
            turns = list(state.get("turns", []))
            page_size = mode.get("turns_page_size")
            if isinstance(page_size, int) and page_size > 0:
                offset = int(params.get("cursor") or 0)
                chunk = turns[offset:offset + page_size]
                next_cursor = str(offset + page_size) if offset + page_size < len(turns) else None
                response(rid, {"data": chunk, "nextCursor": next_cursor})
            else:
                response(rid, {"data": turns, "nextCursor": None})
        elif method == "turn/start":
            if params.get("threadId") != state.get("id"):
                return 64
            if mode.get("silent_start"):
                continue
            if mode.get("replay_previous_usage") and state["turns"]:
                # CLI 0.171.0 may replay the previous Turn's last usage
                # after turn/start arrives but before turn/started or its reply.
                previous = state["turns"][0]["id"]
                count = len(state["turns"])
                notify("thread/tokenUsage/updated", threadId=state["id"], turnId=previous,
                       tokenUsage={"total": {"inputTokens": 100 + 12*count,
                                             "cachedInputTokens": 20 + 2*count,
                                             "outputTokens": 50 + 8*count},
                                   "last": {"inputTokens": 12, "cachedInputTokens": 2,
                                            "outputTokens": 8}})
            if mode.get("hold") and (not state["turns"] or mode.get("hold_all")):
                active = str(uuid.uuid4())
                notify("turn/started", threadId=state["id"], turn={"id": active, "status": "inProgress"})
                if mode.get("hold_start_reply"):
                    pending_start = rid
                else:
                    response(rid, {"turn": {"id": active, "status": "inProgress"}})
                ids = {"threadId": state["id"], "turnId": active}
                if mode.get("silent_noise"):
                    notify("item/agentMessage/delta", **ids, delta="")
                    notify("item/completed", **ids, item={"type": "userMessage"})
                    notify("thread/tokenUsage/updated", **ids, tokenUsage={})
                activity = mode.get("held_activity")
                if activity == "reasoning":
                    notify("item/reasoning/summaryTextDelta", **ids, delta="Planning the changes")
                elif activity == "command":
                    notify("item/started", **ids, item={"type": "commandExecution", "command": "long test"})
                elif activity == "usage":
                    report_usage(active)
                if mode.get("finish_after"):
                    time.sleep(mode["finish_after"])
                    finish_active()
            elif mode.get("approval"):
                pending = (rid, params)
                emit({"id": "server-approval", "method": "item/commandExecution/requestApproval",
                      "params": {"threadId": state["id"]}})
            else:
                finish(rid, params)
        elif method == "turn/steer":
            if not active or params.get("expectedTurnId") != active:
                error(rid, -32600, "no active turn to steer")
            elif mode.get("stale_steer"):
                finish_active()
                error(rid, -32600, "no active turn to steer")
            elif mode.get("other_steer_error"):
                error(rid, -32600, "invalid input")
                finish_active()
            else:
                response(rid, {"turnId": active})
                finish_active()
        elif method == "turn/interrupt":
            if active and params.get("turnId") == active:
                if pending_start is not None:
                    response(pending_start, {"turn": {"id": active, "status": "inProgress"}})
                    pending_start = None
                if mode.get("unconfirmed_interrupt"):
                    response(rid, {})
                elif mode.get("stale_interrupt"):
                    error(rid, -32600, "no active turn")
                    finish_active()
                elif mode.get("other_interrupt_error"):
                    error(rid, -32600, "invalid input")
                    finish_active()
                else:
                    response(rid, {})
                    finish_active("interrupted")
            else:
                error(rid, -32600, "no active turn")
        else:
            error(rid, -32601, "unsupported fixture request")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
