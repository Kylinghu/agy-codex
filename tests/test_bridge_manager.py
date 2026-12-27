"""Exercise the real process boundaries against the offline 0.180 peer."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest import mock

from support import FAKE_APP, OfflineCase, SCRIPTS
from bridge import ipc, manager
from bridge.run_owner import Owner
from backends.rpc import Client, RpcError
from common import read_json
from platform_windows import pid_alive
import runtime
import inbox

DECISION = {"tool": "host_request_decision", "arguments": {"question": "Which result?", "options": ["a", "b"]}}


def eventually(check, timeout=8):
    end = time.monotonic() + timeout
    while not check():
        if time.monotonic() > end:
            raise AssertionError("Condition did not become true before the deadline")
        time.sleep(.025)


class BridgeTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.cwd = self.make_nongit()
        self.ws = runtime.resolve_workspace(self.cwd)
        self.endpoint = self.state_root / "manager.json"
        self.child = None
        self.addCleanup(self.shutdown)

    def start(self, **mode):
        self.mode(**mode)
        self.child = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), str(self.state_root)])
        eventually(lambda: self.endpoint.exists() or self.child.poll() is not None)
        self.assertIsNone(self.child.poll())

    def shutdown(self):
        manager_pid = read_json(self.endpoint)["pid"] if self.endpoint.exists() else None
        if self.endpoint.exists():
            try:
                if (self.state_root / "run-index.json").exists():
                    for row in read_json(self.state_root / "run-index.json").values():
                        if row["managed"] and row["status"] == "running":
                            with contextlib.suppress(ValueError, OSError):
                                ipc.call(self.endpoint, "control", dict(run_id=row["run_id"], action="kill"))
                eventually(lambda: not self.endpoint.exists() or
                           ipc.call(self.endpoint, "stop_if_idle", {})["stopping"])
            except (OSError, ValueError):
                pass
        if self.child and self.child.poll() is None:
            self.child.wait(6)
        eventually(lambda: not pid_alive(manager_pid) and not self.endpoint.exists() and
                   not list((self.state_root / "owners").glob("*.json")))

    def call(self, method, **params):
        return manager.request(self.state_root, method, params)

    def submit(self, cwd=None, **args):
        submitted = self.call("submit", **{"cwd": str(cwd or self.cwd), "prompt": "check", **args})
        self.assertEqual(submitted["status"], "running")
        return submitted["run_id"]

    def observe(self, rid, **kw):
        return manager.wait(rid, timeout=10, data_dir=self.state_root, **kw)

    def wait_cli(self, *args, **env):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "user_cli.py"), "wait",
                               *map(str, args), "--json"], capture_output=True, timeout=12,
                              env=dict(os.environ, **env))

    def test_demand_start_concurrent_token_and_idle_exit(self):
        with mock.patch.dict(os.environ, AGY_CODEX_IDLE_SECONDS="0.45"):
            with ThreadPoolExecutor(6) as clients:
                pids = list(clients.map(lambda _: self.call("ping")["pid"], range(6)))
        self.assertEqual(len(set(pids)), 1)
        info = read_json(self.endpoint)
        self.assertEqual(len(bytes.fromhex(info["token"])), 32)
        if os.name != "nt":
            self.assertEqual(self.endpoint.stat().st_mode & 0o777, 0o600)
        bad = dict(info, token="x")
        with self.assertRaisesRegex(ValueError, "token"):
            ipc.exchange(ipc.connect(info), bad, "inspect", {})
        eventually(lambda: not self.endpoint.exists() and not pid_alive(info["pid"]))

    def test_deep_inbox_supports_claim_requeue_and_ack(self):
        directory = self.tmp / ("a" * 74) / ("b" * 74) / ("c" * 45)
        state = dict(status="running", backend="app-server", activity="waiting_host_action")
        target = inbox.InboxTarget(directory, "RUN-deep", lambda: state, lambda *_: None)
        window = inbox.open_window(target, state)
        message = inbox.publish(target, "steer", "修正")
        (path, _), = inbox.records(window, "pending")
        self.assertGreater(len(str(path)), 260)
        inbox.requeue(window, inbox.claim(window, path))
        queued, _ = inbox.drain(target, state, window, allow_queue=True, reason="done")
        inbox.ack(target, queued[0], "turn_completed")
        saved, = inbox.history(target)
        self.assertEqual((saved["id"], saved["status"]), (message["id"], "turn_completed"))

    def test_concurrent_observers_receive_same_persisted_terminal_cursor(self):
        self.start(hold=True)
        rid = self.submit(profile="audit")
        bound = self.observe(rid, notify_on=["turn_bound"])
        with ThreadPoolExecutor(4) as pool:
            waits = [pool.submit(self.observe, rid, after=bound["revision"]) for _ in range(4)]
            eventually(lambda: self.call("ping")["waiters"] == 4)
            self.call("control", run_id=rid, action="interrupt")
            events = [wait.result() for wait in waits]
        self.assertEqual(len({event["revision"] for event in events}), 1)
        self.assertEqual(events[0]["run_status"], "interrupted")
        self.assertEqual(self.observe(rid, after=events[0]["revision"]), events[0])
        self.assertEqual(self.call("ping")["waiters"], 0)

    def test_terminal_before_wait_cross_workspace_and_recovery(self):
        self.start(swarm=True, child_failed=True)
        first = self.submit(profile="audit", objective_id="OBJ-A")
        self.assertEqual(self.observe(first)["run_status"], "completed")
        second = self.submit(self.make_nongit("second"))
        self.assertEqual(self.observe(second)["event"], "done")
        self.assertEqual(self.observe(first, after=10**6)["event"], "done")
        self.assertEqual(len(self.call("inspect")["runs"]), 2)
        index = read_json(self.state_root / "run-index.json")
        self.assertEqual(index[first]["objective_id"], "OBJ-A")
        self.assertNotEqual(index[first]["workspace"], index[second]["workspace"])
        self.assertEqual(index[first]["revision"], runtime.load_run(self.ws, first)["revision"])
        self.child.kill()
        self.child.wait()
        detail = self.call("inspect", run_id=first)["selected"]
        self.assertEqual(detail["run_id"], first)
        self.assertEqual(detail["commands"]["failed"], 1)
        self.assertTrue(detail["recent_failure"])
        self.assertEqual(self.wait_cli(second, "--cwd", self.cwd).returncode, 2)
        self.assertEqual(self.wait_cli(second).returncode, 0)

    def test_reservation_is_durable_before_detach_and_missing_workspace_is_isolated(self):
        service = manager.Manager(self.state_root)
        def before_spawn(script, root, rid):
            self.assertEqual(read_json(root / "run-index.json")[rid]["activity"], "starting")
            raise OSError("spawn failed")
        with mock.patch.object(ipc, "detach", side_effect=before_spawn):
            with self.assertRaisesRegex(OSError, "spawn failed"):
                service.submit(dict(cwd=str(self.cwd), prompt="test"))
        self.assertFalse(list((self.state_root / "owners").iterdir()))
        missing = "RUN-dead"
        with service.changed:
            service._index(dict(run_id=missing, cwd=str(self.tmp / "missing"), status="running",
                                artifact_dir=str(self.tmp / "missing" / "runs" / missing), revision=9,
                                managed=True, owner_pid=-1))
        restored = manager.Manager(self.state_root)
        self.assertEqual(restored.wait(missing)["run_status"], "unknown")
        self.assertGreater(restored.wait(missing)["revision"], 9)
        self.assertFalse((self.tmp / "missing").exists())
        self.assertEqual(len(restored.inspect()["runs"]), 2)

    def test_checkpoint_only_recovery_and_late_reply_after_kill(self):
        self.start(host_calls=[DECISION])
        rid = self.submit(enable_host_actions=True)
        first = self.observe(rid)
        req = first["requests"][0]["request_id"]
        killed = self.call("control", run_id=rid, action="kill")
        self.assertEqual(killed["pending_actions"], 0)
        folder = runtime.run_dir_for(self.ws, rid)
        self.assertEqual(read_json(folder / "host-actions.json")["requests"][0]["status"], "cancelled")
        (folder / "run.json").unlink()
        self.child.kill()
        self.child.wait()
        done = self.observe(rid)
        self.assertEqual(done["run_status"], "interrupted")
        result = self.call("respond", run_id=rid, request_id=req, status="fulfilled", result="late")
        self.assertEqual(result["delivery"], "archived")
        self.assertEqual(len(self.calls("turn/start")), 1)
        self.assertGreater(self.observe(rid)["revision"], done["revision"])
        self.assertEqual(read_json(folder / "checkpoint.json")["revision"], self.observe(rid)["revision"])

    def test_wait_codes_observer_disconnect_restart_and_targeted_kill(self):
        self.start(hold=True, spawn_child=True)
        a = self.submit()
        self.assertEqual(self.observe(a, notify_on=["turn_bound"])["event"], "turn_bound")
        eventually(lambda: (self.cwd / "child.pid").exists())
        bdir = self.make_nongit("parallel")
        b = self.submit(bdir)
        self.observe(b, notify_on=["turn_bound"])
        eventually(lambda: (bdir / "child.pid").exists())
        a_child, b_child = (int((p / "child.pid").read_text()) for p in (self.cwd, bdir))
        a_state = runtime.load_run(self.ws, a)
        self.assertTrue(pid_alive(a_child) and pid_alive(b_child))
        self.assertEqual(self.wait_cli("not-found").returncode, 2)
        self.assertEqual(self.wait_cli(a, "--after", -1).returncode, 2)
        self.assertEqual(self.wait_cli(a, "--own").returncode, 2)
        timeout = self.wait_cli(a, "--timeout", ".05")
        self.assertEqual(timeout.returncode, 3)
        self.assertEqual(json.loads(timeout.stdout)["event"], "timeout")
        observer = subprocess.Popen([sys.executable, "-B", str(SCRIPTS / "user_cli.py"), "wait", a],
                                    stdout=subprocess.DEVNULL)
        try:
            eventually(lambda: self.call("ping")["waiters"] == 1)
            self.assertEqual(self.call("consult", run_id=a, question="risk?", allow_in_progress=True)["text"],
                             "Fixture consultation")
        finally:
            observer.kill()
            observer.wait(timeout=5)
        eventually(lambda: self.call("ping")["waiters"] == 0)
        self.child.kill()
        self.child.wait()
        self.assertEqual(self.call("inspect", run_id=a)["selected"]["status"], "running")
        self.assertTrue(pid_alive(a_state["owner_pid"]) and pid_alive(a_child))
        self.assertEqual(self.call("control", run_id=a, action="kill")["status"], "interrupted")
        eventually(lambda: not pid_alive(a_child) and not pid_alive(a_state["child_pid"]))
        self.assertFalse(pid_alive(a_state["owner_pid"]))
        self.assertTrue(pid_alive(b_child))
        self.assertEqual(self.wait_cli(a).returncode, 0)
        leases = read_json(self.mutex_root / "active-writers.json")
        self.assertEqual([entry["run_id"] for entry in leases.values()], [b])
        self.call("control", run_id=b, action="steer", text="continue")
        self.assertEqual(self.observe(b)["run_status"], "completed")
        eventually(lambda: not pid_alive(b_child))
        self.assertEqual(read_json(self.mutex_root / "active-writers.json"), {})
        self.assertFalse(list((self.state_root / "run-temp").glob("*")))

    def test_batch_pending_survives_restart_and_observer_registration(self):
        calls = [DECISION, {"tool": "host_capture_ui", "threadId": "child-2",
                            "arguments": {"target": "panel", "reason": "界" * 3000}}]
        self.start(host_calls=calls)
        rid = self.submit(enable_host_actions=True)
        state = lambda: runtime.load_run(self.ws, rid)
        self.assertEqual(self.observe(rid)["event"], "escalation")
        eventually(lambda: state()["pending_actions"] == 2)
        self.assertEqual((state()["status"], state()["activity"]), ("running", "waiting_host_action"))
        self.child.kill()
        self.child.wait()
        event = self.observe(rid, after=state()["revision"] + 50)
        self.assertEqual(len(event["requests"]), 2)
        output = self.wait_cli(rid)
        self.assertEqual(output.returncode, 0)
        self.assertLessEqual(len(output.stdout), 4096)
        self.assertEqual(len(json.loads(output.stdout)["requests"]), 2)
        with ThreadPoolExecutor(2) as clients:
            results = list(clients.map(lambda r: self.call("respond", run_id=rid, request_id=r["request_id"],
                                                          result="ready", status="fulfilled"), event["requests"]))
        self.assertTrue(all(r["delivery"] == "sync" for r in results))
        done = self.observe(rid, after=event["revision"])
        self.assertEqual(done["event"], "done")
        self.assertGreater(done["revision"], event["revision"])
        self.assertEqual(done["run_status"], "completed")
        self.assertEqual(state()["pending_actions"], 0)
        self.assertEqual(self.call("respond", run_id=rid, request_id=results[0]["request_id"],
                                   result="changed", status="declined"), results[0])

    def test_async_result_steers_busy_parent_without_supplement_turn(self):
        with mock.patch.dict(os.environ, AGY_CODEX_ACTION_TIMEOUT=".1"):
            self.start(host_calls=[dict(DECISION, threadId="agent-2")], hold_after_host=True,
                       hold_tool_reply=True)
        rid = self.submit(enable_host_actions=True, profile="audit")
        observed = self.observe(rid)
        eventually(lambda: any(m.get("result", {}).get("structuredContent", {}).get("status")
                               == "accepted_async" for m in self.calls()))
        request_id = observed["requests"][0]["request_id"]
        state = runtime.load_run(self.ws, rid)
        self.assertEqual((state["activity"], state["async_host_actions"]), ("worker", 1))
        self.call("respond", run_id=rid, request_id=request_id, status="fulfilled", result="option a")
        path = runtime.run_dir_for(self.ws, rid) / "checkpoint.json"
        self.assertEqual(self.observe(rid, after=observed["revision"])["run_status"], "completed")
        self.assertEqual(len(self.calls("turn/start")), 1)
        steer, = self.calls("turn/steer")
        self.assertEqual(steer["params"]["expectedTurnId"], state["active_turn_id"])
        self.assertIn("option a", steer["params"]["input"][0]["text"])
        self.assertIn("agent-2", steer["params"]["input"][0]["text"])
        self.assertIn("host_action_delivered", read_json(path)["event_revisions"])
        self.assertFalse(read_json(path)["host_results"])

    def test_fork_resume_handoff_blind_review_and_idle_control(self):
        self.start()
        rid = self.submit(profile="audit", effort="high")
        self.assertEqual(self.observe(rid)["run_status"], "completed")
        old = runtime.load_run(self.ws, rid)
        self.assertIn("text", self.call("consult", run_id=rid, question="what changed?"))
        compact = self.call("control", run_id=rid, action="compact")
        self.assertEqual(compact["status"], "completed")
        self.assertEqual(self.call("consult", run_id=rid, question="after?")["sourceTurnId"], compact["turn_id"])
        for key in ("resume", "fork_from", "handoff_from"):
            new = self.submit(**{key: rid, "prompt": "follow up"})
            self.assertEqual(self.observe(new)["run_status"], "completed", key)
            saved = runtime.load_run(self.ws, new)
            self.assertEqual(old["thread_id"] == saved["thread_id"], key == "resume")
            if key != "handoff_from":
                self.assertEqual(saved["sandbox"], "read-only")
                self.assertEqual(saved["requested_effort"], "high")
            if key == "resume":
                self.assertIn("check", runtime._origin_prompt(Path(saved["artifact_dir"])))
        self.assertEqual(self.calls("thread/fork")[0]["params"]["lastTurnId"], old["last_turn_id"])
        review = self.submit(blind_review=True, review_of=rid, review_diff="frozen")
        self.assertEqual(self.observe(review)["run_status"], "completed")
        self.assertEqual(runtime.load_run(self.ws, review)["isolation_mode"], "isolatedDynamicTools")
        usage = runtime.load_run(self.ws, review)["usage"]
        self.assertEqual(usage["primary_thread"], dict(input_tokens=12, cached_input_tokens=2, output_tokens=8))
        self.assertEqual(usage, read_json(runtime.run_dir_for(self.ws, review) / "round-usage.json")["usage"])
        self.assertEqual(len({read_json(runtime.run_dir_for(self.ws, rid) / name)["revision"]
                              for name in ("run.json", "summary.json", "checkpoint.json")}), 1)
        check, = runtime.load_run(self.ws, rid)["verified_checks"]
        self.assertEqual(check["validity"], "unknown")
        self.assertIn("review_diff_sha256", check["extra_refs"])

    def test_cli_connection_fault_is_three(self):
        bad = self.tmp / "not-a-directory"
        bad.write_text("x")
        result = self.wait_cli("some-run", "--data-dir", bad)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(json.loads(result.stdout)["event"], "error")

    def test_managed_timeout_reconciles_before_publishing_terminal_cursor(self):
        self.mode(ambiguous=True, not_loaded=True)
        owner = Owner(self.state_root, "RUN-timeout", self.ws, False)
        cursors = []
        owner.signal = lambda: cursors.append(runtime.load_run(self.ws, owner.rid))
        original = Client.call

        def timeout(client, method, *args, **kwargs):
            try:
                return original(client, method, *args, **kwargs)
            except RpcError as exc:
                if method == "turn/start":
                    raise runtime.Interrupted("Turn timeout") from exc
                raise
        with mock.patch.object(Client, "call", timeout):
            owner.execute(dict(prompt="verify", profile="audit"), [sys.executable, "-B", str(FAKE_APP)])
        final, = [record for record in cursors if record["status"] != "running"]
        self.assertTrue(final["auto_reconciled"])
        self.assertEqual(final["status"], "completed")
        self.assertNotIn("run_unknown", final["event_revisions"])
        for name in ("run.json", "summary.json", "checkpoint.json"):
            self.assertEqual(read_json(owner.directory / name)["revision"], owner.revision)
        self.assertEqual(len(self.calls("turn/start")), 1)

    def lost_fixture(self, *, killed=False):
        self.mode(ambiguous=not killed, not_loaded=True)
        service = manager.Manager(self.state_root, launcher=[sys.executable, "-B", str(FAKE_APP)])
        state, _ = runtime.execute_run(self.ws, "work", profile="audit", codex_cmd=service.launcher)
        rid = state["run_id"]
        scratch = self.state_root / "run-temp" / "012345abcd"
        scratch.mkdir(parents=True)
        state.update(status="running", managed=True, owner_pid=state["last_child_pid"],
                     temp_dir=str(scratch), isolated_temp=True, cleanup_status="pending")
        runtime.atomic_json(scratch / ".owner.json", dict(run_id=rid, host=state["host"], pid=state["owner_pid"]))
        runtime.save_run(self.ws, state)
        with service.changed:
            service._index(state)
        if killed:
            (self.state_root / "owners").mkdir(exist_ok=True)
            (self.state_root / "owners" / (rid + ".kill")).touch()
        return service, rid, scratch

    def test_lost_owner_reconciles_once_outside_lock_and_cleans_confirmed_temp(self):
        service, rid, scratch = self.lost_fixture()
        original = runtime.reconcile_run

        def verify(*args, **kwargs):
            with ThreadPoolExecutor(1) as pool:
                def can_lock():
                    if service.changed.acquire(timeout=1):
                        service.changed.release()
                        return True
                self.assertTrue(pool.submit(can_lock).result())
            return original(*args, **kwargs)
        with mock.patch.object(runtime, "reconcile_run", side_effect=verify) as reconcile:
            done = service.wait(rid)
            self.assertEqual(done["run_status"], "completed")
            self.assertEqual(service.wait(rid), done)
            reconcile.assert_called_once()
        self.assertFalse(scratch.exists())
        self.assertEqual(len(self.calls("turn/start")), 1)
        for name in ("run.json", "summary.json", "checkpoint.json"):
            row = read_json(runtime.run_dir_for(self.ws, rid) / name)
            self.assertEqual((row["cleanup_status"], row["residual_count"], row["revision"]),
                             ("cleaned", 0, done["revision"]))

    def test_unknown_keeps_temp_then_control_reconciles_without_replay(self):
        service, rid, scratch = self.lost_fixture()
        with mock.patch.object(runtime, "reconcile_run", side_effect=runtime.WorkflowError("unavailable")):
            self.assertEqual(service.wait(rid)["run_status"], "unknown")
        self.assertTrue(scratch.exists())
        args = dict(run_id=rid, action="reconcile")
        with self.assertRaises(ValueError):
            service.dispatch("control", dict(args, text="do more"))
        self.mode(thread_cwd=str(self.tmp), not_loaded=True)
        with self.assertRaises(runtime.WorkflowError):
            service.dispatch("control", args)
        self.assertTrue(scratch.exists())
        self.mode(not_loaded=True)
        result = service.dispatch("control", args)
        self.assertEqual((result["status"], result["turn_pending"]), ("completed", False))
        self.assertFalse(scratch.exists())
        self.assertEqual(len(self.calls("turn/start")), 1)

    def test_kill_recovers_only_matching_owner_marker(self):
        service, rid, scratch = self.lost_fixture(killed=True)
        self.assertEqual(service.wait(rid)["run_status"], "interrupted")
        self.assertFalse(scratch.exists())
        service, rid, scratch = self.lost_fixture(killed=True)
        marker = scratch / ".owner.json"
        runtime.atomic_json(marker, dict(read_json(marker), run_id="RUN-foreign"))
        self.assertEqual(service.wait(rid)["run_status"], "interrupted")
        self.assertTrue(marker.is_file())


if __name__ == "__main__":
    manager.serve(Path(sys.argv[1]), launcher=[sys.executable, "-B", str(FAKE_APP)], idle=12)
