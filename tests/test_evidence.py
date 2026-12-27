"""Provenance, recovery and verification using actual snapshots on disk."""
import json
from pathlib import Path
import sys
from unittest.mock import patch

from support import OfflineCase, FAKE_APP
import evidence
import runtime
import workspace


class EvidenceTests(OfflineCase):
    def test_crash_after_turn_terminal_clears_stale_failure_and_live_activity(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        state, _ = runtime.execute_run(ws, "test", profile="audit", codex_cmd=[sys.executable, str(FAKE_APP)])
        state.update(status="unknown", failure_reason="timeout", next_action="reconcile",
                     error="prior timeout", activity="wrapping_up")
        runtime.save_run(ws, state)
        progress = Path(state["artifact_dir"]) / "progress.json"
        prior = runtime.read_json(progress)
        prior.update(running=True, commands_running=1, active_commands=[{"item_id": "last"}],
                     stage="waiting_host_action", agents_active=1, agents=[dict(status="active", commands_running=1)])
        prior["primary_thread"]["commands_running"] = 1
        runtime.atomic_json(progress, prior)
        fixed = runtime.reconcile_run(ws, state["run_id"])
        self.assertEqual(fixed["status"], "completed")
        self.assertNotIn("failure_reason", fixed)
        self.assertNotIn("next_action", fixed)
        self.assertEqual(fixed["reconcile_history"][0]["failure_reason"], "timeout")
        self.assertEqual(fixed["swarm"]["primary_thread"]["commands_running"], 0)
        self.assertEqual(fixed["unresolved_commands"], [{"item_id": "last"}])
        self.assertFalse(runtime.read_json(progress)["running"])
        sealed = runtime.read_json(progress)
        self.assertEqual((sealed["stage"], sealed["agents_active"]), ("completed", 0))
        self.assertEqual(sealed["agents"], [dict(status="unknown", commands_running=0)])
        for name in ("run.json", "summary.json", "checkpoint.json"):
            self.assertEqual(runtime.read_json(progress.parent / name)["revision"], fixed["revision"])
        self.assertEqual(self.calls("thread/resume"), [])

    def test_handoff_includes_only_unconsumed_late_fulfilled_host_evidence(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        state, _ = runtime.execute_run(ws, "test", profile="audit", codex_cmd=[sys.executable, str(FAKE_APP)])
        path = Path(state["artifact_dir"]) / "host-actions.json"
        late = dict(request_id="late-id", status="fulfilled", delivery="archived", result="verified",
                    thread_id="child", name="host_capture_ui", evidence={"log": "edge.log"})
        runtime.atomic_json(path, {"requests": [late, dict(late, status="declined", result="ignored"),
                           dict(late, delivery="steered", result="sent"), dict(late, consumed_at=1, result="used")]})
        before = path.read_bytes()
        _, context = runtime.build_handoff_context(ws, state["run_id"])
        for value in ("late-id", "verified", "child", "edge.log", "no new authorization"):
            self.assertIn(value, context)
        for value in ("ignored", '"sent"', '"used"'):
            self.assertNotIn(value, context)
        self.assertEqual(path.read_bytes(), before)

    def test_rejected_new_parameters_cannot_lock_or_change_the_prior_thread(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        cmd = [sys.executable, str(FAKE_APP)]
        first, _ = runtime.execute_run(ws, "ok", profile="audit", codex_cmd=cmd)
        self.mode(reject_turn=True)
        failed, _ = runtime.execute_run(ws, "no", resume="last", sandbox="workspace-write", codex_cmd=cmd)
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["turn_pending"])
        self.assertFalse(failed["turn_accepted"])
        self.assertIsNone(failed["inbox_window"])
        self.assertEqual(runtime.resolve_resume(ws, "last")["prior_run"]["run_id"], first["run_id"])
        self.mode()
        resumed, _ = runtime.execute_run(ws, "ok", resume="last", codex_cmd=cmd)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["sandbox"], "read-only")

    def test_resume_corrects_lagging_disk_counter_from_native_replay(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        cmd = [sys.executable, str(FAKE_APP)]
        state, _ = runtime.execute_run(ws, "first", profile="audit", codex_cmd=cmd)
        usage_file = Path(state["artifact_dir"]) / "round-usage.json"
        saved = runtime.read_json(usage_file)
        saved["latest"][state["thread_id"]]["input_tokens"] = 5
        runtime.atomic_json(usage_file, saved)
        self.mode(replay_previous_usage=True)
        resumed, _ = runtime.execute_run(ws, "second", resume="last", codex_cmd=cmd)
        self.assertEqual(resumed["usage"]["primary_thread"]["input_tokens"], 12)

    def test_failed_start_does_not_become_an_effective_permission_override(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        args = dict(codex_cmd=[sys.executable, str(FAKE_APP)])
        initial, _ = runtime.execute_run(ws, "read", profile="audit",
                                         codex={"reasoning_effort": "persistent"}, **args)
        self.mode(init_error=True)
        failed, _ = runtime.execute_run(ws, "work", resume=initial["run_id"], sandbox="workspace-write",
                                        network="enabled", codex={"reasoning_effort": "low"}, **args)
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["turn_accepted"])
        self.mode()
        follow, _ = runtime.execute_run(ws, "resume", resume="last", **args)
        self.assertEqual(follow["status"], "completed")
        self.assertEqual((follow["sandbox"], follow["network"], follow["requested_effort"]),
                         ("read-only", "restricted", "persistent"))
        self.assertEqual(follow["timeout_seconds"], 7200)
        self.assertEqual(len(self.calls("turn/start")), 2)
        for invalid in ("", " "):
            with self.assertRaises(runtime.WorkflowError):
                runtime.execute_run(ws, "no blank resume", resume=invalid, **args)

    def test_corrupt_objective_reference_and_late_link_failure_never_strand_a_run(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        pointer = ws.state_dir / "objectives" / "task" / "latest-checkpoint.json"
        pointer.parent.mkdir(parents=True)
        pointer.write_text("{", encoding="utf-8")
        args = dict(codex_cmd=[sys.executable, str(FAKE_APP)], objective="task")
        first, _ = runtime.execute_run(ws, "read", profile="audit", **args)
        self.assertEqual(runtime.read_json(pointer)["run_id"], first["run_id"])
        with patch.object(evidence, "link_objective", side_effect=OSError("pointer unavailable")):
            failed, _ = runtime.execute_run(ws, "again", resume="last", **args)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(runtime.read_json(failed["checkpoint_path"])["status"], "failed")
        self.assertEqual(runtime.resolve_resume(ws, "last")["prior_run"]["run_id"], first["run_id"])

    def test_handoff_review_and_status_share_the_same_validity_assessment(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        state, _ = runtime.execute_run(ws, "read", profile="audit", codex_cmd=[sys.executable, str(FAKE_APP)])
        snapshot = workspace.snapshot(ws)
        check = evidence.record_check("test", "passed", snapshot, snapshot)
        runtime.append_check(ws, state["run_id"], check)
        (ws.cwd / "source.txt").write_text("later edit", encoding="utf-8")
        record, context = runtime.build_handoff_context(ws, "last")
        self.assertIn('"validity": "stale"', context)
        self.assertEqual(runtime.current_checks(ws, record)[0]["validity"], "stale")
        self.assertEqual(runtime.read_json(state["checkpoint_path"])["verified_checks"][0]["validity"], "fresh")
        with patch.object(runtime, "snapshot", side_effect=OSError("locked")):
            self.assertEqual(runtime.current_checks(ws, record)[0]["validity"], "unknown")

    def test_failed_final_scan_preserves_last_known_changes(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        baseline = workspace.snapshot(ws)
        intermediate = dict(baseline, files={**baseline["files"], "recovered.txt": "seen"})

        def worker(**kwargs):
            kwargs["save_fn"]("heartbeat")
            raise runtime.Interrupted("timeout")

        with (patch.object(runtime, "snapshot", side_effect=[baseline, intermediate, OSError("final scan")]),
              patch("backends.codex_app_server.run", side_effect=worker)):
            state, _ = runtime.execute_run(ws, "work", codex_cmd=["fixture"])
        self.assertEqual(state["status"], "interrupted")
        checkpoint = runtime.read_json(state["checkpoint_path"])
        self.assertEqual(checkpoint["workspace_delta_files"], ["recovered.txt"])
        self.assertEqual(checkpoint["snapshot_status"], "unavailable")
        self.assertEqual(checkpoint["git_snapshot_error"], "final scan")

    def test_same_mm_worktree_with_different_index_invalidates_pass(self):
        root = self.make_git_repo()
        ws = runtime.resolve_workspace(root)

        def stage(data):
            (root / "value.py").write_bytes(data)
            workspace.git(root, "add", "--", "value.py")
            (root / "value.py").write_bytes(b"unstaged bytes")
            self.assertEqual(workspace.git(root, "status", "--porcelain=v1"), b"MM value.py\n")
            return workspace.snapshot(ws)

        before = stage(b"staged version one")
        check = evidence.record_check("unit", "passed", before, before)
        self.assertEqual(evidence.freshness(check, before), "fresh")
        after = stage(b"staged version two")
        self.assertEqual(before["git_head"], after["git_head"])
        self.assertEqual(before["dirty_files"], after["dirty_files"])
        self.assertEqual(before["worktree_fingerprint"], after["worktree_fingerprint"])
        self.assertNotEqual(before["index_sha256"], after["index_sha256"])
        self.assertEqual(evidence.freshness(check, after), "stale")
        self.assertEqual(check["result"], "passed")
        self.assertEqual(evidence.file_ledger(root, [], before, after)["workspace_delta_files"], [])
        midflight = evidence.record_check("unit", "passed", before, after)
        self.assertEqual(midflight["validity"], "stale")
        self.assertEqual(evidence.freshness(midflight, before), "stale")

    def test_outcome_and_validity_are_independent_and_refs_required(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        snap = workspace.snapshot(ws)
        refs = {"library": "version1"}
        check = evidence.record_check("lint", "failed", snap, snap, extra_refs=refs)
        self.assertEqual(check["validity"], "fresh")
        self.assertEqual(evidence.freshness(check, snap), "unknown")
        self.assertEqual(evidence.freshness(check, snap, refs), "fresh")
        self.assertEqual(evidence.freshness(check, snap, {"library": "version2"}), "stale")
        original = dict(snap, extra_refs=refs)
        switched = dict(snap, extra_refs={"library": "version2"})
        self.assertEqual(evidence.record_check("lint", "passed", original, switched)["validity"], "stale")
        self.assertEqual(evidence.record_check("lint", "passed", original, snap)["validity"], "unknown")
        self.assertEqual(evidence.freshness(check, original), "fresh")
        self.assertEqual(evidence.freshness(check, None, refs), "unknown")
        self.assertEqual(evidence.record_check("x", "passed", {}, {})["validity"], "unknown")
        self.assertEqual(evidence.record_check("x", "passed", snap, None)["validity"], "unknown")
        self.assertEqual(evidence.record_check("x", "passed", snap, dict(snap, worktree_fingerprint=None))["validity"],
                         "unknown")
        (ws.cwd / "source.txt").write_text("edited", encoding="utf-8")
        self.assertEqual(evidence.freshness(check, workspace.snapshot(ws), refs), "stale")

    def test_delivery_excludes_unverified_event_paths_and_temporary_files(self):
        old = {"files": {"old": "1", "preexisting": "unchanged", "edit": "a"}}
        new = {"files": {"edit": "b", ".tmp/tool.py": "2", "preexisting": "unchanged", "uncertain": None},
               "unavailable_files": ["uncertain"]}
        ledger = evidence.file_ledger(self.tmp, ["edit", str(self.tmp / "edit"), "event-only", ".tmp/tool.py"],
                                      old, new)
        self.assertEqual(ledger["observed_files"], ["edit", "event-only", ".tmp/tool.py"])
        self.assertCountEqual(ledger["workspace_delta_files"], ["old", "edit", ".tmp/tool.py", "uncertain"])
        self.assertEqual(ledger["delivery_files"], ["edit", "old"])
        self.assertEqual(evidence.file_ledger(self.tmp, ["edit"], None, new)["delivery_files"], [])

    def test_failed_turn_seals_checkpoint_with_child_tail_and_all_file_layers(self):
        root = self.make_nongit()
        ws = runtime.resolve_workspace(root)
        self.mode(swarm=True, child_failed=True, sparse_quota=True,
                  terminal_error={"message": "limit", "codexErrorInfo": "usageLimitExceeded"},
                  script_edits={"via-script.py": "updated", ".tmp/tool.log": "noise"})
        milestones = []

        def sync(state, event):
            if event in ("run_started", "turn_bound", "command_failed", "turn_terminal", "run_failed"):
                milestones.append((event, runtime.read_json(state["checkpoint_path"])))

        state, summary = runtime.execute_run(ws, "task", objective="同一目标", on_state_sync=sync,
                                              codex_cmd=[sys.executable, str(FAKE_APP)])
        self.assertEqual(state["status"], "failed", state.get("error"))
        self.assertEqual(state["failure_reason"], "usage_limit_exceeded")
        self.assertEqual([m[0] for m in milestones], [
            "run_started", "turn_bound", "command_failed", "turn_terminal", "run_failed"])
        self.assertIsNotNone(milestones[2][1]["last_failed_command"])
        checkpoint = milestones[-1][1]
        self.assertEqual(checkpoint["last_failed_command"]["output_tail"], "fixture output tail")
        self.assertEqual(checkpoint["last_failed_command"]["exit_code"], 1)
        self.assertEqual(checkpoint["context"]["model_context_window"], 475000)
        self.assertEqual(checkpoint["quota"]["primary_used_percent"], 91)
        self.assertIn("via-script.py", checkpoint["workspace_delta_files"])
        self.assertIn(".tmp/child.txt", state["observed_files"])
        self.assertEqual(state["delivery_files"], ["value.py", "via-script.py"])
        self.assertFalse(checkpoint["running"])
        pointer = runtime.read_json(ws.state_dir / "objectives" / "同一目标" / "latest-checkpoint.json")
        self.assertEqual(pointer["run_id"], state["run_id"])
        self.assertEqual(pointer["checkpoint_path"], state["checkpoint_path"])
        saved = runtime.read_json(Path(state["artifact_dir"]) / "summary.json")
        for key in ("swarm", "usage", "observed_files", "delivery_files", "workspace_delta_files",
                    "provenance", "effort_confirmation", "objective_id", "evidence_refs", "cleanup_status"):
            self.assertEqual(saved[key], state[key])
            self.assertEqual(saved[key], summary[key])

    def test_source_checkpoint_survives_handoff_and_unresolved_turn_blocks_both_paths(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        rid = "RUN-PREV"
        directory = runtime.run_dir_for(ws, rid)
        state = {"run_id": rid, "thread_id": "T", "status": "failed", "turn_pending": False,
                 "artifact_dir": str(directory), "workspace_delta_files": ["source.txt"]}
        runtime.save_run(ws, state)
        evidence.write_checkpoint(directory, state, {
            "last_failed_command": {"command": "verify.py", "exit_code": 1, "output_tail": "last failure"},
            "unresolved_commands": [{"command": "retry.py", "output_tail": "retry output"}],
        })
        _, context = runtime.build_handoff_context(ws, rid)
        for token in ("source.txt", "last failure", "retry.py", "retry output", "verify.py"):
            self.assertIn(token, context)
        state.update(turn_pending=True, active_turn_id="pending")
        runtime.save_run(ws, state)
        for key in ("resume", "handoff_from"):
            for value in (rid, "last"):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(runtime.WorkflowError, "turn_pending"):
                    runtime.execute_run(ws, "resume safely", codex_cmd=[sys.executable, str(FAKE_APP)], **{key: value})
        self.assertFalse(self.calls())

    def test_objective_optional_and_late_run_does_not_clobber_newer_pointer(self):
        evidence.link_objective(self.tmp, {})
        self.assertFalse((self.tmp / "objectives").exists())
        for oid in ("../escape", "bad/path", "", "a\\b"):
            with self.assertRaises(runtime.WorkflowError):
                evidence.objective_id(oid)
        for stamp in (2, 1, 3, 2):
            evidence.link_objective(self.tmp, {"objective_id": "id", "run_id": str(stamp),
                                               "started_ns": stamp, "artifact_dir": str(self.tmp)})
        latest = runtime.read_json(self.tmp / "objectives" / "id" / "latest-checkpoint.json")
        self.assertEqual(latest["run_id"], "3")

    def test_broken_snapshot_does_not_turn_an_event_into_a_delivery(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        with patch.object(runtime, "snapshot", side_effect=OSError("cannot snapshot")):
            state, _ = runtime.execute_run(ws, "write", codex_cmd=[sys.executable, str(FAKE_APP)])
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["observed_files"], ["value.py"])
        self.assertEqual(state["delivery_files"], [])
        self.assertEqual(state["git_snapshot_error"], "cannot snapshot")
        self.assertNotIn("objective_id", state)
        self.assertFalse((ws.state_dir / "objectives").exists())
        self.assertTrue(json.loads(Path(state["checkpoint_path"]).read_bytes())["git_snapshot_error"])
