"""Run-owner Host Actions, reverse RPC and deferred Turn delivery."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

from test_rpc import PEER  # Also installs the local scripts directory on sys.path.
from backends.rpc import Client, RpcError
from bridge.actions import HostActions
from common import read_json
import inbox


def request(rid="call-1", *, blocking=True, **args):
    return {"id": 72, "method": "item/tool/call", "params": {
        "threadId": "thread", "turnId": "turn", "callId": rid, "tool": "host_request_decision",
        "arguments": {"question": "选择方案", "options": ["A", "B"], "blocking": blocking, **args},
    }}


def accepted(rid):
    return {"structuredContent": {
        "status": "accepted_async", "request_id": rid,
        "note": "Host is fulfilling this request asynchronously; continue independent work or emit checkpoint if blocked.",
    }, "success": True}


class HostActionsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="host-actions-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.events = []
        self.created = threading.Event()
        self.actions = HostActions(self.root, self.changed)

    def rows(self):
        return read_json(self.root / "host-actions.json")["requests"]

    def submit_async(self, event):
        reply = self.actions.on_request(event)
        rid = reply["structuredContent"]["request_id"]
        self.assertEqual(reply, accepted(rid))
        return rid

    def changed(self, event):
        # The owner can publish both projections at callback time.
        rows = self.rows()
        self.assertEqual(self.actions.pending(), [r for r in rows if r["status"] == "pending"])
        self.assertEqual(self.actions.deferred(), [r for r in rows if r["delivery"] == "deferred"])
        self.events.append(event)
        if event == "host_action_created":
            self.created.set()

    def test_five_closed_schemas_and_matching_calls(self):
        tools = self.actions.tools()
        expected = {
            "host_prepare_dependencies": dict(workspace=".", ecosystem="pip", manifest="requirements.txt",
                                              missing=["pytest"], reason="tests"),
            "host_capture_ui": dict(target="window", viewport="800x600", theme="light", steps=["open"],
                                    focus_hint="menu", reason="layout"),
            "host_run_validation": dict(workspace=".", suite="unit", target="core", reason="regression"),
            "host_git_operation": dict(workspace=".", operation="switch", target_branch="next", reason="review"),
            "host_request_decision": dict(question="which?", options=["A", "B"], context="plan"),
        }
        self.assertEqual([t["name"] for t in tools], list(expected))
        for tool in tools:
            name = tool["name"]
            schema = tool["inputSchema"]
            args = dict(expected[name], blocking=False)
            self.assertEqual(list(schema["properties"]), list(args))
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual(schema["properties"]["blocking"]["type"], "boolean")
            event = request(name)
            event["params"].update(tool=name, arguments=args)
            self.submit_async(event)
        self.assertEqual([r["name"] for r in self.actions.pending()], list(expected))

    def test_rejects_unknown_tools_and_malformed_args_without_publication(self):
        self.assertIsNone(self.actions.on_request({"method": "item/permissions/requestApproval"}))
        for changes in ({"tool": "shell"}, {"arguments": {}}, {"arguments": {"question": "x", "command": "x"}},
                        {"arguments": {"question": "x", "blocking": "false"}}, {"callId": ""}):
            event = request()
            event["params"].update(changes)
            self.assertFalse(self.actions.on_request(event)["success"])
        self.assertEqual(self.events, [])
        self.assertEqual(self.actions.pending(), [])

    def test_live_reverse_rpc_sync_response_and_inbox_steer(self):
        self.assertEqual(self.actions.sync_timeout, 30)
        state = {"status": "running", "backend": "app-server", "activity": "waiting_host_action"}
        target = inbox.InboxTarget(self.root / "inbox", "run", lambda: state, lambda *_: None)
        inbox.open_window(target, state)
        image = self.root / "窗口.png"
        image.write_bytes(b"ui")
        with Client(self.root, [sys.executable, "-B", "-X", "utf8", "-c", PEER], self.root,
                    timeout=8, on_request=self.actions.on_request) as client, ThreadPoolExecutor(1) as pool:
            future = pool.submit(client.call, "reverse", [request()])
            try:
                self.assertTrue(self.created.wait(3))
                pending, = self.actions.pending()
                message = inbox.publish(target, "steer", "新信息", images=[image])
                saved, = inbox.history(target)
                self.assertEqual(saved["id"], message["id"])
                self.assertEqual(saved["images"], [str(image)])
                self.actions.respond(pending["request_id"], "fulfilled", "B", [image], {"source": "user"})
                reply, = future.result(timeout=3)
            finally:
                self.actions.close()
        self.assertEqual(reply["id"], 72)
        self.assertTrue(reply["result"]["success"])
        item, = reply["result"]["contentItems"]
        self.assertEqual(item["type"], "inputText")
        self.assertEqual(json.loads(item["text"]), {
            "request_id": pending["request_id"], "status": "fulfilled", "result": "B",
            "images": [str(image)], "evidence": {"source": "user"}})
        self.assertEqual(self.events, ["host_action_created", "host_action_responded"])
        self.assertFalse(self.actions.pending() or self.actions.deferred())

    def test_nonblocking_and_timeout_reply_on_original_rpc_ids(self):
        self.actions = HostActions(self.root, self.changed, sync_timeout=0.01)
        with Client(self.root, [sys.executable, "-B", "-X", "utf8", "-c", PEER], self.root,
                    timeout=8, on_request=self.actions.on_request) as client:
            for call_id, blocking in (("no-wait", False), ("timeout", True)):
                event = dict(request(call_id, blocking=blocking), id="rpc-" + call_id)
                reply, = client.call("reverse", [event])
                rid = self.actions.pending()[-1]["request_id"]
                self.assertEqual(reply, {"id": event["id"], "result": accepted(rid)})
        self.assertEqual(self.events, ["host_action_created", "host_action_created", "host_action_deferred"])
        self.assertEqual(len(self.actions.pending()), 2)
        self.assertEqual(self.actions.deferred(), [])
        self.actions.respond(rid, "declined", "no authorization")
        self.assertEqual([r["request_id"] for r in self.actions.deferred()], [rid])

    def test_reverse_watchdog_shortens_sync_wait_and_beats_timeout(self):
        with Client(self.root, [sys.executable, "-B", "-X", "utf8", "-c", PEER], self.root,
                    timeout=8, on_request=self.actions.on_request) as client:
            for key, duration in (("short", 1.2), ("immediate", .7)):
                client.request_timeout = duration
                reply, = client.call("reverse", [request(key)])
                row = self.actions.pending()[-1]
                self.assertEqual(reply["result"], accepted(row["request_id"]))
                self.assertEqual(row["delivery"], "async")
        self.assertEqual(self.events.count("host_action_deferred"), 1)

    def test_ambiguous_steer_never_replayed_after_restart(self):
        for index, result in enumerate(({"turnId": "wrong"}, OSError("lost"), TimeoutError(),
                                        RpcError("turn/steer", {"code": -32603}))):
            rid = self.submit_async(request(str(index), blocking=False))
            self.actions.respond(rid, "declined", "no")
            client = mock.Mock()
            client.call.side_effect = [result]
            self.actions.steer(client, "thread", "turn")
            restored = HostActions(self.root, self.changed)
            restored.steer(client, "thread", "turn")
            self.assertIsNone(restored.deliver(client, "thread"))
            self.assertEqual(client.call.call_count, 1)
            self.assertEqual(self.rows()[-1]["delivery"], "unconfirmed")

    def test_rejected_steer_only_allows_native_fallback(self):
        rid = self.submit_async(request(blocking=False))
        self.actions.respond(rid, "fulfilled", "A")
        client = mock.Mock()
        client.call.side_effect = [RpcError("turn/steer", {"code": -32600}), {"turn": {"id": "next"}}]
        self.actions.steer(client, "thread", "turn")
        self.actions = HostActions(self.root, self.changed)
        self.actions.steer(client, "thread", "turn")
        self.actions.deliver(client, "thread")
        self.assertEqual([c.args[0] for c in client.call.call_args_list], ["turn/steer", "turn/start"])
        self.assertEqual(self.rows()[0]["delivery"], "delivered")

    def test_offline_app_server_releases_original_turn_before_deferred_output(self):
        peer = Path(__file__).resolve().with_name("fake_app_server.py")
        call = {"tool": "host_capture_ui", "arguments": {"target": "panel", "blocking": False}}
        (self.root / "fake-app-control.json").write_text(json.dumps({"host_calls": [call]}), encoding="utf-8")
        completed = []
        with Client(self.root, [sys.executable, "-B", str(peer)], self.root, timeout=8,
                    extra_env={"AGY_FAKE_CONTROL_DIR": str(self.root)}, on_request=self.actions.on_request) as client:
            def notify(event):
                if event["method"] == "turn/completed":
                    completed.append(event["params"]["turn"]["id"])

            client.notify = notify
            thread_id = client.call("thread/start", {"cwd": str(self.root), "sandbox": "read-only",
                                                     "dynamicTools": self.actions.tools()})["thread"]["id"]
            first = client.call("turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": "test"}]})
            client.wait(lambda: first["turn"]["id"] in completed)
            row, = self.actions.pending()
            image = self.root / "panel.png"
            image.write_bytes(b"ui")
            self.actions.respond(row["request_id"], "fulfilled", "captured", [image])
            followup = self.actions.deliver(client, thread_id, turn_params={"sandboxPolicy": {"type": "readOnly"}})
            client.wait(lambda: followup["turn"]["id"] in completed)
            self.assertIsNone(self.actions.deliver(client, thread_id))
        self.assertEqual(len(completed), 2)
        self.assertNotEqual(*completed)
        self.assertEqual(self.rows()[0]["delivery_turn_id"], completed[1])
        self.assertFalse(self.actions.pending() or self.actions.deferred())

    def test_call_identity_is_scoped_to_thread_turn_and_falls_back_to_rpc_id(self):
        # Another writer can publish between the callback's two reads. Compare
        # projections after the writers finish, and count every notification.
        self.actions = HostActions(self.root, self.events.append)
        events = [request(blocking=False) for _ in range(4)]
        events[1]["params"]["threadId"] = "child"
        events[2]["params"]["turnId"] = "next"
        del events[3]["params"]["callId"]
        events[3]["id"] = 0
        with ThreadPoolExecutor(4) as pool:
            ids = list(pool.map(self.submit_async, events))
        self.assertEqual(len(set(ids)), 4)
        self.assertNotIn("call-1", ids)
        self.assertEqual([self.submit_async(event) for event in events], ids)
        self.assertEqual(len(self.actions.pending()), 4)
        self.assertEqual(self.actions.pending(), self.rows())
        self.assertEqual(self.events, ["host_action_created"] * 4)

    def test_sync_decline_before_wait_is_replayed_without_another_callback(self):
        def answer(event):
            self.events.append(event)
            if event == "host_action_created":
                row, = self.actions.pending()
                self.actions.respond(row["request_id"], "declined", "未获授权")

        self.actions = HostActions(self.root, answer)
        reply = self.actions.on_request(request())
        self.assertFalse(reply["success"])
        item, = reply["contentItems"]
        self.assertEqual(item["type"], "inputText")
        self.assertEqual(json.loads(item["text"])["result"], "未获授权")
        self.assertEqual(self.actions.on_request(dict(request(), id=80)), reply)
        self.assertEqual(self.events, ["host_action_created", "host_action_responded"])
        self.assertFalse(self.actions.pending() or self.actions.deferred())

    def test_duplicate_request_and_response_keep_first_result(self):
        event = request(blocking=False)
        rid = self.submit_async(event)
        self.assertEqual(rid, self.submit_async(dict(event, id=99)))
        self.assertFalse(self.actions.on_request(request(blocking=False, question="different"))["success"])
        for key, status in (("unknown", "fulfilled"), (rid, "completed")):
            with self.assertRaises(ValueError):
                self.actions.respond(key, status)
        self.assertEqual(len(self.actions.pending()), 1)
        answer = self.actions.respond(rid, "declined", "no")
        self.assertEqual(self.actions.respond(rid, "fulfilled", "changed"), answer)
        answer["arguments"]["options"].clear()
        self.assertEqual(self.actions.deferred()[0]["arguments"]["options"], ["A", "B"])
        self.assertEqual(self.events, ["host_action_created", "host_action_responded"])
        self.assertEqual(len(self.rows()), 1)

    def test_concurrent_answers_have_one_persisted_winner(self):
        rid = self.submit_async(request(blocking=False))
        ready = threading.Barrier(2, timeout=3)

        def respond(status):
            ready.wait()
            return self.actions.respond(rid, status, status)

        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(respond, ["fulfilled", "declined"])
        self.assertEqual(first, second)
        self.assertEqual(self.rows(), [first])
        self.assertEqual(self.events, ["host_action_created", "host_action_responded"])
        self.assertEqual(self.actions.deferred(), [first])

    def test_deliver_one_native_turn_at_a_time_inherits_model_and_sandbox(self):
        image = self.root / "shot.png"
        image.write_bytes(b"sample")
        for call_id in ("first", "second"):
            rid = self.submit_async(request(call_id, blocking=False))
            self.actions.respond(rid, "fulfilled", "选 B", [image], {"ref": call_id})
        client = mock.Mock()
        params = {"model": "test", "sandboxPolicy": {"type": "readOnly"}, "input": ["old"]}
        native = {"turn": {"id": "turn-2"}, "extra": 1}

        def start(method, payload):
            self.assertIsNone(self.actions.deliver(client, "thread"))
            return native

        client.call.side_effect = start
        self.assertIsNone(self.actions.deliver(client, "other"))
        self.assertIs(self.actions.deliver(client, "thread", turn_params=params), native)
        client.call.assert_called_once()
        method, payload = client.call.call_args.args
        self.assertEqual(method, "turn/start")
        self.assertEqual(payload["model"], "test")
        self.assertEqual(payload["sandboxPolicy"], params["sandboxPolicy"])
        self.assertEqual(payload["input"], [{"type": "localImage", "path": str(image)}])
        self.assertEqual(payload["toolOutput"]["name"], "host_request_decision")
        self.assertEqual(json.loads(payload["toolOutput"]["output"]), {
            "request_id": self.rows()[0]["request_id"], "result": "选 B", "status": "fulfilled",
            "evidence": {"ref": "first"}, "images": [str(image)]})
        self.assertEqual(self.rows()[0]["delivery_turn_id"], "turn-2")
        self.assertEqual([r["call_id"] for r in self.actions.deferred()], ["second"])
        client.call.side_effect = None
        client.call.return_value = {"turn": {"id": "turn-3"}}
        self.actions.deliver(client, "thread")
        self.assertIsNone(self.actions.deliver(client, "thread"))
        self.assertEqual(client.call.call_count, 2)
        self.assertEqual(self.events.count("host_action_delivered"), 2)

    def test_failed_submission_preserves_checkpoint(self):
        rid = self.submit_async(request(blocking=False))
        row = self.actions.respond(rid, "fulfilled", "A")
        client = mock.Mock()
        client.call.side_effect = RpcError("turn/start", {"code": -32602, "message": "unsupported"})
        with self.assertRaises(RpcError):
            self.actions.deliver(client, "thread")
        self.assertEqual(self.actions.deferred(), [row])
        self.assertEqual(self.rows(), [row])
        self.assertNotIn("host_action_delivered", self.events)

    def test_lost_delivery_response_does_not_reinject(self):
        for received in (False, True):
            rid = self.submit_async(request(str(received), blocking=False))
            self.actions.respond(rid, "fulfilled", "A")
            client = mock.Mock()
            def drop(*args):
                if received:
                    self.actions.bind_delivery("turn-2")
                raise OSError("disconnected")
            client.call.side_effect = drop
            with self.assertRaises(OSError):
                self.actions.deliver(client, "thread")
            restored = HostActions(self.root, self.changed)
            self.assertFalse(restored.deferred())
            self.assertEqual(self.rows()[-1]["delivery"], "delivered" if received else "unconfirmed")
            self.assertIsNone(restored.deliver(client, "thread"))

    def test_cancel_wakes_waiter_clears_all_pending_and_archives_late_answer(self):
        self.actions.on_request(request("async", blocking=False))
        self.created.clear()
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(self.actions.on_request, request())
            try:
                self.assertTrue(self.created.wait(2))
            finally:
                self.actions.close()
            reply = waiting.result(timeout=2)
            self.assertFalse(reply["success"])
            self.assertEqual(reply["contentItems"][0]["type"], "inputText")
        self.actions.close()
        self.assertEqual(self.events.count("host_action_closed"), 1)
        self.assertEqual(self.actions.pending(), [])
        self.assertFalse(self.actions.on_request(request("new"))["success"])
        self.assertTrue(all(r["status"] == "cancelled" for r in self.rows()))
        self.actions = HostActions(self.root, self.changed)
        rid = self.rows()[1]["request_id"]
        late = self.actions.respond(rid, "fulfilled", "late", terminal=True)
        self.assertEqual(late["delivery"], "archived")
        self.assertEqual(self.actions.respond(rid, "declined", terminal=True), late)
        self.assertFalse(self.actions.pending() or self.actions.deferred())
        self.assertIsNone(self.actions.deliver(None, "thread"))
        self.assertEqual(self.rows()[1], late)

    def test_terminal_reply_after_owner_exit_clears_orphaned_pending(self):
        for rid in ("x", "y"):
            self.actions.on_request(request(rid, blocking=False))
        self.actions = HostActions(self.root, self.changed)
        self.actions.respond(self.rows()[0]["request_id"], "declined", "late", terminal=True)
        self.assertFalse(self.actions.pending() or self.actions.deferred())
        self.assertEqual([r["delivery"] for r in self.rows()], ["archived", "archived"])

    def test_publication_failure_never_notifies_or_loses_pending(self):
        rid = self.submit_async(request(blocking=False))
        with mock.patch("bridge.actions.atomic_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.actions.respond(rid, "fulfilled")
        self.assertEqual(self.actions.pending(), self.rows())
        self.assertEqual(self.events, ["host_action_created"])
