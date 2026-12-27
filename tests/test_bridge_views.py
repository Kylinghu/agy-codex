"""Exercise only the inspect projection, using temporary, offline run artifacts."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/agy-codex/scripts"))
from bridge import views
import evidence
from progress import Activity
import workspace


class ViewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run = Path(temp.name).resolve()
        self.cwd = self.run / "project #1"
        self.cwd.mkdir()
        self.state = dict(run_id="RUN-A", status="running", activity="worker", revision=7,
                          cwd=str(self.cwd), artifact_dir=str(self.run), thread_id="root",
                          started_at="start", updated_at="update", objective_id="obj",
                          pending_actions=0, elapsed_seconds=2, timeout_seconds=60)

    def write(self, name, value):
        (self.run / name).write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def test_overview_is_only_a_row_and_does_no_io(self):
        self.state.update(activity="waiting_host_action", pending_actions=3, usage={"large": "x" * 5000})
        with patch.object(Path, "open", side_effect=AssertionError):
            row = views.overview(self.state)
        self.assertEqual(row, dict(run_id="RUN-A", status="running", activity="waiting_host_action",
                                   revision=7, workspace=str(self.cwd), started_at="start",
                                   updated_at="update", objective_id="obj", thread_id="root",
                                   pending_actions=3))

    def test_live_activity_subtree_usage_and_error_are_separate_from_run_status(self):
        activity = Activity(run_id="RUN-A", primary_thread_id="root", timeout=60)
        for parent, child in (("root", "child"), ("child", "leaf")):
            activity.feed({"method": "item/completed", "params": {"threadId": parent, "item": {
                "type": "collabAgentToolCall", "id": child + "-spawn", "tool": "spawnAgent",
                "receiverThreadIds": [child], "model": "small", "reasoningEffort": "low",
                "prompt": "UI · 负责 SECRET"}}})
        activity.feed(dict(kind="command", thread_id="leaf", id="bad", command="pytest -k SECRET",
                           completed=True, exit_code=1, aggregated_output="trace" * 900 + "END"))
        activity.feed(dict(kind="command", thread_id="child", id="active", command="python build.py"))
        activity.feed(dict(kind="context", context={"last_input_tokens": 1024, "remaining_tokens": 256}))
        progress = dict(activity.snapshot(), elapsed_seconds=9, remaining_seconds=51)
        self.write("progress.json", progress)
        self.write("checkpoint.json", {"unresolved_commands": progress["active_commands"]})
        usage = dict(input_tokens=23, output_tokens=9, cached_input_tokens=0,
                     primary_thread={"input_tokens": 20}, descendant_threads={"input_tokens": 3},
                     observed_total={"input_tokens": 23}, coverage="observed_threads")
        self.write("round-usage.json", {"usage": usage, "latest": {"secret": True}})
        self.state.update(usage={"input_tokens": 20}, swarm={"agents": []},
                          subagent_effort="high", max_subagents=3,
                          provenance={"subagent_effort": "explicit", "max_subagents": "profile"},
                          quota={"level": "warning", "primary_used_percent": 92,
                                 "secondary_used_percent": 0, "primary_resets_at": 200,
                                 "trend": {"confidence": "medium", "estimated_runway_mins": 8}})
        before = deepcopy(self.state)
        with patch.object(workspace, "snapshot", side_effect=AssertionError):
            data = views.detail(self.state)
        self.assertEqual(before, self.state)
        self.assertEqual(data["status"], "running")
        self.assertEqual(data["elapsed_seconds"], 9)
        self.assertEqual(data["progress"]["context"]["remaining_tokens"], 256)
        self.assertEqual(data["usage"], usage)
        self.assertEqual(data["quota"], self.state["quota"])
        self.assertEqual(data["swarm"]["primary_thread"]["thread_id"], "root")
        self.assertEqual(data["swarm"]["agents"][1]["parent_thread_id"], "child")
        self.assertEqual(data["swarm"]["agents_peak"], 2)
        self.assertEqual(data["swarm"]["agents"][1]["role"], "UI")
        self.assertEqual(data["spawn_efforts"], {"low": 2})
        self.assertEqual(data["provenance"], self.state["provenance"])
        self.assertEqual((data["subagent_effort"], data["max_subagents"]), ("high", 3))
        self.assertEqual(data["commands"]["failed"], 1)
        self.assertEqual(data["commands"]["active"][0]["item_id"], "active")
        self.assertEqual(data["commands"]["unresolved"], [])
        failure = data["recent_failure"]
        self.assertEqual(failure["last_failure_at"], data["swarm"]["agents"][1]["last_failure_at"])
        self.assertEqual(failure["successes_since_failure"], 0)
        self.assertEqual((failure["thread_id"], failure["exit_code"]), ("leaf", 1))
        self.assertTrue(failure["output_tail"].endswith("END"))
        self.assertLessEqual(len(failure["output_tail"]), 2048)
        self.assertNotIn("SECRET", json.dumps(data))

    def test_unknown_turn_keeps_its_state_and_open_commands_are_unresolved(self):
        self.state.update(status="unknown", activity="idle", turn_pending=True,
                          result_kind="partial", next_action="reconcile", failure_reason="timeout")
        self.write("progress.json", dict(running=True, elapsed_seconds=200, commands_running=1,
                                         stage="waiting_host_action", agents_active=1, agents=[{"status": "active"}],
                                         active_commands=[{"item_id": "unfinished"}]))
        self.write("summary.json", dict(status="completed", revision=99, activity="idle"))
        (self.run / "last-message.md").write_text("partial progress", encoding="utf-8")
        data = views.detail(self.state)
        self.assertEqual((data["status"], data["revision"]), ("unknown", 7))
        self.assertTrue(data["turn_pending"])
        self.assertFalse(data["progress"]["running"])
        self.assertEqual(data["progress"]["stage"], "unknown")
        self.assertEqual(data["swarm"]["agents_active"], 0)
        self.assertEqual(data["swarm"]["agents"][0]["status"], "unknown")
        self.assertEqual(data["elapsed_seconds"], 2)
        self.assertEqual(data["commands"]["running"], 0)
        self.assertEqual(data["commands"]["active"], [])
        self.assertEqual(data["commands"]["unresolved"], [{"item_id": "unfinished"}])
        self.assertEqual(data["result_kind"], "partial")
        self.assertEqual(data["last_message"], "partial progress")
        self.assertEqual(data["failure_reason"], "timeout")

    def test_review_keeps_isolation_mode_and_original_requirement_without_private_packet(self):
        self.state.update(status="completed", activity="idle", blind_review=True, review_of="RUN-X")
        self.write("summary.json", {"failure_reason": "timeout", "error": "old failure"})
        self.write("review.json", dict(isolation_mode="read-only", text="Findings", turn_id="T",
                                       source_run_id="RUN-X", check={"check_id": "review",
                                       "result": "reviewed", "validity": "stale"}))
        for name, text in (("origin-task-prompt", "原始目标"), ("task-prompt", "continue"),
                           ("prompt", "PRIVATE PACKET")):
            (self.run / (name + ".txt")).write_text(text, encoding="utf-8")
        data = views.detail(self.state)
        self.assertEqual(data["original_prompt"], "原始目标")
        self.assertEqual(data["isolation_mode"], "read-only")
        self.assertEqual(data["review_of"], "RUN-X")
        self.assertEqual(data["last_message"], "Findings")
        self.assertEqual(data["swarm"]["primary_thread"]["thread_id"], "root")
        self.assertEqual(data["checks"], [{"check_id": "review", "result": "reviewed", "freshness": "stale"}])
        self.assertNotIn("error", data)
        self.assertNotIn("PRIVATE", json.dumps(data))
        self.state["isolation_mode"] = "isolatedDynamicTools"
        self.assertEqual(views.detail(self.state)["isolation_mode"], "isolatedDynamicTools")

    def test_pending_actions_precede_history_and_omit_results_and_images(self):
        history = [dict(name="host_run_validation", status="fulfilled", request_id=str(i), arguments={},
                        result="PRIVATE", images=["PRIVATE"]) for i in range(20)]
        question = dict(request_id="Q", name="host_request_decision",
                        arguments={"question": "继续？", "options": ["是", "否"], "blocking": True},
                        status="pending")
        self.write("host-actions.json", {"requests": history + [question]})
        self.state.update(pending_actions=1, activity="waiting_host_action")
        data = views.detail(self.state)
        self.assertEqual(data["requests"][0], dict(question, blocking=True))
        self.assertEqual(data["pending_actions"], 1)
        self.assertLessEqual(len(data["requests"]), 12)
        self.assertNotIn("PRIVATE", json.dumps(data))

    def test_async_timeout_and_newer_live_quota(self):
        self.state.update(async_host_actions=2, pending_actions=2, quota={"observed_at": 10})
        self.write("host-actions.json", {"requests": [
            dict(request_id=str(flag), status="pending", delivery="async", arguments={"blocking": flag})
            for flag in (True, False)]})
        self.write("progress.json", dict(stage="waiting_host_action", quota={"observed_at": 20},
                                         observed_files=[str(self.cwd / "event.py")]))
        data = views.detail(self.state)
        self.assertEqual(data["async_host_actions"], 2)
        self.assertEqual(data["progress"]["stage"], "worker")
        self.assertEqual(data["quota"]["observed_at"], 20)
        self.assertEqual(data["observed_files"][0]["path"], "event.py")
        self.assertEqual([(r["delivery"], r["blocking"]) for r in data["requests"]],
                         [("async", True), ("async", False)])

    def test_spawn_distribution_is_bounded_and_not_inferred_from_configuration(self):
        self.state.update(subagent_effort="persistent", spawn_efforts={"max": 1, "ultra": 2, "SECRET": 4})
        self.assertEqual(views.detail(self.state)["spawn_efforts"], {"max": 1, "ultra": 2})

    def test_large_decision_keeps_full_request_id_and_marks_the_preview(self):
        request_id = "x" * 300
        request = dict(request_id=request_id, name="host_request_decision", status="pending",
                       arguments={"question": "?" * 50000})
        self.write("host-actions.json", {"requests": [request]})
        row = views.detail(self.state)["requests"][0]
        self.assertEqual(row["request_id"], request_id)
        self.assertTrue(row["arguments"]["truncated"])
        self.assertLessEqual(len(row["arguments"]["preview"]), 2048)

    def test_live_freshness_reuses_one_snapshot_and_preserves_result(self):
        ws = workspace.Workspace(self.cwd, self.cwd, None, self.run, self.run / "lock", "key", False)
        source = self.cwd / "source.txt"
        source.write_bytes(b"one")
        snapshot = workspace.snapshot(ws)
        check = evidence.record_check("unit", "passed", snapshot, snapshot)
        external = evidence.record_check("audit", "failed", snapshot, snapshot, {"lib": "v1"})
        self.state.update(status="completed", verified_checks=[check, external])
        with patch.object(workspace, "resolve_workspace", return_value=ws):
            with patch.object(workspace, "snapshot", wraps=workspace.snapshot) as capture:
                checks = views.detail(self.state)["checks"]
                capture.assert_called_once_with(ws)
            self.assertEqual([c["freshness"] for c in checks], ["fresh", "unknown"])
            source.write_bytes(b"two")
            self.assertEqual(views.detail(self.state)["checks"][0],
                             {"check_id": "unit", "result": "passed", "freshness": "stale"})
            with patch.object(workspace, "snapshot", side_effect=OSError):
                self.assertEqual(views.detail(self.state)["checks"][0]["freshness"], "unknown")
        self.assertEqual(check["validity"], "fresh")

    def test_slow_check_yields_unknown_and_next_refresh_collects_the_same_scan(self):
        release = threading.Event()
        snapshot = dict(is_git=False, worktree_fingerprint="one", captured_at="captured")
        check = evidence.record_check("suite", "passed", snapshot, snapshot)
        self.state.update(status="completed", verified_checks=[check])

        def slow(ws):
            release.wait(5)
            return snapshot

        with patch.object(workspace, "resolve_workspace"), patch.object(workspace, "snapshot", side_effect=slow) as scan:
            with patch.object(views, "_CHECK_WAIT", 0):
                try:
                    waiting = views.detail(self.state)
                    self.assertEqual(waiting["checks"][0]["freshness"], "unknown")
                    self.assertIsNone(waiting["checks_as_of"])
                    self.assertEqual(views.detail(self.state)["checks"], waiting["checks"])
                finally:
                    release.set()
            ready = views.detail(self.state)
            scan.assert_called_once()
            self.assertEqual(ready["checks_as_of"], "captured")
            self.assertEqual(ready["checks"][0]["freshness"], "fresh")

    def test_file_links_preserve_deletions_and_do_not_union_ledgers(self):
        name = "目录/gone #1%.py"
        self.write("checkpoint.json", dict(delivery_files=[name], workspace_delta_files=[name, "other"],
                                           snapshot_status="partial", observed_files=["ignored"]))
        data = views.detail(self.state)
        self.assertEqual(data["delivery_files"], [{"path": name, "uri": (self.cwd / name).as_uri()}])
        self.assertEqual(data["workspace_delta_files"][1]["path"], "other")
        self.assertEqual([r["path"] for r in data["observed_files"]], ["ignored"])
        self.assertEqual(data["snapshot_status"], "partial")
        self.state.update(cwd="D:/Demo Dir", delivery_files=["sub/f#.py"])
        self.assertEqual(views.detail(self.state)["delivery_files"][0]["uri"],
                         "file:///D:/Demo%20Dir/sub/f%23.py")

    def test_file_links_stay_in_the_selected_workspace(self):
        self.state.update(cwd="D:/project", delivery_files=["../other", "C:/outside", "/outside", "inside"])
        self.assertEqual(views.detail(self.state)["delivery_files"],
                         [{"path": "inside", "uri": "file:///D:/project/inside"}])

    def test_percent_encoded_links_do_not_exhaust_the_mcp_budget(self):
        names = ["测" * 900 + str(i) for i in range(100)]
        self.state.update(delivery_files=names, workspace_delta_files=names)
        data = views.detail(self.state)
        self.assertEqual(data["file_counts"]["workspace_delta_files"], len(names))
        self.assertEqual(data["delivery_files"][0]["uri"], (self.cwd / names[0]).as_uri())
        self.assertLess(len(json.dumps(data, ensure_ascii=False).encode()), 40000)

    def test_new_progress_closes_commands_still_in_the_last_checkpoint(self):
        self.write("checkpoint.json", {"unresolved_commands": [{"item_id": "old"}]})
        self.write("progress.json", {"running": True, "active_commands": [], "commands_running": 0})
        self.assertEqual(views.detail(self.state)["commands"]["unresolved"], [])
        self.state.update(status="completed", activity="idle", unresolved_commands=[],
                          swarm={"commands_total": 1, "commands_completed": 1})
        self.write("progress.json", {"running": True, "active_commands": [{"item_id": "old"}],
                                     "commands_completed": 0})
        commands = views.detail(self.state)["commands"]
        self.assertEqual((commands["completed"], commands["active"], commands["unresolved"]), (1, [], []))

    def test_bounded_large_logs_metadata_and_missing_or_malformed_sidecars(self):
        self.state.update(status="failed", usage={}, delivery_files=[str(i) for i in range(10000)])
        (self.run / "progress.json").write_bytes(b"{")
        self.write("summary.json", {"usage": {"input_tokens": 51}, "error": "failed"})
        self.write("checkpoint.json", {"run_id": "RUN-B", "error": "WRONG"})
        self.write("host-actions.json", {"requests": ["x" * (2 * 1024 * 1024)]})
        (self.run / "events.jsonl").write_bytes(b"PRIVATE\n" + b"event\n" * 200000 + b"last\n")
        (self.run / "rpc.jsonl").write_bytes(b"PRIVATE")
        (self.run / "last-message.md").write_text("好" * 500000, encoding="utf-8")
        data = views.detail(self.state)
        self.assertEqual(data["error"], "failed")
        self.assertEqual(data["usage"]["input_tokens"], 51)
        self.assertEqual(data["tail"][-1], "last")
        self.assertLessEqual(len(data["tail"]), 12)
        self.assertLessEqual(len(data["last_message"]), 4096)
        self.assertEqual(data["file_counts"]["delivery_files"], 10000)
        self.assertLessEqual(len(data["delivery_files"]), 24)
        self.assertNotIn("PRIVATE", json.dumps(data))
        self.assertLess(len(json.dumps(data)), 40000)
        self.assertEqual(views.detail({"status": "unknown"})["tail"], [])


if __name__ == "__main__":
    unittest.main()
