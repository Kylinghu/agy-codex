"""Run-local inbox delivery against an offline stdio App Server."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "agy-codex" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import inbox
import runtime

FAKE = Path(__file__).resolve().with_name("fake_app_server.py")
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class InboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agy-inbox-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.control = root / "fake"
        self.control.mkdir()
        env = mock.patch.dict(os.environ, {
            "AGY_CODEX_STATE_DIR": str(root / "state"),
            "AGY_CODEX_MUTEX_DIR": str(root / "mutex"),
            "AGY_CODEX_CONFIG": str(root / "config.json"),
            "AGY_FAKE_CONTROL_DIR": str(self.control),
            "CODEX_HOME": str(root / "codex"),
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        work = root / "plain workspace"
        work.mkdir()
        self.ws = runtime.Workspace(
            cwd=work, root_path=work, git_dir=None, is_git=False, workspace_key="dir:inbox",
            state_dir=root / "state" / "workspaces" / "inbox",
            lock_path=root / "mutex" / "locks" / "inbox.lock",
        )
        self.cmd = [sys.executable, str(FAKE)]

    def calls(self, method):
        lines = (self.control / "fake-app-calls.jsonl").read_text(encoding="utf-8").splitlines()
        return [call["params"] for call in map(json.loads, lines) if call.get("method") == method]

    def run_worker(self, deliver=None, *, hold=True, on_event=None, **mode):
        runtime.atomic_json(self.control / "fake-app-control.json", dict(mode, hold=hold))

        def sync(state, event):
            if event == "turn_bound":
                self.target = runtime.inbox_for(self.ws, state)
                if deliver and (not state["queue_turns"] or mode.get("hold_all")):
                    deliver(self.target, state)

        state, _ = runtime.execute_run(
            self.ws, "Update the fixture.", backend_override="app-server", codex_cmd=self.cmd,
            timeout=10, progress="quiet", on_state_sync=sync, on_event=on_event,
        )
        self.assertIsNone(state["inbox_window"], state.get("error"))
        return state

    def test_queue_and_steer_share_thread_but_bind_to_distinct_turns(self):
        def deliver(target, state):
            inbox.publish(target, "queue", "Keep the input format.")
            inbox.publish(target, "steer", "Use the fixture convention.")

        state = self.run_worker(deliver)
        self.assertEqual(state["status"], "completed", state.get("error"))
        self.assertEqual(state["queue_turns"], 1)
        first, second = self.calls("turn/start")
        steer, = self.calls("turn/steer")
        self.assertEqual(first["threadId"], second["threadId"])
        self.assertEqual(steer["threadId"], state["thread_id"])
        records = {m["action"]: m for m in inbox.history(self.target)}
        queued, steered = records["queue"], records["steer"]
        self.assertIn(queued["text"], second["input"][0]["text"])
        self.assertEqual(steered["text"], steer["input"][0]["text"])
        self.assertEqual(steered["turn_id"], steer["expectedTurnId"])
        self.assertEqual(queued["turn_id"], state["last_turn_id"])
        self.assertNotEqual(queued["turn_id"], steered["turn_id"])
        for message in (queued, steered):
            self.assertEqual(message["status"], "turn_completed")
            self.assertEqual(message["delivery_action"], message["action"])
        expected = {"input_tokens": 24, "cached_input_tokens": 4, "output_tokens": 16}
        self.assertEqual(state["usage"]["primary_thread"], expected)
        self.assertEqual(state["usage"]["observed_total"], expected)

    def test_image_only_steer_reaches_live_turn_and_registers_evidence(self):
        path = self.ws.cwd / "现场 图.png"
        path.write_bytes(PNG)
        state = self.run_worker(lambda target, _: inbox.publish(target, "steer", images=[path.name]))
        self.assertEqual(state["status"], "completed", state.get("error"))
        self.assertEqual(len(self.calls("turn/start")), 1)
        steer, = self.calls("turn/steer")
        self.assertEqual(steer["input"], [{"type": "localImage", "path": str(path)}])
        message, = inbox.history(self.target)
        self.assertEqual(message["status"], "turn_completed")
        self.assertEqual(message["delivery_action"], "steer")
        ref, = state["evidence_refs"]
        self.assertEqual(ref["sha256"], hashlib.sha256(PNG).hexdigest())
        self.assertEqual(ref["path"], str(path))
        self.assertEqual(message["evidence_refs"], [ref])
        self.assertEqual(runtime.read_json(state["checkpoint_path"])["evidence_refs"], [ref])

    def test_exact_stale_steer_carries_images_once_into_supplement(self):
        paths = [self.ws.cwd / name for name in ("before.png", "after.png")]
        for path in paths:
            path.write_bytes(PNG)

        def deliver(target, state):
            inbox.publish(target, "steer", "Compare both views.", images=paths)

        state = self.run_worker(deliver, stale_steer=True)
        self.assertEqual(state["status"], "completed", state.get("error"))
        steer, = self.calls("turn/steer")
        first, supplement = self.calls("turn/start")
        images = [{"type": "localImage", "path": str(p)} for p in paths]
        self.assertEqual(len(first["input"]), 1)
        self.assertEqual(steer["input"][1:], images)
        self.assertEqual(supplement["input"][1:], images)
        message, = inbox.history(self.target)
        self.assertEqual(message["action"], "steer")
        self.assertTrue(message["stale_steer"])
        self.assertEqual(message["delivery_action"], "queue")
        self.assertEqual(message["status"], "turn_completed")
        self.assertEqual(message["turn_id"], state["last_turn_id"])
        self.assertIn(message["id"], supplement["input"][0]["text"])
        self.assertIn(message["text"], supplement["input"][0]["text"])
        self.assertEqual([ref["path"] for ref in state["evidence_refs"]], list(map(str, paths)))
        self.assertEqual(state["evidence_refs"], message["evidence_refs"])

    def test_other_invalid_request_is_not_replayed_as_queue(self):
        state = self.run_worker(lambda target, _: inbox.publish(target, "steer", "Try the fixture."),
                                other_steer_error=True)
        self.assertEqual(state["status"], "completed", state.get("error"))
        self.assertEqual(len(self.calls("turn/start")), 1)
        message, = inbox.history(self.target)
        self.assertEqual(message["status"], "rejected")
        self.assertNotIn("stale_steer", message)

    def test_failed_supplement_does_not_reuse_the_first_turn_answer(self):
        def deliver(target, state):
            inbox.publish(target, "queue", "Run the second check.")
            inbox.publish(target, "steer", "Finish the first check.")

        state = self.run_worker(deliver, fail_on_turn=2, terminal_error={"message": "Check failed"})
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["last_turn_status"], "failed")
        self.assertFalse(state["turn_pending"])
        self.assertEqual(state["result_kind"], "none")
        self.assertFalse(Path(state["result_path"]).exists())
        self.assertEqual(len(self.calls("turn/start")), 2)
        self.assertEqual({m["action"]: m["status"] for m in inbox.history(self.target)},
                         {"steer": "turn_completed", "queue": "turn_failed"})

    def test_interrupt_preserves_session_and_defers_queued_input(self):
        def deliver(target, state):
            inbox.publish(target, "queue", "Do not lose this message.")
            inbox.publish(target, "interrupt")

        state = self.run_worker(deliver)
        self.assertEqual(state["status"], "interrupted", state.get("error"))
        self.assertFalse(state["turn_pending"])
        self.assertEqual(state["last_turn_status"], "interrupted")
        self.assertEqual(len(self.calls("turn/start")), 1)
        stop, = self.calls("turn/interrupt")
        self.assertEqual(stop["turnId"], state["last_turn_id"])
        self.assertEqual(runtime.resolve_resume(self.ws, state["run_id"])["thread_id"], stop["threadId"])
        self.assertEqual({m["action"]: m["status"] for m in inbox.history(self.target)},
                         {"queue": "deferred", "interrupt": "turn_interrupted"})

    def test_late_interrupt_preserves_final_answer_and_cancels_supplement(self):
        def on_event(event):
            # The native Turn has ended, but the inbox has not yet been sealed.
            if event["method"] == "turn/completed":
                inbox.publish(self.target, "queue", "One more change.")
                inbox.publish(self.target, "interrupt")

        state = self.run_worker(hold=False, on_event=on_event)
        self.assertEqual(state["status"], "interrupted", state.get("error"))
        self.assertEqual(state["last_turn_status"], "completed")
        self.assertFalse(state["turn_pending"])
        self.assertEqual(state["result_kind"], "final")
        self.assertTrue(Path(state["result_path"]).read_text(encoding="utf-8").strip())
        self.assertEqual(len(self.calls("turn/start")), 1)
        self.assertEqual(self.calls("turn/interrupt"), [])
        self.assertEqual({m["action"]: m["status"] for m in inbox.history(self.target)},
                         {"queue": "deferred", "interrupt": "deferred"})

    def test_stale_interrupt_before_terminal_notification_pauses_without_replay(self):
        state = self.run_worker(lambda target, _: inbox.publish(target, "interrupt"), stale_interrupt=True)
        self.assertEqual(state["status"], "interrupted", state.get("error"))
        self.assertEqual(state["last_turn_status"], "completed")
        self.assertFalse(state["turn_pending"])
        message, = inbox.history(self.target)
        self.assertEqual(message["status"], "deferred")
        self.assertEqual(len(self.calls("turn/interrupt")), 1)
        self.assertEqual(len(self.calls("turn/start")), 1)

    def test_other_interrupt_error_retains_uncertain_submission(self):
        state = self.run_worker(lambda target, _: inbox.publish(target, "interrupt"), other_interrupt_error=True)
        self.assertEqual(state["status"], "unknown", state.get("error"))
        self.assertTrue(state["turn_pending"])
        self.assertEqual(state["next_action"], "reconcile")
        message, = inbox.history(self.target)
        self.assertEqual(message["status"], "delivery_unknown")
        self.assertEqual(len(self.calls("turn/start")), 1)
        with self.assertRaises(runtime.WorkflowError):
            runtime.resolve_resume(self.ws, state["run_id"])

    def test_reconcile_updates_only_matching_accepted_ack(self):
        def before_disconnect(target, state):
            window = target.inbox_dir / state["inbox_window"]
            for text, tid in (("accepted", state["active_turn_id"]), ("other", "different-turn"), ("unknown", None)):
                msg = inbox.publish(target, "queue", text)
                claimed = inbox.claim(window, window / "pending" / (msg["id"] + ".json"))
                if tid:
                    inbox.ack(target, claimed, "rpc_accepted", turn_id=tid)

        state = self.run_worker(before_disconnect, hold=False, ambiguous=True, not_loaded=True)
        self.assertEqual(state["status"], "unknown", state.get("error"))
        self.assertTrue(state["turn_pending"])
        recovered = runtime.reconcile_run(self.ws, state["run_id"], codex_cmd=self.cmd, timeout=10)
        self.assertEqual(recovered["status"], "completed")
        self.assertFalse(recovered["turn_pending"])
        self.assertEqual(recovered["last_turn_id"], state["active_turn_id"])
        self.assertEqual({m["text"]: m["status"] for m in inbox.history(self.target)},
                         {"accepted": "turn_completed", "other": "rpc_accepted", "unknown": "delivery_unknown"})
        self.assertTrue(self.calls("thread/read"))
        self.assertEqual(self.calls("thread/resume"), [])
        self.assertEqual(len(self.calls("turn/start")), 1)

    def test_supplement_budget_is_finite_per_run(self):
        def deliver(target, state):
            n = state["queue_turns"]
            inbox.publish(target, "queue", f"Supplement {n}")
            inbox.publish(target, "steer", f"Finish Turn {n}")

        state = self.run_worker(deliver, hold_all=True)
        self.assertEqual(state["status"], "completed", state.get("error"))
        self.assertEqual(state["queue_turns"], inbox.MAX_QUEUE_TURNS)
        self.assertEqual(len(self.calls("turn/start")), inbox.MAX_QUEUE_TURNS + 1)
        queued = {m["text"]: m["status"] for m in inbox.history(self.target) if m["action"] == "queue"}
        expected = {f"Supplement {i}": "turn_completed" for i in range(inbox.MAX_QUEUE_TURNS)}
        expected[f"Supplement {inbox.MAX_QUEUE_TURNS}"] = "deferred"
        self.assertEqual(queued, expected)

    def open_target(self, run_id, activity="worker"):
        state = dict(run_id=run_id, status="running", activity=activity, backend="app-server",
                     pending_actions=int(activity == "waiting_host_action"), cwd=str(self.ws.cwd),
                     inbox_dir=str(runtime.run_dir_for(self.ws, run_id) / "inbox"))
        target = runtime.inbox_for(self.ws, state)
        return target, inbox.open_window(target, state)

    def test_two_active_runs_keep_explicit_deliveries_separate_while_waiting_host_action(self):
        waiting, _ = self.open_target("waiting", "waiting_host_action")
        worker, _ = self.open_target("worker")
        self.assertCountEqual([s["run_id"] for s in runtime.list_runs(self.ws) if s["inbox_window"]],
                              ["waiting", "worker"])
        inbox.publish(waiting, "interrupt")
        inbox.publish(worker, "steer", "Continue.")
        for target, action in ((waiting, "interrupt"), (worker, "steer")):
            message, = inbox.history(target)
            self.assertEqual(message["owner_id"], target.owner_id)
            self.assertEqual(message["action"], action)
            self.assertEqual(message["status"], "queued")

    def test_rejected_images_leave_no_pending_message(self):
        target, _ = self.open_target("images")
        path = self.ws.cwd / "picture.png"
        path.write_bytes(PNG)
        for action in ("queue", "interrupt"):
            with self.subTest(action=action), self.assertRaises(runtime.WorkflowError):
                inbox.publish(target, action, "Try image", images=[path])
        with self.assertRaises(runtime.WorkflowError):
            inbox.publish(target, "steer", images=["missing.png"])
        self.assertEqual(inbox.history(target), [])

    def test_closed_window_cannot_be_recreated_by_a_late_writer(self):
        target, window = self.open_target("late")
        original = inbox._metadata_io

        def race(operation):
            (window / "pending").rename(window / "sealed")
            return original(operation)

        with mock.patch.object(inbox, "_metadata_io", side_effect=race):
            with self.assertRaises(runtime.WorkflowError):
                inbox.publish(target, "queue", "Too late")
        self.assertFalse((window / "pending").exists())
        self.assertEqual(list((window / "sealed").glob("*.json")), [])
        self.assertEqual(list(window.glob("publish-*")), [])

    def test_interrupt_while_turn_start_response_still_pending(self):
        state = self.run_worker(lambda target, _: inbox.publish(target, "interrupt"),
                                hold_start_reply=True, held_activity="command")
        self.assertEqual(state["status"], "interrupted", state.get("error"))
        self.assertFalse(state["turn_pending"])
        self.assertEqual(len(self.calls("turn/interrupt")), 1)
        self.assertEqual(inbox.history(self.target)[0]["status"], "turn_interrupted")

    def test_missing_steer_reply_does_not_erase_confirmed_completion(self):
        state = self.run_worker(lambda target, _: inbox.publish(target, "steer", "clarify"),
                                disconnect_after_completion=True, final_text="finished")
        self.assertEqual(state["status"], "completed", state.get("error"))
        self.assertEqual(state["last_turn_status"], "completed")
        self.assertFalse(state["turn_pending"])
        self.assertIn("transport_warning", state)
        self.assertEqual(Path(state["result_path"]).read_text(encoding="utf-8"), "finished")
        self.assertEqual(inbox.history(self.target)[0]["status"], "delivery_unknown")
        self.assertEqual(len(self.calls("turn/start")), 1)


if __name__ == "__main__":
    unittest.main()
