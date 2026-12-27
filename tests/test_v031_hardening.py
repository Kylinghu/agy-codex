"""Field regressions for activity, isolated TEMP, safe handoff and late completion."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
import unittest
from unittest import mock

from support import FAKE_APP, OfflineCase
from backends.rpc import Client, RpcError
from progress import Activity
import routing
import runtime


class RunHardeningTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.ws = runtime.resolve_workspace(self.make_nongit())
        self.launcher = [sys.executable, str(FAKE_APP)]

    def worker(self, prompt="Check the project.", **kwargs):
        return runtime.execute_run(self.ws, prompt, codex_cmd=self.launcher, timeout=15, **kwargs)

    def test_activity_deduplicates_exec_and_native_paths_and_keeps_move_targets(self):
        activity = Activity(primary_thread_id="root")
        for name in ("b.py", "a.py", "", "b.py"):
            activity.feed({"type": "item.completed", "item": {
                "type": "file_change", "changes": [{"path": name}]}})
        activity.feed({"method": "item/completed", "params": {"threadId": "child", "item": {
            "type": "fileChange", "changes": [{"path": "a.py", "kind": {"movePath": "c.py"}}]}}})
        result = activity.finish("completed")
        self.assertEqual(result["observed_files"], ["a.py", "b.py", "c.py"])
        self.assertEqual(result["recent_files"], ["b.py", "a.py", "c.py"])

    def test_implicit_tier_budget_survives_runtime_resolution_and_publication(self):
        self.configure(routing={"default_tier": "heavy", "tiers": {"heavy": {"model": "fixture-model"}}})
        state, _ = runtime.execute_run(self.ws, "Inspect the fixture.", codex_cmd=self.launcher,
                                       sandbox="read-only")
        self.assertEqual(state["status"], "completed", state)
        saved = runtime.read_json(Path(state["artifact_dir"]) / "summary.json")
        self.assertEqual(saved["timeout_seconds"], 2400)
        self.assertEqual(saved["timeout_source"], "tier")
        self.assertEqual(saved["provenance"]["model"], "tier")
        self.assertEqual(saved["provenance"]["effort"], "native")
        self.assertNotIn("effort", self.calls("turn/start")[0]["params"])

    def test_temp_cleanup_records_success_on_exception_even_with_read_only_files(self):
        cleanup = {}
        with self.assertRaisesRegex(RuntimeError, "worker stopped"):
            with runtime.isolated_temp_dir(runtime.make_run_id(), enabled=True, cleanup=cleanup) as temp:
                self.assertTrue(temp.is_relative_to(self.state_root))
                self.assertFalse(temp.is_relative_to(self.ws.root_path))
                locked = temp / "sub" / "locked.txt"
                locked.parent.mkdir()
                locked.write_bytes(b"temporary")
                os.chmod(locked, stat.S_IREAD)
                raise RuntimeError("worker stopped")
        self.assertFalse(temp.exists())
        self.assertEqual(cleanup["cleanup_status"], "cleaned")
        self.assertEqual(cleanup["residual_count"], 0)
        self.assertIsNone(cleanup["first_error_type"])

    def test_network_policy_is_independent_of_isolated_writable_roots(self):
        for network, access in (("enabled", True), ("restricted", False), ("inherit", None)):
            with self.subTest(network=network):
                state, _ = self.worker(isolate_temp=True, network=network)
                self.assertEqual(state["status"], "completed", state)
                self.assertTrue(state["isolated_temp"])
                policy = self.calls("turn/start")[-1]["params"]["sandboxPolicy"]
                self.assertEqual(policy["type"], "workspaceWrite")
                self.assertIs(policy.get("networkAccess"), access)
                self.assertEqual(policy["writableRoots"], [str(self.ws.root_path), state["temp_dir"]])
                self.assertFalse(Path(state["temp_dir"]).exists())
                saved = runtime.read_json(Path(state["artifact_dir"]) / "summary.json")
                self.assertEqual((saved["cleanup_status"], saved["residual_count"]), ("cleaned", 0))

    def test_handoff_uses_checkpoint_in_fresh_thread_and_can_change_provider(self):
        refs = self.make_nongit("资料")
        first, _ = self.worker("Refactor the module.", read_only_dirs=[refs, refs / "."],
                               codex={"model": "fixture-model", "reasoning_effort": "high"})
        self.assertEqual(first["status"], "completed", first)
        with self.assertRaisesRegex(runtime.WorkflowError, "Cannot combine"):
            self.worker(resume="last", handoff_from="last")
        with self.assertRaisesRegex(runtime.WorkflowError, "Cannot change provider"):
            self.worker(resume=first["run_id"], codex={"model_provider": "proxy"})

        checkpoint = runtime.read_json(first["checkpoint_path"])
        checkpoint.update(last_failed_command={"command": "pytest", "exit_code": 7, "output_tail": "tail-marker"},
                          unresolved_commands=[{"command": "retry-check"}],
                          verified_checks=[{"check_id": "check-marker", "result": "passed"}],
                          workspace_delta_files=["value.py", "checkpoint-only.txt"])
        runtime.atomic_json(first["checkpoint_path"], checkpoint)
        second, _ = self.worker("Complete verification.", handoff_from=first["run_id"],
                                codex={"model": "fixture-upgrade", "model_provider": "proxy"})
        self.assertEqual(second["status"], "completed", second)
        self.assertEqual(second["handed_off_from"], first["run_id"])
        self.assertIsNone(second["continued_from"])
        self.assertNotEqual(second["thread_id"], first["thread_id"])
        self.assertEqual(second["model_provider"], "proxy")
        self.assertEqual(second["backend_model"], "fixture-upgrade")
        self.assertEqual(second["read_only_dirs"], [str(refs)])
        self.assertEqual(self.calls("thread/resume"), [])
        self.assertEqual(len(self.calls("thread/start")), 2)
        turn = self.calls("turn/start")[-1]["params"]
        self.assertNotIn(str(refs), turn["sandboxPolicy"].get("writableRoots", []))
        prompt = turn["input"][0]["text"]
        self.assertEqual(prompt, (Path(second["artifact_dir"]) / "prompt.txt").read_text(encoding="utf-8"))
        for marker in (first["run_id"], "Refactor the module.", "Complete verification.", "value.py",
                       "checkpoint-only.txt", "tail-marker", "retry-check", "check-marker", str(refs)):
            self.assertIn(marker, prompt)

    def test_pending_turn_on_same_thread_blocks_older_run_resume_and_handoff(self):
        first, _ = self.worker(profile="audit")
        self.assertEqual(first["status"], "completed", first)
        pending = dict(first, run_id=runtime.make_run_id(), started_ns=first["started_ns"] + 1,
                       status="interrupted", turn_pending=True, active_turn_id="unconfirmed")
        runtime.save_run(self.ws, pending)
        calls = self.calls()
        for option in ("resume", "handoff_from"):
            for target in ("last", first["run_id"], pending["run_id"]):
                with self.subTest(option=option, target=target), \
                        self.assertRaisesRegex(runtime.WorkflowError, "turn_pending=True"):
                    self.worker(**{option: target})
        self.assertEqual(self.calls(), calls)
        self.assertEqual(len(runtime.list_runs(self.ws)), 2)

    def test_probe_reports_provider_cli_args_and_offline_quota_warning(self):
        data = routing.probe(self.ws, codex_cmd=self.launcher)
        self.assertEqual(data["quota_status"]["level"], "ok")
        model = data["models"][0]
        self.assertEqual(model["provider"], "openai")
        self.assertTrue(model["allowed_by_policy"])
        self.assertEqual(model["cli_args"], ["--provider", "openai", "--model", model["model"]])
        prior_calls = self.calls()
        catalog = self.ws.state_dir / routing.CATALOG_CACHE
        original = catalog.read_bytes()
        requested = {"model": model["model"]}
        routing.update_quota({"rateLimits": {"primary": {"usedPercent": 100}}},
                             self.ws.state_dir, self.launcher, requested)
        warning = routing.cached_quota_warning(self.ws.state_dir, requested=requested, launcher=self.launcher)
        self.assertEqual(warning["level"], "critical")
        self.assertIn("primary=100%", warning["message"])
        self.assertIn("--handoff-from", warning["message"])
        self.assertEqual(warning["primary_resets_at"], data["quota_status"]["primary_resets_at"])
        self.assertEqual(catalog.read_bytes(), original)
        self.assertEqual(self.calls(), prior_calls)

    def test_auto_reconcile_after_timeout_clears_errors_in_all_durable_views(self):
        # The fake persists a completed Turn before rejecting its start response.
        # Translate only that reply to a timeout without waiting on a real deadline.
        self.mode(ambiguous=True, not_loaded=True, final_text="recovered answer")
        call = Client.call

        def lose_start_reply(client, method, *args, **kwargs):
            try:
                return call(client, method, *args, **kwargs)
            except RpcError as exc:
                if method == "turn/start" and exc.message == "ambiguous submission":
                    raise runtime.Interrupted("Turn timeout after submission") from exc
                raise

        with mock.patch.object(Client, "call", lose_start_reply):
            state, summary = self.worker(auto_reconcile=True)
        self.assertTrue(state.get("auto_reconciled"), state)
        self.assertEqual(Path(state["result_path"]).read_text(encoding="utf-8"), "recovered answer")
        directory = Path(state["artifact_dir"])
        for view in (state, summary, runtime.load_run(self.ws, state["run_id"]),
                     runtime.read_json(directory / "summary.json"), runtime.read_json(state["checkpoint_path"])):
            self.assertEqual(view["status"], "completed")
            self.assertFalse(view["turn_pending"])
            for key in ("failure_reason", "next_action", "error", "runtime_error"):
                self.assertNotIn(key, view)
            history, = view["reconcile_history"]
            self.assertEqual(history["failure_reason"], "timeout")
            self.assertEqual(history["turn_id"], state["last_turn_id"])
        self.assertTrue(self.calls("thread/read"))
        self.assertEqual(self.calls("thread/resume"), [])
        self.assertEqual(len(self.calls("turn/start")), 1)
        calls = self.calls()
        again = runtime.reconcile_run(self.ws, state["run_id"], codex_cmd=self.launcher)
        self.assertEqual(again["reconcile_history"], state["reconcile_history"])
        self.assertEqual(self.calls(), calls)


if __name__ == "__main__":
    unittest.main()
