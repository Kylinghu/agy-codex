"""Unit tests for v0.3.1 field-hardening improvements (timeout grace, auto-reconcile, handoff, TEMP isolation, models cli_args)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills/agy-codex/scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import routing
import runtime
import user_cli
from backends import codex_app_server
import test_protocol

FAKE_APP = Path(__file__).resolve().parent / "fake_app_server.py"


class V031HardeningTests(unittest.TestCase):
    def setUp(self):
        self.f = test_protocol.ProtocolTests("test_pass_has_independent_tests_diff_and_persistent_session")
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.mutex_dir = Path(self.f.temp.name) / "isolated-mutex"
        self.mutex_dir.mkdir(parents=True, exist_ok=True)
        p = mock.patch.object(runtime, "_mutex_base", return_value=self.mutex_dir)
        p.start()
        self.addCleanup(p.stop)
        self.ws = runtime.resolve_workspace(self.f.repo)
        self.fake_cmd = [sys.executable, str(FAKE_APP)]

    def mode(self, **extra):
        runtime.atomic_json(self.f.repo / ".git" / "fake-app-control.json", extra)

    def calls(self, method=None):
        path = self.f.repo / ".git" / "fake-app-calls.jsonl"
        rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []
        return [r for r in rows if r.get("method") == method] if method else rows

    def test_event_summary_deduplicates_changed_files_in_order(self):
        s = runtime.EventSummary()
        for path in ("a.py", "b.py", "a.py", "", "c.py", "b.py"):
            raw = json.dumps({
                "type": "item.completed",
                "item": {"type": "file_change", "changes": [{"path": path}]},
            }).encode("utf-8")
            s.feed(raw)
        self.assertEqual(s.data["changed_files"], ["a.py", "b.py", "c.py"])

    def test_tiered_default_timeout_scales_by_effort_and_tier(self):
        self.assertEqual(runtime.default_timeout_for({"reasoning_effort": "low"}), 900)
        self.assertEqual(runtime.default_timeout_for({"reasoning_effort": "medium"}), 1200)
        self.assertEqual(runtime.default_timeout_for({"reasoning_effort": "high"}), 1800)
        self.assertEqual(runtime.default_timeout_for({"reasoning_effort": "xhigh"}), 2400)
        self.assertEqual(runtime.default_timeout_for({}, tier="standard"), 1800)
        self.assertEqual(runtime.default_timeout_for({}, tier="heavy"), 2400)
        self.assertEqual(runtime.default_timeout_for({}), 900)

    def test_isolated_temp_dir_outside_worktree_and_cleans_readonly_files(self):
        with runtime.isolated_temp_dir("RUN-20261129-000001-abc123", enabled=True) as tdir:
            self.assertIsNotNone(tdir)
            self.assertTrue(tdir.is_dir())
            # Must be outside Git worktree and outside .git
            self.assertFalse(tdir.is_relative_to(self.ws.root_path))
            nested = tdir / "sub" / "locked.txt"
            nested.parent.mkdir(parents=True)
            nested.write_text("sandbox temp", encoding="utf-8")
            os.chmod(nested, stat.S_IREAD)
        self.assertFalse(tdir.exists(), "Host cleanup must remove isolated temp dir including read-only files")

    def test_app_server_receives_workspace_write_writable_roots_when_temp_isolated(self):
        state, _ = runtime.execute_run(
            self.ws, "Check isolated temp.", codex_cmd=self.fake_cmd,
            backend_override="app-server", timeout=15, isolate_temp=True,
        )
        self.assertEqual(state["status"], "completed", state)
        self.assertTrue(state["isolated_temp"])
        tcalls = self.calls("turn/start")
        self.assertEqual(len(tcalls), 1)
        policy = tcalls[0]["params"].get("sandboxPolicy")
        self.assertIsInstance(policy, dict)
        self.assertEqual(policy["type"], "workspaceWrite")
        self.assertEqual(len(policy["writableRoots"]), 2)
        self.assertEqual(Path(policy["writableRoots"][0]).resolve(), self.ws.root_path.resolve())
        # Temp dir should already be cleaned up after execute_run returns.
        self.assertFalse(Path(policy["writableRoots"][1]).exists())

    def test_handoff_from_starts_fresh_thread_and_allows_provider_or_model_change(self):
        first, _ = runtime.execute_run(
            self.ws, "Phase 1 refactor auth module.",
            codex={"model": "codex/gpt-6.2-sol", "reasoning_effort": "high"},
            codex_cmd=self.fake_cmd, timeout=15,
        )
        self.assertEqual(first["status"], "completed")

        # Cannot combine --resume and --handoff-from
        with self.assertRaisesRegex(runtime.WorkflowError, "Cannot combine"):
            runtime.execute_run(
                self.ws, "Invalid combo", resume="last", handoff_from="last",
                codex_cmd=self.fake_cmd, timeout=15,
            )

        # Handoff from first Run onto a different model/provider (clean new Thread)
        self.mode(provider="magpie")
        second, _ = runtime.execute_run(
            self.ws, "Finish remaining unit tests.",
            handoff_from=first["run_id"],
            codex={"model": "agentrouter/gpt-6.2-sol", "model_provider": "magpie", "reasoning_effort": "high"},
            codex_cmd=self.fake_cmd, timeout=15,
        )
        self.assertEqual(second["status"], "completed", second)
        self.assertEqual(second["handed_off_from"], first["run_id"])
        self.assertIsNone(second["continued_from"])
        self.assertNotEqual(second["thread_id"], first["thread_id"])
        handoff_prompt = (Path(second["artifact_dir"]) / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn(f"[HANDOFF CONTEXT FROM {first['run_id']}", handoff_prompt)
        self.assertIn("Phase 1 refactor auth module.", handoff_prompt)
        self.assertIn("value.py", handoff_prompt)

    def test_models_probe_includes_cli_args_and_quota_status_and_preflight_warning(self):
        data = routing.probe(self.ws, codex_cmd=self.fake_cmd)
        self.assertIn("quota_status", data)
        self.assertEqual(data["quota_status"]["level"], "ok")
        self.assertTrue(data["models"])
        first_model = data["models"][0]
        self.assertEqual(first_model["provider"], "openai")
        self.assertTrue(first_model["allowed_by_policy"])
        self.assertEqual(first_model["cli_args"], ["--provider", "openai", "--model", first_model["model"]])

        # Simulate high-usage cached rate limits -> zero-RPC pre-flight warning triggers.
        cache_path = self.ws.state_dir / "model-catalog-cache.json"
        cached = runtime.read_json(cache_path)
        cached["data"]["rate_limits"] = {
            "ordinaryUsageAllowed": False,
            "rateLimits": {
                "primary": {"usedPercent": 100, "windowDurationMins": 300},
                "secondary": {"usedPercent": 96, "windowDurationMins": 10080},
                "planType": "plus",
            },
        }
        runtime.atomic_json(cache_path, cached)
        warn = routing.cached_quota_warning(self.ws.state_dir, requested={"model": "codex/gpt-6.2-sol"})
        self.assertIsNotNone(warn)
        self.assertEqual(warn["level"], "critical")
        self.assertIn("primary=100%", warn["message"])
        self.assertIn("--handoff-from", warn["message"])

    def test_auto_reconcile_on_timeout_resolves_completed_turn_cleanly(self):
        # Simulate a timeout right as the turn finishes on the App Server: execute_run catches Interrupted("...timeout..."),
        # and with auto_reconcile=True immediately calls reconcile_run to resolve status cleanly.
        orig_run = codex_app_server.run

        def timeout_after_turn_bound(*args, **kwargs):
            state = kwargs["state"]
            save_fn = kwargs["save_fn"]
            # First let the fake run complete on disk to obtain a real thread/turn, then fake a timeout while turn_pending.
            ws = kwargs["ws"]
            artifact_dir = kwargs["artifact_dir"]
            # Use fake_app_server in ambiguous mode so thread/turn exist in fake store, then raise timeout Interrupted.
            self.mode(ambiguous=True, not_loaded=True)
            try:
                orig_run(*args, **kwargs)
            except runtime.WorkflowError:
                raise runtime.Interrupted("App Server RPC/Turn timeout; inspect the saved Thread before continuing.")
            return 0

        with mock.patch.object(codex_app_server, "run", side_effect=timeout_after_turn_bound):
            state, _ = runtime.execute_run(
                self.ws, "Run final test suite.",
                codex_cmd=self.fake_cmd, backend_override="app-server",
                timeout=15, auto_reconcile=True,
            )
        self.assertEqual(state["status"], "completed", state)
        self.assertFalse(state["turn_pending"])
        self.assertTrue(state.get("auto_reconciled"))
        self.assertIsNone(state.get("error"))
        self.assertTrue(Path(state["result_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
