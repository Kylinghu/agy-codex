"""End-to-end Wave 1 CLI contracts using the 0.180 stdio peer."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
from unittest import mock

from support import OfflineCase, FAKE_APP
import inbox
import runtime
import user_cli


class CliTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.cwd = self.make_nongit()
        self.ws = runtime.resolve_workspace(self.cwd)
        launcher = mock.patch.object(user_cli, "resolve_codex", return_value=[sys.executable, str(FAKE_APP)])
        launcher.start()
        self.addCleanup(launcher.stop)

    def cli(self, *args, full=False, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = user_cli.main(["--cwd", str(self.cwd), "--codex", "test", *map(str, args),
                                  "--json-full" if full else "--json"])
        self.assertEqual(code, expected, (stdout.getvalue()[:1000], stderr.getvalue()[:1000]))
        if not full:
            self.assertLessEqual(len(stdout.getvalue().encode("utf-8")), 4096)
        if "--quiet" in args:
            self.assertEqual(stderr.getvalue(), "")
        return json.loads(stdout.getvalue())

    def test_data_dir_and_indexed_status_without_cwd(self):
        root = self.tmp / "shared data"
        previous = os.environ.get("AGY_CODEX_STATE_DIR")
        rid = "indexed"

        def save_fixture(args, ws):
            directory = runtime.run_dir_for(ws, rid)
            self.assertTrue(directory.is_relative_to(root))
            state = {"run_id": rid, "status": "completed", "cwd": str(ws.root_path),
                     "backend": "app-server", "artifact_dir": str(directory), "inbox_dir": str(directory / "inbox")}
            runtime.save_run(ws, state)
            return state, True

        with mock.patch.object(user_cli, "_run", side_effect=save_fixture):
            self.cli("--data-dir", root, "run", "--quiet", "demo")
        runtime.atomic_json(root / "run-index.json", {rid: {"workspace": str(self.cwd)}})
        for before, after in ((["--data-dir", str(root)], []), ([], ["--data-dir", str(root)])):
            with redirect_stdout(io.StringIO()) as output:
                code = user_cli.main([*before, "status", "--run", rid, *after, "--json"])
            self.assertEqual(code, 0, output.getvalue())
            self.assertEqual(Path(json.loads(output.getvalue())["workspace"]), self.cwd)
        self.cli("status", "--run", rid, "--data-dir", root, "--cwd", self.tmp, expected=2)
        self.cli("inbox", "status", "--run", rid, "--data-dir", root)
        self.assertEqual(os.environ.get("AGY_CODEX_STATE_DIR"), previous)

    def test_data_dir_for_wait_and_doctor(self):
        root = self.tmp / "state override"

        def observe(*args, **kwargs):
            self.assertEqual(user_cli.plugin_state_root(), root)
            return {"event": "done", "static_checks_passed": True}

        with mock.patch("bridge.manager.wait", side_effect=observe) as wait:
            self.cli("wait", "r", "--data-dir", root)
            self.assertIsNone(wait.call_args.args[3])
        with mock.patch("doctor.doctor", side_effect=observe):
            self.cli("doctor", "--data-dir", root)

    def test_resume_only_inherits_effective_values_and_multimodal_evidence(self):
        img = self.cwd / "截图.png"
        img.write_bytes(b"test-image")
        second = self.cwd / "second.png"
        second.write_bytes(b"test-image-2")
        first = self.cli("run", "read", "--quiet", "--profile", "audit", "--model", "root",
                         "--effort", "persistent", "--network", "enabled", "--objective", "e2e",
                         "--image", img.name, "--image", second)
        self.assertEqual(first["timeout_seconds"], 7200)
        self.assertEqual(first["timeout_source"], "effort")
        self.configure(backend="app-server", codex={"model": "wrong", "reasoning_effort": "medium"})
        again = self.cli("run", "--resume", first["run_id"], "--quiet")
        self.assertEqual(again["thread_id"], first["thread_id"])
        self.assertEqual(again["sandbox"], "read-only")
        self.assertEqual(again["network"], "enabled")
        self.assertEqual(again["requested_effort"], "persistent")
        self.assertEqual(again["timeout_seconds"], 7200)
        self.assertEqual(again["codex_requested"]["model"], "root")
        sources = again["provenance"].copy()
        self.assertEqual(sources.pop("subagent_effort"), "native")
        self.assertEqual(sources.pop("max_subagents"), "native")
        self.assertEqual(set(sources.values()), {"inherited"})
        self.assertIsNone(again["reported_turn_effort"])
        self.assertEqual(again["effort_confirmation"], "accepted_not_reported")
        third = self.cli("run", "--quiet", "inspect", "--resume", "last", "--image", second,
                         "--profile", "deep-build", "--network", "inherit", "--timeout", "19")
        self.assertEqual(third["sandbox"], "read-only")
        self.assertEqual(third["timeout_seconds"], 19)
        self.assertEqual(third["provenance"]["network"], "explicit")
        turns = [c["params"] for c in self.calls("turn/start")]
        self.assertEqual([i["path"] for i in turns[0]["input"][1:]], [str(img), str(second)])
        self.assertEqual(len(turns[1]["input"]), 1)
        self.assertEqual(turns[2]["input"][1], {"type": "localImage", "path": str(second)})
        self.assertNotIn("networkAccess", turns[2]["sandboxPolicy"])
        full = self.cli("status", "--run", first["run_id"], full=True)
        self.assertEqual(full["evidence_refs"][0]["sha256"], hashlib.sha256(img.read_bytes()).hexdigest())
        self.assertEqual(full["evidence_refs"][0]["size_bytes"], len(img.read_bytes()))
        self.assertEqual(full["evidence_refs"], runtime.read_json(full["checkpoint_path"])["evidence_refs"])
        self.assertEqual(full["objective_id"], "e2e")

    def test_no_automatic_danger_full_access_resume(self):
        first = self.cli("run", "--quiet", "--sandbox", "danger-full-access", "demo")
        follow = self.cli("run", "--quiet", "--resume", first["run_id"])
        self.assertEqual(follow["sandbox"], "read-only")
        self.assertEqual(self.calls("thread/resume")[0]["params"]["sandbox"], "read-only")

    def test_worktree_and_network_are_independent_of_temp(self):
        repo = self.make_git_repo("prepared")
        out = self.cli("run", "--quiet", "--worktree", repo, "--network", "enabled",
                       "--max-subagents", 3, "--subagent-effort", "low", "--profile", "deep-build",
                       "--trace", "minimal", "task", full=True)
        self.assertEqual(out["worktree_path"], str(repo))
        self.assertEqual(out["base_commit"], runtime.resolve_workspace(repo).base_commit)
        self.assertIn("branch", out)
        self.assertEqual(out["trace"], "minimal")
        self.assertEqual(self.calls("thread/start")[0]["params"]["config"]["agents"], {
            "default_subagent_reasoning_effort": "low", "max_concurrent_threads_per_session": 3})
        turn = self.calls("turn/start")[0]["params"]
        self.assertTrue(turn["sandboxPolicy"]["networkAccess"])
        if os.name == "nt":
            self.assertEqual(out["cleanup_status"], "cleaned")
            self.assertEqual(out["residual_count"], 0)
            self.assertIn(out["temp_dir"], turn["sandboxPolicy"]["writableRoots"])
            self.assertFalse(Path(out["temp_dir"]).exists())
        self.assertFalse((self.codex_home / "config.toml").exists())

    def test_compact_outputs_keep_quota_and_utf8_bound(self):
        message = '主线程 "结果" 🎞️\n\t' * 3000
        self.mode(primary_used=96, final_text=message, swarm=True,
                  script_edits={f"长文件{i}.md": str(i) for i in range(110)})
        compact = self.cli("run", "work", "--quiet")
        self.assertEqual(compact["quota_warning"]["primary_used_percent"], 96)
        self.assertEqual(compact["status"], "completed")
        self.assertTrue(compact["truncated"])
        self.assertNotIn("observed_files", compact)
        self.assertEqual(compact["file_counts"]["delivery_files"], 111)
        self.assertEqual(compact["progress"]["commands_total"], 2)
        self.assertEqual(compact["network"], "restricted")
        self.assertEqual(compact["effort_confirmation"], "accepted_not_reported")
        self.assertIn("result_excerpt", compact)
        full = self.cli("status", "--run", compact["run_id"], full=True)
        self.assertEqual(full["result"], message)
        self.assertEqual(len(full["delivery_files"]), 111)
        self.assertEqual(full["swarm"]["commands_total"], 2)
        self.assertEqual(full["swarm"]["agents_completed"], 1)
        self.assertEqual(self.cli("status")["latest_run"]["quota_warning"]["level"], "warning")
        self.assertEqual(self.cli("status", "--run", compact["run_id"])["quota_warning"]["level"], "warning")
        self.mode(models=["x" * 300 + str(i) for i in range(50)], primary_used=96)
        self.assertTrue(self.cli("models", "--refresh")["truncated"])
        self.assertEqual(len(self.cli("models", full=True)["models"]), 50)

    def test_json_size_accounts_for_escaping_and_non_utf8_terminals(self):
        body = "\n\t🪐中\\" * 9000
        for encoding in ("utf-8", "cp1252"):
            with self.subTest(encoding), mock.patch.object(sys, "stdout", mock.Mock(encoding=encoding)):
                for value in ([body] * 10, {"error": body, "status": "ERROR"},
                              {"status": "failed", "quota_warning": {"level": "critical", "message": body},
                               "result_excerpt": body, "changed_files": [body]}):
                    wire = user_cli.compact_json(value)
                    self.assertLessEqual(len(wire.encode("utf-8")) + 2, 4096)
                    if isinstance(value, dict) and "quota_warning" in value:
                        self.assertEqual(json.loads(wire)["quota_warning"]["level"], "critical")

    def test_inbox_ambiguity_includes_older_active_run_and_explicit_image(self):
        targets = []
        for i in range(16):
            rid = f"R{i}"
            directory = runtime.run_dir_for(self.ws, rid)
            state = {"run_id": rid, "started_ns": i, "backend": "app-server", "cwd": str(self.cwd),
                     "status": "running" if i in (0, 15) else "completed", "inbox_dir": str(directory / "inbox"),
                     "artifact_dir": str(directory), "activity": "waiting_host_action", "pending_actions": 1}
            runtime.save_run(self.ws, state)
            if state["status"] == "running":
                target = runtime.inbox_for(self.ws, state)
                inbox.open_window(target, state)
                targets.append(target)
        error = self.cli("inbox", "steer", "unsafe guess", expected=2)
        self.assertIn("--run", error["error"])
        image = self.cwd / "图.png"
        image.write_bytes(b"fixture")
        self.cli("inbox", "steer", "--message", "inspect", "--image", image, "--run", "R0")
        self.assertEqual(inbox.history(targets[0])[0]["images"], [str(image)])
        self.assertEqual(inbox.history(targets[1]), [])

    def test_fork_consult_compact_cold_source_do_not_replay(self):
        run = self.cli("run", "one", "--quiet")
        source = run["run_id"]
        self.mode(not_loaded=True)
        fork = self.cli("fork", source, "--last-turn-id", run["last_turn_id"])
        self.assertNotEqual(fork["thread_id"], run["thread_id"])
        self.assertFalse(self.calls("thread/resume"))
        answer = self.cli("consult", source, "What changed?", "--effort", "low")
        self.assertEqual(answer["sourceTurnId"], run["last_turn_id"])
        compact = self.cli("compact", "--run", source)
        self.assertEqual(compact["status"], "completed")
        self.assertEqual(len(self.calls("turn/start")), 1)
        self.assertEqual(len(self.calls("thread/queue/list")), 2)
        self.assertEqual(len(self.calls("thread/resume")), 2)

    def test_compact_cannot_load_a_cold_thread_with_queued_work(self):
        run = self.cli("run", "test", "--quiet")
        self.mode(not_loaded=True, queue_data=[{"id": "held"}])
        error = self.cli("compact", run["run_id"], expected=2)
        self.assertIn("queued", error["error"])
        consult_err = self.cli("consult", run["run_id"], "What changed?", expected=2)
        self.assertIn("queued", consult_err["error"])
        self.assertEqual(self.calls("thread/resume"), [])
        self.assertEqual(self.calls("thread/compact/start"), [])
        self.assertEqual(self.calls("thread/sample"), [])
        self.assertEqual(len(self.calls("turn/start")), 1)

    def test_blind_review_uses_frozen_sources_then_status_rechecks_snapshot(self):
        self.cwd = self.make_git_repo()
        self.mode(final_text="private worker defense", script_edits={"new.txt": "added"})
        run = self.cli("run", "fix value", "--quiet")
        self.mode(final_text="independent assessment")
        review = self.cli("review", "--run", run["run_id"])
        self.assertEqual(review["isolation_mode"], "isolatedDynamicTools")
        self.assertEqual(review["check"]["validity"], "fresh")
        self.assertTrue(Path(review["check"]["review_path"]).is_file())
        reverse = [m["result"]["contentItems"][0]["text"] for m in self.calls() if "contentItems" in m.get("result", {})]
        self.assertEqual(len(reverse), 4)
        self.assertIn("fix value", reverse)
        self.assertTrue(any("VALUE = 1" in m and "added" in m for m in reverse))
        self.assertNotIn("private worker defense", str(reverse))
        self.assertEqual(runtime.read_json(run["checkpoint_path"])["verified_checks"][0]["validity"], "fresh")
        (self.cwd / "value.py").write_text("post-review", encoding="utf-8")
        status = self.cli("status", "--run", run["run_id"], full=True)
        self.assertEqual(status["verified_checks"][0]["validity"], "stale")
        self.assertEqual(status["verified_checks"][0]["result"], "reviewed")

    def test_sandbox_doctor_no_turn(self):
        result = self.cli("doctor", "--sandbox", "--profile", "python,node,rust,hardware")
        self.assertEqual(len(self.calls("command/exec")), 7)
        self.assertEqual(self.calls("thread/start") + self.calls("turn/start"), [])
        probe = result["sandbox_probe"]
        self.assertEqual(probe["observed"]["pip"]["exitCode"], 0)
        self.assertIn("network", probe["unknown"])
        for message in self.calls("command/exec"):
            self.assertEqual(message["params"]["sandboxPolicy"], probe["declared"]["sandboxPolicy"])

    def test_reconcile_does_not_load_cold_source_and_clears_failure(self):
        self.mode(not_loaded=True, ambiguous=True)
        source = self.cli("run", "--quiet", "work", expected=2)
        self.assertTrue(source["turn_pending"])
        before = len(self.calls("turn/start"))
        recovered = self.cli("status", "--run", source["run_id"], "--reconcile", full=True)
        self.assertEqual(recovered["status"], "completed")
        for data in (recovered, runtime.load_run(self.ws, source["run_id"]),
                     runtime.read_json(source["checkpoint_path"]),
                     runtime.read_json(Path(source["artifact_dir"]) / "summary.json")):
            self.assertFalse(data.get("failure_reason"))
            self.assertFalse(data.get("next_action"))
            self.assertEqual(len(data["reconcile_history"]), 1)
        self.assertFalse(self.calls("thread/resume"))
        self.assertEqual(len(self.calls("turn/start")), before)
