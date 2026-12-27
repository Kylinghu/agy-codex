"""Codex 0.180 backend contract through real stdio and an isolated offline peer."""
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "agy-codex" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from backends import codex_app_server as app
from backends.rpc import Client, RpcError, StartupUnavailable
from bridge.actions import HostActions
from common import WorkflowError
import inbox
from progress import Activity
import routing


FAKE = Path(__file__).resolve().with_name("fake_app_server.py")
LAUNCHER = [sys.executable, "-B", str(FAKE)]
EVIDENCE = {"requirement": "需求 #17", "diff": "+ print('你好')", "snapshot": "index=abc",
            "test_evidence": "3 passed"}
PRIMARY = {"input_tokens": 12, "cached_input_tokens": 2, "output_tokens": 8}


def json_lines(path):
    return [json.loads(row) for row in path.read_text(encoding="utf-8").splitlines()]


class AppServerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agy-app-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.control, self.work, self.out = root / "control", root / "项目 A", root / "artifacts"
        for path in (self.control, self.work, self.out):
            path.mkdir()
        env = mock.patch.dict(os.environ, {
            "AGY_FAKE_CONTROL_DIR": str(self.control), "AGY_CODEX_CONFIG": str(root / "config.json"),
            "AGY_CODEX_STATE_DIR": str(root / "state"), "AGY_CODEX_MUTEX_DIR": str(root / "mutex"),
            "CODEX_HOME": str(root / "codex"), "PYTHONDONTWRITEBYTECODE": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        self.ws = SimpleNamespace(root_path=self.work, state_dir=root / "state")
        self.state = {"sandbox": "read-only", "network": "restricted", "status": "running",
                      "trace": "normal", "provenance": {}, "quota_applies": True, "queue_turns": 0,
                      "evidence_refs": [], "cwd": str(self.work)}
        self.target = inbox.InboxTarget(self.out / "inbox", "run", lambda: self.state, lambda *_: None)
        self.notifications = []

    def mode(self, **flags):
        (self.control / "fake-app-control.json").write_text(json.dumps(flags), encoding="utf-8")

    def calls(self, method):
        return [row["params"] for row in json_lines(self.control / "fake-app-calls.jsonl")
                if row.get("method") == method]

    def client(self, **kwargs):
        return Client(self.work, LAUNCHER, self.out, timeout=5, **kwargs)

    def start(self, rpc, **params):
        return rpc.call("thread/start", {"cwd": str(self.work), "sandbox": "read-only", **params})["thread"]["id"]

    def submit(self, rpc, thread):
        return rpc.call("turn/start", {"threadId": thread, "input": [{"type": "text", "text": "test"}]})["turn"]["id"]

    def run_backend(self, *, save=None, requested=None, **kwargs):
        self.activity = Activity(mode="quiet")
        return app.run(self.ws, self.state, save or (lambda _: None), LAUNCHER,
                       requested or {"model": "fixture-model", "reasoning_effort": "persistent"},
                       self.out, self.target, "Inspect", lambda _: None, projector=self.activity,
                       on_notification=self.notifications.append, timeout=5, **kwargs)

    def test_periodic_and_final_quota_reads_preserve_observation_on_timeout(self):
        self.mode(hold=True)
        clock = mock.Mock()
        clock.monotonic.return_value = 0
        reads = []
        original_call, original_wait = Client.call, Client.wait

        def call(client, method, params, **kwargs):
            if method == "account/rateLimits/read":
                reads.append(clock.monotonic())
                if len(reads) == 3:
                    raise TimeoutError("meter unavailable")
                return {"rateLimits": {"primary": {"usedPercent": 10 * len(reads)}}}
            return original_call(client, method, params, **kwargs)

        def wait(client, predicate, tick):
            client.deadline += 500
            for second in (15, 225, 240, 255, 480):
                clock.monotonic.return_value = second
                tick()
            self.assertEqual(self.state["quota"]["primary_used_percent"], 20)
            clock.monotonic.return_value = 500
            client.call("turn/steer", {"threadId": self.state["thread_id"],
                        "expectedTurnId": self.state["active_turn_id"], "input": app._inputs("finish")})
            original_wait(client, predicate, tick=tick)

        with (mock.patch.object(app, "time", clock), mock.patch.object(Client, "call", call),
              mock.patch.object(Client, "wait", wait)):
            self.assertEqual(self.run_backend(), 0)
        self.assertEqual(reads, [0, 240, 480, 500])
        self.assertEqual(self.state["quota"]["primary_used_percent"], 40)
        saved = json.loads((self.ws.state_dir / "quota-cache.json").read_bytes())
        self.assertEqual(saved["data"]["timestamps"]["observed_at"], self.state["quota"]["observed_at"])

    def test_initialize_catalog_account_and_command_without_turn(self):
        self.mode(command_result={"exitCode": 7, "stdout": "工具", "stderr": "fixture stderr"})
        with self.client(opt_out_notification_methods=["turn/diff/updated"]) as rpc:
            result = app.command_exec(rpc, ["not-a-real-executable", "--version"], self.work)
            catalog = routing.discover(rpc, self.ws.state_dir, self.work)
            usage = rpc.call("account/usage/read", {})
        self.assertEqual(self.calls("initialize")[0]["capabilities"], {
            "experimentalApi": True, "optOutNotificationMethods": ["turn/diff/updated"]})
        self.assertEqual(result, {"exitCode": 7, "stdout": "工具", "stderr": "fixture stderr"})
        self.assertEqual(self.calls("command/exec"), [{
            "command": ["not-a-real-executable", "--version"], "cwd": str(self.work), "timeoutMs": 15000,
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False}}])
        self.assertEqual(self.calls("model/list"), [{"modelProvider": "openai"}])
        self.assertNotIn("NOT_FOR_LOGS", json.dumps(catalog))
        rates = catalog["rate_limits"]
        self.assertEqual(rates["rateLimits"], rates["rateLimitsByLimitId"]["codex"])
        self.assertEqual(rates["rateLimits"]["planType"], "prolite")
        self.assertTrue(all(v is None for v in usage["summary"].values()))
        self.assertIsNone(usage["threadUsage"])
        self.assertEqual(self.calls("thread/start") + self.calls("turn/start"), [])

    def test_legacy_initialization_and_hard_startup_failure(self):
        self.mode(reject_capabilities=True)
        with self.client() as rpc:
            self.assertEqual(rpc.capabilities, {})
        first, retry = self.calls("initialize")
        self.assertTrue(first["capabilities"]["experimentalApi"])
        self.assertNotIn("capabilities", retry)
        self.mode(init_error=True)
        with self.assertRaises(StartupUnavailable), self.client():
            self.fail("rejected initialization")
        self.assertEqual(len(self.calls("initialize")), 3)
        self.assertEqual(self.calls("thread/start"), [])

    def test_pending_turn_allows_nested_rpc_in_approval_callback(self):
        self.mode(approval=True)
        nested = []

        def handler(request):
            nested.append(app.command_exec(rpc, ["fixture"], self.work))
            return None  # Delegate to the transport's default decline.

        with self.client(on_request=handler) as rpc:
            thread = self.start(rpc)
            turn = self.submit(rpc, thread)
            self.assertTrue(turn)
        self.assertEqual(nested[0]["exitCode"], 0)
        rows = json_lines(self.control / "fake-app-calls.jsonl")
        self.assertIn({"id": "server-approval", "result": {"decision": "decline"}}, rows)
        self.assertFalse((self.work / "value.py").exists())

    def test_per_run_config_child_finishes_first_and_sparse_account_events(self):
        self.mode(swarm=True, sparse_quota=True, context_window=475000,
                  final_text="root verdict", script_edits={"noise": "bad"})
        self.state.update(max_subagents=4, subagent_effort="high")
        warnings = []
        self.assertEqual(self.run_backend(on_quota_warning=warnings.append), 0)
        self.assertEqual(self.calls("thread/start")[0]["config"], {"agents": {
            "max_concurrent_threads_per_session": 4, "default_subagent_reasoning_effort": "high"}})
        self.assertEqual(self.calls("turn/start")[0]["effort"], "persistent")
        self.assertIsNone(self.state["reported_turn_effort"])
        self.assertEqual(self.state["effort_confirmation"], "accepted_not_reported")
        child, parent = [e["params"] for e in self.notifications if e["method"] == "turn/completed"]
        self.assertNotEqual(child["threadId"], parent["threadId"])
        self.assertEqual(parent["threadId"], self.state["thread_id"])
        self.assertEqual(child["turn"]["id"], parent["turn"]["id"])
        self.assertEqual((self.out / "last-message.md").read_text(encoding="utf-8"), "root verdict")
        self.assertEqual(list(self.work.iterdir()), [])
        s = self.activity.finish("completed")
        self.assertEqual((s["commands_total"], s["agents_completed"], s["agents_peak"]), (2, 1, 1))
        self.assertIn(".tmp/child.txt", s["observed_files"])
        data = self.state["usage"]
        self.assertEqual(data["primary_thread"], PRIMARY)
        self.assertEqual(data["descendant_threads"], {"input_tokens": 7, "cached_input_tokens": 1, "output_tokens": 3})
        self.assertEqual(data["observed_total"], {"input_tokens": 19, "cached_input_tokens": 3, "output_tokens": 11})
        self.assertEqual(data["coverage"], "observed_threads")
        self.assertEqual(self.calls("account/usage/read"), [])
        self.assertEqual(self.state["context"]["model_context_window"], 475000)
        self.assertEqual(self.state["context"]["context_window_source"], "thread/tokenUsage/updated")
        quota = self.state["quota"]
        self.assertEqual((quota["primary_used_percent"], quota["secondary_used_percent"]), (91, 32))
        self.assertEqual((quota["plan_type"], quota["primary_window_duration_mins"]), ("prolite", 10080))
        self.assertTrue(quota["ordinary_usage_allowed"])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(self.state["quota_warning"]["level"], "warning")
        methods = [e.get("method") for e in json_lines(self.out / "rpc.jsonl")]
        self.assertEqual(methods.count("account/rateLimits/updated"), 2)
        self.assertNotIn("item/commandExecution/outputDelta", methods)
        self.assertNotIn("turn/diff/updated", methods)

    def test_reported_effort_full_trace_and_child_failure_do_not_override_root(self):
        self.mode(swarm=True, child_failed=True, reported_effort="high")
        self.state.update(trace="full", sandbox="workspace-write", network="enabled")
        self.assertEqual(self.run_backend(extra_writable_roots=[self.out]), 0)
        self.assertEqual(self.state["reported_turn_effort"], "high")
        self.assertEqual(self.state["effort_confirmation"], "reported")
        policy = self.calls("turn/start")[0]["sandboxPolicy"]
        self.assertTrue(policy["networkAccess"])
        self.assertEqual(policy["writableRoots"], [str(self.work), str(self.out)])
        self.assertEqual((self.work / "value.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        s = self.activity.finish("completed")
        self.assertEqual((s["agents_failed"], s["commands_failed"]), (1, 1))
        self.assertEqual(s["last_failed_command"]["output_tail"], "fixture output tail")
        methods = [e.get("method") for e in json_lines(self.out / "rpc.jsonl")]
        self.assertEqual(methods.count("item/commandExecution/outputDelta"), 2)
        self.assertIn("turn/diff/updated", methods)

    def test_resumed_cumulative_usage_ignores_pre_bind_replay(self):
        self.mode(replay_previous_usage=True)
        self.assertEqual(self.run_backend(), 0)
        first = self.state["last_turn_id"]
        self.assertEqual(self.state["usage"]["observed_total"], PRIMARY)
        self.notifications.clear()
        self.assertEqual(self.run_backend(requested={"model": "fixture-upgrade", "reasoning_effort": "high"}), 0)
        self.assertEqual(self.calls("thread/resume")[0]["threadId"], self.state["thread_id"])
        self.assertEqual(self.calls("turn/start")[1]["model"], "fixture-upgrade")
        self.assertEqual(self.state["usage"]["observed_total"], PRIMARY)
        replay = self.notifications[0]
        self.assertEqual(replay["method"], "thread/tokenUsage/updated")
        self.assertEqual(replay["params"]["turnId"], first)
        latest = json.loads((self.out / "round-usage.json").read_text(encoding="utf-8"))
        self.assertEqual(latest["baselines"][self.state["thread_id"]], PRIMARY)
        self.assertEqual(latest["latest"][self.state["thread_id"]]["input_tokens"], 24)

    def test_local_images_on_start_and_live_steer(self):
        self.mode(hold=True)
        path = self.work / "现场 图.png"
        path.write_bytes(base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))
        image = {"type": "localImage", "path": str(path)}
        self.state.update(evidence_refs=[image], network="inherit")

        def save(event):
            if event == "turn_bound":
                inbox.publish(self.target, "steer", "look again", images=[path])

        self.assertEqual(self.run_backend(save=save), 0)
        start, = self.calls("turn/start")
        steer, = self.calls("turn/steer")
        self.assertNotIn("networkAccess", start["sandboxPolicy"])
        self.assertEqual(start["input"], [{"type": "text", "text": "Inspect"}, image])
        self.assertEqual(steer["input"], [{"type": "text", "text": "look again"}, image])
        self.assertEqual(steer["expectedTurnId"], self.state["last_turn_id"])
        self.assertEqual(inbox.history(self.target)[0]["status"], "turn_completed")

    def host_response(self):
        self.events = []
        actions = HostActions(self.out, self.events.append)
        image = self.out / "panel.png"
        image.write_bytes(b"ui")
        reply = actions.on_request({"id": 17, "method": "item/tool/call", "params": {
            "threadId": "child", "turnId": "child-turn", "tool": "host_capture_ui",
            "arguments": {"target": "panel", "blocking": False}}})
        rid = reply["structuredContent"]["request_id"]
        actions.respond(rid, "fulfilled", "captured", [image], {"origin": "host"})
        return actions

    def test_live_host_response_steers_with_source_and_image_once(self):
        self.mode(hold=True)
        actions = self.host_response()
        row, = actions.deferred()
        self.assertEqual(self.run_backend(deferred_actions=actions), 0)
        self.assertEqual(len(self.calls("turn/start")), 1)
        steer, = self.calls("turn/steer")
        self.assertEqual(steer["expectedTurnId"], self.state["last_turn_id"])
        text, image = steer["input"]
        self.assertEqual(image, {"type": "localImage", "path": row["images"][0]})
        header, note, payload = text["text"].split("\n")
        self.assertEqual(header, f"[Host Action response | request_id={row['request_id']} | "
                         "tool=host_capture_ui | status=fulfilled]")
        self.assertIn("no new user authorization", note)
        self.assertEqual(json.loads(payload), dict(source_thread_id="child", source_turn_id="child-turn",
                         **{k: row[k] for k in ("request_id", "status", "result", "images", "evidence")}))
        saved, = json.loads(actions.path.read_text(encoding="utf-8"))["requests"]
        self.assertEqual(saved["delivery"], "steered")
        self.assertEqual(saved["delivery_turn_id"], self.state["last_turn_id"])
        self.assertEqual(self.events.count("host_action_delivered"), 1)

    def test_stale_steer_falls_back_once_and_preserves_report_even_on_reconcile(self):
        report = "完整验收报告" * 200
        self.mode(hold=True, stale_steer=True, final_text=report, receipt_text="ok")
        actions = self.host_response()
        self.assertEqual(self.run_backend(deferred_actions=actions), 0)
        self.assertEqual(len(self.calls("turn/steer")), 1)
        _, fallback = self.calls("turn/start")
        self.assertEqual(json.loads(fallback["toolOutput"]["output"])["source_thread_id"], "child")
        self.assertEqual(self.state["queue_turns"], 1)
        self.assertEqual(self.state["delivery_turns"], [self.state["last_turn_id"]])
        self.assertEqual(self.events.count("host_action_delivered"), 1)
        last = self.out / "last-message.md"
        self.assertEqual(last.read_text(encoding="utf-8"), report)
        self.assertEqual((self.out / "delivery-1.md").read_text(encoding="utf-8"), "ok")
        self.state.update(turn_pending=True, active_turn_id=self.state["last_turn_id"])
        app.reconcile_run(self.ws, self.state, self.out, self.target, codex_cmd=LAUNCHER, timeout=5)
        self.assertEqual(last.read_text(encoding="utf-8"), report)

    def test_steer_lost_after_completion_keeps_outcome_without_replay(self):
        self.mode(hold=True, disconnect_after_completion=True, final_text="delivery")
        actions = self.host_response()
        self.assertEqual(self.run_backend(deferred_actions=actions), 0)
        self.assertEqual((self.out / "last-message.md").read_text(encoding="utf-8"), "delivery")
        self.assertEqual(len(self.calls("turn/start")), 1)
        saved, = json.loads(actions.path.read_text(encoding="utf-8"))["requests"]
        self.assertEqual(saved["delivery"], "unconfirmed")
        self.assertFalse(actions.deferred())
        self.assertNotIn("host_action_delivered", self.events)

    def test_delivery_timeout_before_binding_preserves_report(self):
        last = self.out / "last-message.md"
        last.write_text("report", encoding="utf-8")
        self.state.update(delivery_pending=True, result_kind="final")
        app.save_partial_progress(self.out, self.state, None, {}, {})
        app.save_partial_progress(self.out, self.state, "t", {"t": "partial"}, {})
        self.assertEqual(last.read_text(encoding="utf-8"), "report")
        self.assertEqual(self.state["result_kind"], "final")

    def check_receipt_budget(self, brake):
        self.mode(hold=True, stale_steer=True)
        actions = self.host_response()
        def save(event):
            if event == "turn_bound":
                self.state.update(soft_brake_accepted=brake, queue_turns=0 if brake else inbox.MAX_QUEUE_TURNS)
        self.assertEqual(self.run_backend(deferred_actions=actions, save=save), 0)
        self.assertEqual(len(self.calls("turn/start")), 1)
        self.assertEqual(len(HostActions(self.out, self.events.append).deferred()), 1)

    def test_soft_brake_keeps_deferred_checkpoint(self):
        self.check_receipt_budget(True)

    def test_exhausted_shared_queue_budget_keeps_deferred_checkpoint(self):
        self.check_receipt_budget(False)

    def test_commentary_only_cannot_leak_into_delivery_or_recovery(self):
        self.mode(commentary_only=True)
        last = self.out / "last-message.md"
        last.write_text("previous answer", encoding="utf-8")
        self.assertEqual(self.run_backend(), 0)
        self.assertFalse(last.exists())
        self.assertEqual(self.state["result_kind"], "none")
        turn = {"items": [{"type": "agentMessage", "phase": "commentary", "text": "partial"},
                          {"type": "agentMessage", "text": "legacy"}]}
        self.assertIsNone(app.final_text(turn, fallback="fallback"))
        self.assertEqual(app.final_text({"items": turn["items"][1:]}), "legacy")
        self.state.update(turn_pending=True, active_turn_id=self.state["last_turn_id"])
        with self.assertRaisesRegex(WorkflowError, "no recoverable final answer"):
            app.reconcile_run(self.ws, self.state, self.out, self.target, codex_cmd=LAUNCHER, timeout=5)
        self.assertTrue(self.state["turn_pending"])
        self.assertFalse(last.exists())

    def test_reconcile_cold_thread_paginates_and_clears_previous_failure_once(self):
        self.mode(ambiguous=True, not_loaded=True, turns_page_size=1, final_text="recovered")
        with self.assertRaisesRegex(RpcError, "ambiguous"):
            self.run_backend()
        self.assertTrue(self.state["turn_pending"])
        self.state.update(status="unknown", failure_reason="timeout", next_action="check", error="timed out")
        path = self.control / "fake-app-thread.json"
        store = json.loads(path.read_text(encoding="utf-8"))
        store["turns"].insert(0, {"id": "unrelated", "status": "completed", "items": []})
        path.write_text(json.dumps(store), encoding="utf-8")
        for _ in range(2):
            app.reconcile_run(self.ws, self.state, self.out, self.target, codex_cmd=LAUNCHER, timeout=5)
        self.assertEqual(self.state["status"], "completed")
        self.assertFalse(self.state["turn_pending"])
        for key in ("failure_reason", "next_action", "error"):
            self.assertNotIn(key, self.state)
        history, = self.state["reconcile_history"]
        self.assertEqual((history["failure_reason"], history["next_action"]), ("timeout", "check"))
        self.assertEqual((self.out / "last-message.md").read_text(encoding="utf-8"), "recovered")
        self.assertFalse(self.calls("thread/read")[0]["includeTurns"])
        self.assertEqual(self.calls("thread/turns/list")[1]["cursor"], "1")
        self.assertEqual(self.calls("thread/resume"), [])
        self.assertEqual(len(self.calls("turn/start")), 1)

    def test_fork_boundaries_persistence_and_consult_leave_source_intact(self):
        with self.client() as rpc:
            source = self.start(rpc)
            first, latest = self.submit(rpc, source), self.submit(rpc, source)
            params = {"threadId": source, "includeTurns": True}
            before = rpc.call("thread/read", params)
            self.assertEqual(rpc.call("thread/queue/list", {"threadId": source}), {"data": []})
            answer = app.sample_thread(rpc, source, latest, "核对", model="fixture-upgrade", effort="high")
            self.assertEqual(answer["sourceTurnId"], latest)
            self.assertEqual(answer["text"], "Fixture consultation")
            self.assertTrue(answer["responseId"])
            self.assertEqual([answer[k] for k in ("inputTokens", "cachedInputTokens", "outputTokens")], [5, 1, 2])
            with self.assertRaises(RpcError):
                app.sample_thread(rpc, source, first, "stale")
            with self.assertRaises(WorkflowError):
                app.sample_thread(rpc, source, "", "missing")
            with self.assertRaises(WorkflowError):
                app.fork_thread(rpc, source, last_turn_id=first, before_turn_id=latest)
            fork = app.fork_thread(rpc, source, last_turn_id=first)["thread"]
            other = app.fork_thread(rpc, source, before_turn_id=latest)["thread"]
            self.assertNotEqual(fork["id"], source)
            self.assertEqual([t["id"] for t in fork["turns"]], [first])
            self.assertEqual(fork["turns"], other["turns"])
            ephemeral = app.fork_thread(rpc, source, ephemeral=True)["thread"]
            with self.assertRaisesRegex(RpcError, "persisted"):
                app.sample_thread(rpc, ephemeral["id"], latest, "invalid")
            self.assertEqual(rpc.call("thread/read", params), before)
        with self.client() as rpc:
            self.assertEqual(rpc.call("thread/read", {"threadId": fork["id"]})["thread"], fork)
            self.assertIsNone(rpc.call("thread/read", {"threadId": ephemeral["id"]})["thread"])
        self.assertEqual(self.calls("thread/sample")[0], {"threadId": source, "prompt": "核对",
                         "expectedTurnId": latest, "model": "fixture-upgrade", "effort": "high"})
        self.assertEqual(self.calls("thread/fork"), [
            {"threadId": source, "ephemeral": False, "lastTurnId": first},
            {"threadId": source, "ephemeral": False, "beforeTurnId": latest},
            {"threadId": source, "ephemeral": True, "excludeTurns": True}])
        self.assertEqual(len(self.calls("turn/start")), 2)

    def test_consult_active_turn_requires_opt_in_and_preserves_steer(self):
        self.mode(hold=True)
        with self.client() as rpc:
            thread = self.start(rpc)
            turn = self.submit(rpc, thread)
            with self.assertRaisesRegex(RpcError, "in-progress"):
                app.sample_thread(rpc, thread, turn, "progress?")
            answer = app.sample_thread(rpc, thread, turn, "progress?", allow_in_progress_turn=True)
            self.assertEqual(answer["sourceTurnId"], turn)
            state = {"thread_id": thread}
            app._brake(rpc, state, turn, lambda: None, lambda _: None)
            self.assertTrue(state["soft_brake_accepted"])
        self.assertTrue(self.calls("thread/sample")[1]["allowInProgressTurn"])
        brake = self.calls("turn/steer")[0]["input"][0]["text"]
        self.assertIn("necessary verification", brake)
        self.assertIn("regression tests", brake)
        self.assertNotIn("do not start another", brake.lower())

    def test_compact_waits_for_terminal_notification_before_tool_output(self):
        with self.client() as rpc:
            thread = self.start(rpc)
            previous = self.notifications.append
            rpc.notify = previous
            compact = app.compact_thread(rpc, thread, timeout=2)
            self.assertIs(rpc.notify, previous)
            self.assertEqual(compact["status"], "completed")
            self.assertEqual(self.notifications[-1]["method"], "turn/completed")
            self.assertEqual(self.notifications[-1]["params"]["turn"], compact)
            result = app.submit_tool_output(rpc, thread, "host_result", "检查通过")
            self.assertNotEqual(result["turn"]["id"], compact["id"])
            with self.assertRaisesRegex(RpcError, "toolOutput"):
                rpc.call("turn/start", {"threadId": thread, "input": [],
                                        "toolOutput": {"toolName": "wrong", "output": "x"}})
        self.assertEqual(self.calls("thread/compact/start"), [{"threadId": thread}])
        self.assertEqual(self.calls("turn/start")[0], {"threadId": thread, "input": [],
                         "toolOutput": {"name": "host_result", "output": "检查通过", "retain": True}})

    def test_compact_failure_propagates_and_restores_listener(self):
        self.mode(compact_failed=True)
        with self.client() as rpc:
            thread = self.start(rpc)
            previous = rpc.notify
            with self.assertRaisesRegex(WorkflowError, "compaction failed"):
                app.compact_thread(rpc, thread, timeout=2)
            self.assertIs(rpc.notify, previous)
        self.assertEqual(self.calls("turn/start"), [])

    def test_busy_compaction_rejects_new_turn_and_steer(self):
        # Close the peer while compacting. No test sleep or timer polling.
        self.mode(compact_delay=30)
        with self.client() as rpc:
            thread = self.start(rpc)
            rpc.notify = self.notifications.append
            self.assertEqual(rpc.call("thread/compact/start", {"threadId": thread}), {})
            rpc.wait(lambda: any(e["method"] == "turn/started" for e in self.notifications))
            turn = self.notifications[-1]["params"]["turn"]["id"]
            with self.assertRaisesRegex(RpcError, "active turn"):
                self.submit(rpc, thread)
            with self.assertRaisesRegex(RpcError, "compaction"):
                rpc.call("turn/steer", {"threadId": thread, "expectedTurnId": turn,
                                       "input": [{"type": "text", "text": "stop"}]})

    def test_interrupt_during_pending_start_routes_both_responses(self):
        self.mode(hold=True, hold_start_reply=True, silent_noise=True)
        with self.client() as rpc:
            thread = self.start(rpc)

            def notify(event):
                self.notifications.append(event)
                if event["method"] == "turn/started":
                    turn = event["params"]["turn"]["id"]
                    self.assertEqual(rpc.call("turn/interrupt", {"threadId": thread, "turnId": turn}), {})

            rpc.notify = notify
            turn = self.submit(rpc, thread)
            rpc.wait(lambda: any(e["method"] == "turn/completed" for e in self.notifications))
            self.assertEqual(rpc.pending, {})
        completed = self.notifications[-1]["params"]["turn"]
        self.assertEqual((completed["id"], completed["status"]), (turn, "interrupted"))
        self.assertEqual(list(self.work.iterdir()), [])

    def test_isolated_review_frozen_evidence_and_forbidden_tool_requests(self):
        self.mode(review_invalid_calls=True, final_text="独立结论")
        providers = []
        with self.client(on_request=lambda event: None, trace="minimal") as rpc:
            rpc.notify = self.notifications.append
            previous, handler = rpc.notify, rpc.on_request
            result = app.run_isolated_review(rpc, self.work, EVIDENCE, model="review-model",
                                             effort="high", verify_provider=providers.append)
            self.assertIs(rpc.notify, previous)
            self.assertIs(rpc.on_request, handler)
        self.assertEqual(providers, ["openai"])
        self.assertEqual(result["isolation_mode"], "isolatedDynamicTools")
        self.assertEqual(result["text"], "独立结论")
        start, = self.calls("thread/start")
        self.assertTrue(start["ephemeral"] and start["isolatedDynamicTools"])
        self.assertEqual(start["sandbox"], "read-only")
        self.assertEqual(start["environments"], [])
        self.assertTrue(start["baseInstructions"] and start["developerInstructions"])
        self.assertEqual(start["model"], "review-model")
        self.assertCountEqual([t["name"] for t in start["dynamicTools"]], ["read_" + k for k in EVIDENCE])
        for tool in start["dynamicTools"]:
            self.assertEqual(tool["inputSchema"], {"type": "object", "properties": {}, "additionalProperties": False})
        turn, = self.calls("turn/start")
        self.assertEqual(turn["threadId"], result["thread_id"])
        self.assertEqual(turn["effort"], "high")
        replies = {row["id"]: row["result"] for row in json_lines(self.control / "fake-app-calls.jsonl")
                   if "result" in row}
        self.assertEqual(len(replies), 7)
        requests = [e for e in self.notifications if e["method"] == "item/tool/call"]
        self.assertCountEqual(replies, [e["id"] for e in requests])
        for request in requests:
            params = request["params"]
            if params["arguments"] or params["threadId"] != result["thread_id"] or params["tool"] == "write_file":
                continue
            value = EVIDENCE[params["tool"].removeprefix("read_")]
            self.assertNotIn(value, turn["input"][0]["text"])
            self.assertEqual(replies.pop(request["id"]), {
                "success": True, "contentItems": [{"type": "inputText", "text": value}]})
        self.assertEqual(len(replies), 3)
        for denied in replies.values():
            self.assertFalse(denied["success"])
            self.assertTrue(denied["errorMessage"])
            self.assertNotIn("contentItems", denied)
        self.assertFalse((self.control / "fake-app-thread.json").exists())
        self.assertEqual(list(self.work.iterdir()), [])
        trace = (self.out / "rpc.jsonl").read_text(encoding="utf-8")
        for value in EVIDENCE.values():
            self.assertNotIn(value, trace)

    def test_rejected_review_provider_receives_no_evidence_or_turn(self):
        self.mode(provider="proxy", isolated_unsupported=True)
        Path(os.environ["AGY_CODEX_CONFIG"]).write_text(
            json.dumps({"routing": {"allowed_providers": ["openai"]}}), encoding="utf-8")
        with self.client() as rpc, self.assertRaisesRegex(WorkflowError, "allowlist"):
            app.run_isolated_review(rpc, self.work, EVIDENCE,
                                    verify_provider=lambda p: routing.verify_provider(self.ws.state_dir, p))
        self.assertEqual(len(self.calls("thread/start")), 2)
        self.assertEqual(self.calls("turn/start"), [])
        for value in EVIDENCE.values():
            self.assertNotIn(value, json.dumps(self.calls("thread/start"), ensure_ascii=False))

    def test_isolation_unsupported_or_nested_only_uses_fresh_read_only_thread(self):
        for index, flag in enumerate(("isolated_unsupported", "isolated_nested")):
            with self.subTest(flag=flag):
                self.mode(**{flag: True})
                with self.client() as rpc:
                    result = app.run_isolated_review(rpc, self.work, EVIDENCE)
                self.assertEqual(result["isolation_mode"], "read-only")
                self.assertEqual(len(self.calls("thread/start")), (index + 1) * 2)
                fallback = self.calls("thread/start")[-1]
                self.assertEqual(fallback["sandbox"], "read-only")
                self.assertNotIn("dynamicTools", fallback)
                self.assertNotIn("isolatedDynamicTools", fallback)
                self.assertEqual(len(self.calls("turn/start")), index + 1)
                turn = self.calls("turn/start")[-1]
                self.assertEqual(turn["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
                self.assertEqual(turn["threadId"], result["thread_id"])
                for value in EVIDENCE.values():
                    self.assertIn(value, turn["input"][0]["text"])
                self.assertEqual(self.calls("thread/resume"), [])
                self.assertEqual(list(self.work.iterdir()), [])

    def test_review_requires_a_final_answer_even_with_tools(self):
        self.mode(commentary_only=True)
        with self.client() as rpc:
            with self.assertRaisesRegex(WorkflowError, "no final answer"):
                app.run_isolated_review(rpc, self.work, EVIDENCE)
        self.assertEqual(len(self.calls("thread/start")), 1)


if __name__ == "__main__":
    unittest.main()
