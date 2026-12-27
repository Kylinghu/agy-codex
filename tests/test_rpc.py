"""Transport-only integration tests with an isolated stdio peer."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from types import SimpleNamespace
import json
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "agy-codex" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from backends.rpc import Client, Interrupted, RpcError, StartupUnavailable, WorkflowError, should_trace
from backends.rpc import request_deadline


PEER = r'''
import json, os, sys

def emit(**fields):
    print(json.dumps(fields), flush=True)

init, held, replies = [], [], []
initialized = False
mode = os.getenv("RPC_MODE")
for line in sys.stdin.buffer:
    msg = json.loads(line)
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params")
    if method == "initialize":
        init.append(params)
        if mode == "legacy" and "capabilities" in params:
            emit(id=rid, error={"code": -32602, "message": "Invalid params"})
        elif mode == "broken":
            emit(id=rid, error={"code": -32603, "message": "broken"})
        else:
            emit(id=rid, result={})
    elif method == "initialized":
        initialized = True
    elif method == "info":
        emit(id=rid, result=[init, initialized, sys.argv[1:]])
    elif method == "batch":
        held.append((rid, params))
        if len(held) == params["count"]:
            for key, value in reversed(held):
                emit(method="step", params=value)
                emit(id=key, result=value)
            held.clear()
    elif method == "stream":
        for name in params:
            emit(method=name, params={"delta": "内容"})
        emit(id=rid, result=True)
    elif method == "reverse":
        for request in params:
            emit(**request)
        reverse_id, need = rid, len(params)
    elif method == "retract":
        emit(method="item/tool/call", id="old", params={})
        emit(method="serverRequest/resolved", params={"requestId": "old", "threadId": "t"})
        emit(id=rid, result=True)
    elif method is None:
        replies.append(msg)
        if len(replies) == need:
            emit(id=reverse_id, result=replies)
            replies.clear()
    elif method == "hold":
        held.append(rid)
        emit(method="held", params={"id": rid})
    elif method == "release":
        for key in held:
            emit(id=key, result="late")
        held.clear()
        emit(method="turn/completed", params={})
        emit(id=rid, result="ok")
    elif method == "error":
        emit(id=rid, error={"code": -32001, "message": "oops", "data": params})
    elif method == "invalid":
        emit(id=rid)
    elif method == "malformed":
        print("[]", flush=True)
    elif method == "exit":
        sys.exit(3)
    else:
        emit(id=rid, result=params)
'''


class TransportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rpc-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.peer = self.root / "peer.py"
        self.peer.write_text(PEER, encoding="utf-8")

    def client(self, mode="", **kwargs):
        return Client(self.root, [sys.executable, "-B", "-X", "utf8", str(self.peer)],
                      self.root, timeout=5, extra_env={"RPC_MODE": mode}, **kwargs)

    def trace(self):
        return [json.loads(line) for line in
                (self.root / "rpc.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_initialize_provider_opt_out_and_cleanup(self):
        seen = []
        with self.client(requested={"model_provider": "fixture"}, on_pid=lambda *a: seen.append(a),
                         opt_out_notification_methods=["turn/diff/updated"]) as rpc:
            init, ready, argv = rpc.call("info", {})
            self.assertTrue(ready)
            self.assertEqual(len(init), 1)
            self.assertEqual(init[0]["capabilities"], {
                "experimentalApi": True, "optOutNotificationMethods": ["turn/diff/updated"]})
            self.assertEqual(argv, ["app-server", "--listen", "stdio://", "-c", 'model_provider="fixture"'])
        rpc.close()
        self.assertEqual(seen, [(rpc.p.pid, True), (rpc.p.pid, False)])
        self.assertIsNotNone(rpc.p.poll())
        self.assertFalse(rpc.reader.is_alive() or rpc.writer.is_alive())
        self.assertTrue(all(s.closed for s in (rpc.err, rpc.trace, rpc.p.stdin, rpc.p.stdout)))

    def test_stdio_launch_preserves_group_and_hides_windows_gate(self):
        with mock.patch("backends.rpc.subprocess.Popen", wraps=subprocess.Popen) as launch:
            with self.client() as rpc:
                self.assertTrue(rpc.call("info", {})[1])
                options = launch.call_args.kwargs
                if sys.platform == "win32":
                    self.assertTrue(options["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP)
                    self.assertTrue(options["creationflags"] & subprocess.CREATE_NO_WINDOW)
                else:
                    self.assertTrue(options["start_new_session"])

    def test_legacy_initialization_and_startup_error(self):
        with self.client("legacy") as rpc:
            init, ready, _ = rpc.call("info", {})
            self.assertTrue(ready)
            self.assertEqual(init[0]["capabilities"], {"experimentalApi": True})
            self.assertEqual(init[1:], [{"clientInfo": init[0]["clientInfo"]}])
            self.assertEqual(rpc.capabilities, {})
        broken = self.client("broken")
        with self.assertRaisesRegex(StartupUnavailable, "broken"):
            with broken:
                self.fail("unexpected successful startup")
        self.assertIsNotNone(broken.p.poll())
        self.assertEqual(broken.seq, 1)

    def test_concurrent_reverse_order_and_owner_dispatch(self):
        received = []
        with self.client() as rpc, ThreadPoolExecutor(max_workers=8) as pool:
            rpc.notify = lambda e: received.append((e["params"], threading.current_thread()))
            values = [{"count": 8, "index": i} for i in range(8)]
            calls = [pool.submit(rpc.call, "batch", value) for value in values]
            self.assertEqual([call.result() for call in calls], values)
            self.assertEqual(received, [])
            rpc.drain_notifications()
            expected = [(e["params"], threading.current_thread()) for e in self.trace()]
            self.assertEqual(len(expected), 8)
            self.assertEqual(received, expected)
            self.assertFalse(rpc.pending)

    def test_notification_can_block_and_reenter_without_stalling_reader(self):
        owner = threading.current_thread()
        seen = []
        with self.client() as rpc, ThreadPoolExecutor(max_workers=1) as pool:
            def notify(event):
                self.assertIs(threading.current_thread(), owner)
                seen.append(event["method"])
                if len(seen) == 1:
                    # A slow callback cannot keep another caller from receiving a reply.
                    self.assertEqual(pool.submit(rpc.call, "echo", "parallel").result(2), "parallel")
                    self.assertEqual(rpc.call("echo", "nested"), "nested")

            rpc.notify = notify
            self.assertTrue(rpc.call("stream", ["first", "second"]))
            self.assertEqual(seen, ["first", "second"])
            rpc.notify = lambda e: seen.append("new")
            rpc.call("stream", ["third"])
            self.assertEqual(seen, ["first", "second", "new"])

    def test_reverse_requests_default_denial_and_async_tool_reply(self):
        with self.client() as rpc:
            approvals = ["item/commandExecution/requestApproval", "item/fileChange/requestApproval"]
            actual = rpc.call("reverse", [{"method": m, "id": i} for i, m in enumerate(approvals)])
            self.assertEqual(actual, [{"id": i, "result": {"decision": "decline"}} for i in range(2)])
            self.assertEqual(rpc.call("reverse", [{"method": "unknown", "id": "x"}])[0]["error"]["code"],
                             -32601)
            owner = threading.current_thread()
            release = threading.Event()

            def handler(event):
                if event["id"] == "slow":
                    self.assertTrue(release.wait(2))
                    self.assertIsNot(threading.current_thread(), owner)
                    return rpc.call("echo", {"success": True, "structuredContent": "private result"})
                release.set()
                raise RuntimeError("private error")

            rpc.on_request = handler
            requests = [{"method": "item/tool/call", "id": key, "params": {"tool": "private tool"}}
                        for key in ("slow", rpc.seq + 1)]
            result = {r["id"]: r for r in rpc.call("reverse", requests)}
            self.assertEqual(result["slow"]["result"], {"success": True, "structuredContent": "private result"})
            self.assertEqual(result[requests[1]["id"]]["error"]["code"], -32603)
            self.assertNotIn("private", str(self.trace()))

    def blocked_handler(self):
        release = threading.Event()
        workers = queue.SimpleQueue()
        self.addCleanup(release.set)

        def handler(event):
            workers.put(threading.current_thread())
            release.wait(2)
            return {"success": True}

        def finish():
            release.set()
            worker = workers.get(timeout=1)
            worker.join(1)
            self.assertFalse(worker.is_alive())

        return handler, finish

    def test_reverse_deadline_is_frozen_before_grace_extension(self):
        def handler(event):
            rpc.deadline += 30
            return request_deadline.get()
        with self.client(on_request=handler) as rpc:
            rpc.request_timeout = 35
            original = rpc.deadline
            response, = rpc.call("reverse", [{"method": "item/tool/call", "id": 13}])
            self.assertEqual(response["result"], original)
            self.assertEqual(request_deadline.get(), float("inf"))

    def test_reverse_timeout_returns_one_error_and_discards_late_result(self):
        handler, finish = self.blocked_handler()
        with self.client(on_request=handler) as rpc:
            rpc.request_timeout = 0.05
            response, = rpc.call("reverse", [{"method": "item/tool/call", "id": 13}])
            self.assertEqual(response["error"]["code"], -32000)
            finish()
            rpc.on_request = None
            second, = rpc.call("reverse", [{"method": "unknown", "id": 14}])
            self.assertEqual(second["id"], 14)

    def test_server_resolution_invalidates_pending_tool_result(self):
        handler, finish = self.blocked_handler()
        with self.client(on_request=handler) as rpc:
            seen = []
            rpc.notify = lambda e: seen.append(e["method"])
            rpc.call("retract", {})
            self.assertEqual(seen, ["item/tool/call", "serverRequest/resolved"])
            finish()
            rpc.on_request = None
            reply, = rpc.call("reverse", [{"method": "item/permissions/requestApproval", "id": 15}])
            self.assertEqual(reply, {"id": 15, "result": {"permissions": {}}})

    def test_writer_skips_requests_that_expired_before_it_could_send(self):
        rpc = self.client()
        rpc.p = SimpleNamespace(stdin=BytesIO())
        with self.assertRaises(Interrupted):
            rpc.call("turn/steer", {"threadId": "target"}, timeout=0.01)
        self.assertFalse(rpc.pending)
        rpc.send({"method": "initialized", "params": {}})
        rpc.outgoing.put(None)
        rpc._write(False)
        self.assertEqual(json.loads(rpc.p.stdin.getvalue()), {"method": "initialized", "params": {}})

    def test_call_timeout_cancel_check_and_late_reply(self):
        with self.client() as rpc:
            seen = []
            rpc.notify = lambda event: seen.append(event["method"])

            def expire_after_delivery():
                if seen:
                    rpc.deadline = time.monotonic()

            with self.assertRaisesRegex(Interrupted, "RPC/Turn timeout"):
                rpc.call("hold", {}, check=expire_after_delivery)
            rpc.deadline = time.monotonic() + 3
            with self.assertRaisesRegex(Interrupted, "canceled"):
                rpc.call("hold", {}, check=lambda: rpc.cancel.set() if len(seen) == 2 else None)
            rpc.cancel.clear()
            self.assertEqual(rpc.call("release", {}), "ok")
            self.assertEqual(seen, ["held", "held", "turn/completed"])
            self.assertFalse(rpc.pending)
            with self.assertRaises(RpcError) as caught:
                rpc.call("error", {"kind": "quota"})
            self.assertEqual((caught.exception.code, caught.exception.message, caught.exception.data),
                             (-32001, "oops", {"kind": "quota"}))
            with self.assertRaisesRegex(WorkflowError, "missing result"):
                rpc.call("invalid", {})

    def test_wait_pumps_notifications_and_uses_dynamic_deadline(self):
        with self.client() as rpc, ThreadPoolExecutor(max_workers=1) as pool:
            seen = []
            rpc.notify = lambda e: seen.append(e["method"])
            future = pool.submit(rpc.call, "hold", {})
            rpc.wait(lambda: "held" in seen, timeout=2)
            rpc.deadline = time.monotonic() + 0.01

            def tick():
                rpc.deadline += 1
                rpc.call("release", {})

            rpc.wait(lambda: "turn/completed" in seen, tick=tick)
            self.assertEqual(future.result(), "late")
            with self.assertRaises(Interrupted):
                rpc.wait(lambda: False, timeout=0.01)

    def test_eof_wakes_every_pending_caller(self):
        with self.client() as rpc, ThreadPoolExecutor(max_workers=3) as pool:
            seen = []
            rpc.notify = seen.append
            calls = [pool.submit(rpc.call, "hold", {}) for _ in range(3)]
            rpc.wait(lambda: len(seen) == 3)
            with self.assertRaisesRegex(WorkflowError, "transport closed"):
                rpc.call("exit", {})
            for call in calls:
                with self.assertRaisesRegex(WorkflowError, "transport closed"):
                    call.result(1)
            self.assertFalse(rpc.pending)

    def test_cancel_and_close_wake_pending_callers(self):
        with self.client() as rpc, ThreadPoolExecutor(max_workers=1) as pool:
            seen = []
            rpc.notify = seen.append
            pending = pool.submit(rpc.call, "hold", {})
            rpc.wait(lambda: len(seen) == 1)
            rpc.cancel.set()
            with self.assertRaisesRegex(Interrupted, "canceled"):
                pending.result(1)
            with self.assertRaisesRegex(Interrupted, "canceled"):
                rpc.call("stream", ["must-not-send"])
            rpc.cancel.clear()
            pending = pool.submit(rpc.call, "hold", {})
            rpc.wait(lambda: len(seen) == 2)
            rpc.close()
            with self.assertRaisesRegex(WorkflowError, "transport closed"):
                pending.result(1)
            self.assertFalse(rpc.pending)
            self.assertEqual([e["method"] for e in seen], ["held", "held"])

    def test_notification_exception_does_not_poison_later_calls(self):
        with self.client() as rpc:
            def abort(event):
                raise Interrupted("projection aborted")

            rpc.notify = abort
            with self.assertRaisesRegex(Interrupted, "projection aborted"):
                rpc.call("stream", ["turn/started"])
            self.assertFalse(rpc.pending)
            self.assertEqual(rpc.call("echo", "still here"), "still here")

    def test_invalid_frame_stops_client(self):
        with self.client() as rpc:
            with self.assertRaisesRegex(WorkflowError, "Invalid App Server JSON-RPC"):
                rpc.call("malformed", {})

    def test_trace_filter_does_not_change_live_events(self):
        names = ["turn/started", "turn/diff/updated", "item/commandExecution/outputDelta",
                 "account/rateLimits/updated", "item/agentMessage/delta", "turn/completed", "account/updated"]
        for mode, expected in (("normal", [0, 3, 4, 5]), ("full", list(range(6))), ("minimal", [0, 3, 5])):
            with self.subTest(trace=mode):
                before = len(self.trace()) if (self.root / "rpc.jsonl").exists() else 0
                with self.client(trace=mode) as rpc:
                    seen = []
                    rpc.notify = seen.append
                    rpc.call("stream", names)
                    self.assertEqual([e["method"] for e in seen], names)
                    self.assertEqual(seen[2]["params"]["delta"], "内容")
                    kept = self.trace()[before:]
                    self.assertEqual(kept, [seen[i] for i in expected])
                    self.assertEqual(kept, [e for e in seen if should_trace(e, mode)])


if __name__ == "__main__":
    unittest.main()
