"""Offline regression tests for v0.3.3 routing and workspace handling."""
import json
import subprocess
import tempfile
import time
import threading
import queue
import sys
import os
import types
import unittest
from pathlib import Path
from unittest import mock

import test_runtime_slice1  # Initializes the project scripts path.
import config
import routing
import runtime
import inbox
import backends.codex_app_server as app_server
from backends.codex_app_server import RpcError, Client, save_partial_progress


class RoutingHardeningTests(unittest.TestCase):
    def test_workspace_tiers_merge_by_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            global_file = root / "global.json"
            global_file.write_text(json.dumps({"routing": {"tiers": {"a": {"model": "one"}, "b": {"model": "two"}}}}), encoding="utf-8")
            (root / "config.json").write_text(json.dumps({"routing": {"tiers": {"a": {"model": "new"}}}}), encoding="utf-8")
            with mock.patch.dict("os.environ", {"AGY_CODEX_CONFIG": str(global_file)}):
                tiers = config.load(root)["routing"]["tiers"]
            self.assertEqual(tiers, {"a": {"model": "new"}, "b": {"model": "two"}})

    def test_unknown_quota_and_unconfigured_external(self):
        self.assertEqual(routing.quota_status({})["level"], "unknown")
        external = {"provider": "openai", "model": "external/model", "allowed_by_policy": True, "cli_args": ["--model", "external/model"]}
        result = routing.quota_status({"ordinaryUsageAllowed": False}, models=[external])
        self.assertIsNone(result["recommended_external_cli_args"])

    def test_unsupported_provider_method_keeps_models_and_rates(self):
        rpc = mock.Mock()
        def call(method, params, timeout):
            if method == "modelProvider/list":
                raise RpcError(method, {"code": -32601, "message": "not found"})
            return {"config/read": {"config": {}}, "model/list": {"data": [{"id": "m", "description": "model", "contextWindow": 100}]}, "account/rateLimits/read": {"ordinaryUsageAllowed": True}}[method]
        rpc.call.side_effect = call
        with tempfile.TemporaryDirectory() as root, mock.patch.dict("os.environ", {"AGY_CODEX_CONFIG": str(Path(root) / "missing")}):
            result = routing.discover(rpc, root, root)
        self.assertEqual(result["discovery"]["providers"], "unsupported")
        self.assertEqual(result["models"][0]["context_window"], 100)
        self.assertEqual(result["quota_status"]["level"], "ok")

    def test_git_access_failure_is_not_nongit(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(runtime, "git", side_effect=runtime.WorkflowError("dubious ownership")):
            with self.assertRaisesRegex(runtime.WorkflowError, "dubious ownership"):
                runtime.resolve_workspace(root)

    def test_terminal_error_and_failure_mapping(self):
        summary = runtime.EventSummary()
        error = {"message": "too much context", "codexErrorInfo": "contextWindowExceeded"}
        summary.feed(json.dumps({"type": "turn.failed", "error": error}))
        self.assertEqual(summary.data["terminal_error"], error)
        result = runtime.classify_failure({}, error)
        self.assertEqual((result["failure_reason"], result["next_action"]), ("context_window_exceeded", "handoff"))
        self.assertEqual(runtime.classify_failure({"turn_pending": True}, error)["next_action"], "reconcile")

    def test_failure_reason_variants(self):
        for raw, expected in [("usageLimitExceeded", "usage_limit_exceeded"), ("timeout", "timeout"), ("missing final answer", "missing_final_answer")]:
            with self.subTest(raw=raw):
                self.assertEqual(runtime.classify_failure({}, raw)["failure_reason"], expected)
        self.assertEqual(runtime.classify_failure({}, exc=runtime.ProviderStalled(2))["next_action"], "retry_or_handoff")

    def test_partial_replaces_previous_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "last-message.md").write_text("old final", encoding="utf-8")
            state = {}
            save_partial_progress(root, state, "second", {"first": "old"}, {"second": ["new"]})
            self.assertEqual(state["result_kind"], "partial")
            self.assertNotIn("old", (root / "last-message.md").read_text(encoding="utf-8"))
            save_partial_progress(root, state, "third", {}, {})
            self.assertEqual(state["result_kind"], "none")
            self.assertFalse((root / "last-message.md").exists())

    def test_changed_file_summary_is_bounded(self):
        files = [f"dir{i % 8}/file{i}.py" for i in range(400)]
        result = runtime.summarize_changed_files(files, max_chars=300)
        self.assertLessEqual(len(result), 300)
        self.assertIn("summary.json", result)

    def test_cache_key_launcher_and_ttl(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            codex_home = root / "codex-home"
            codex_home.mkdir()
            with mock.patch.dict("os.environ", {"AGY_CODEX_CONFIG": str(root / "absent"), "CODEX_HOME": str(codex_home)}):
                launcher = ["fixture-launcher"]
                key = routing._cache_key(root, {}, True, launcher)
                data = {"rate_limits": {"rateLimits": {"primary": {"usedPercent": 90}}}}
                runtime.atomic_json(root / "model-catalog-cache.json", {"key": key, "launcher": launcher, "cached_at": time.time(), "quota_observed_at": time.time(), "data": data})
                self.assertEqual(routing.cached_quota_warning(root, launcher=launcher)["level"], "warning")
                self.assertEqual(routing.cached_quota_warning(root)["level"], "warning")
                self.assertIsNone(routing.cached_quota_warning(root, launcher=["other"]))
                with mock.patch.dict("os.environ", {"CODEX_HOME": str(root / "different-home")}):
                    self.assertIsNone(routing.cached_quota_warning(root))
                with mock.patch("time.time", return_value=time.time() + 121):
                    self.assertIsNone(routing.cached_quota_warning(root, launcher=launcher))
                (codex_home / "config.toml").write_text("model = 'new'\n", encoding="utf-8")
                self.assertIsNone(routing.cached_quota_warning(root))

    def test_short_quota_refresh(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict("os.environ", {"AGY_CODEX_CONFIG": str(Path(root) / "absent")}):
            rpc = mock.Mock()
            rpc.call.return_value = {"rateLimits": {"primary": {"usedPercent": 90}}}
            result = routing.refresh_quota(rpc, root, ["worker"], {})
            self.assertEqual(result["level"], "warning")
            rpc.call.assert_called_once_with("account/rateLimits/read", {}, timeout=5)

    def test_local_catalog_exact_model_and_configured_tiers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "catalog.json").write_text(json.dumps({"models": [{"slug": "m", "context_window": 8192}, {"slug": "m-other", "context_window": 1}]}), encoding="utf-8")
            config_path = root / "config.json"
            config_path.write_text(json.dumps({"routing": {"tiers": {"standard": {"model": "m"}}}}), encoding="utf-8")
            rpc = mock.Mock()
            rpc.call.side_effect = lambda method, params, timeout: {
                "config/read": {"config": {"model_catalog_json": "catalog.json"}},
                "modelProvider/list": {"data": ["openai"], "defaultProviderId": "openai"},
                "model/list": {"data": [{"id": "m", "description": "text", "inputModalities": ["text"]}]},
            }[method]
            with mock.patch.dict("os.environ", {"CODEX_HOME": str(root), "AGY_CODEX_CONFIG": str(config_path)}):
                result = routing.discover(rpc, root, root, include_rates=False)
            entry = result["models"][0]
            self.assertEqual(entry["context_window"], 8192)
            self.assertEqual(entry["context_window_source"], "model_catalog_json")
            self.assertEqual(entry["configured_tiers"], ["standard"])
            self.assertEqual(entry["inputModalities"], ["text"])

    def test_unrelated_provider_error_propagates(self):
        rpc = mock.Mock()
        rpc.call.side_effect = [{"config": {}}, RpcError("modelProvider/list", {"code": -32600, "message": "invalid credentials"})]
        with self.assertRaises(RpcError):
            routing.discover(rpc, ".", ".", include_rates=False)

    def test_dynamic_wait_deadline(self):
        client = Client(".", ["worker"], ".", timeout=1)
        client.p = mock.Mock()
        client.p.poll.return_value = None
        client.deadline = time.monotonic() + .15
        start = time.monotonic()
        extended = False
        def tick():
            nonlocal extended
            if not extended and time.monotonic() - start > .08:
                client.deadline += .25
                extended = True
        client.wait(lambda: time.monotonic() - start > .22, tick=tick)
        self.assertTrue(extended)

    def test_explicit_launcher_is_strict(self):
        with mock.patch.object(runtime.shutil, "which", return_value=None):
            with self.assertRaisesRegex(runtime.WorkflowError, "Explicit Codex launcher"):
                runtime.resolve_codex("nonexistent-worker-xyz")

    def test_excluded_auto_launcher(self):
        with mock.patch.dict("os.environ", {"AGY_CODEX_EXE": "C:/x/.codex/.sandbox-bin/codex.exe", "CODEX_CLI_PATH": ""}), mock.patch.object(runtime.shutil, "which", return_value=None), mock.patch.object(runtime, "_is_windows", return_value=False):
            with self.assertRaises(runtime.WorkflowError):
                runtime.resolve_codex()

    @unittest.skipUnless(os.name == "nt", "Windows Desktop discovery")
    def test_windows_desktop_discovery_prefers_newest_and_diagnoses_companion(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            for version in ("1.2.0", "1.10.0"):
                path = local / "Microsoft" / "WindowsApps" / ("OpenAI.Codex_" + version + "_x64") / "app" / "resources" / "codex.exe"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"fixture")
            env = {"LOCALAPPDATA": str(local), "AGY_CODEX_EXE": "", "CODEX_CLI_PATH": ""}
            with mock.patch.dict(os.environ, env), mock.patch.object(runtime.shutil, "which", return_value=None):
                info = runtime.resolve_codex_info()
            self.assertIn("1.10.0", info["path"])
            self.assertEqual(info["source"], "WindowsApps")
            self.assertIn("codex-code-mode-host.exe", info["diagnostic"])

    def test_corrupt_usage_is_safe(self):
        from backends.usage import observed
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "round-usage.json").write_text("{", encoding="utf-8")
            self.assertEqual(observed(Path(root)), {})


class RunHardeningTests(unittest.TestCase):
    def setUp(self):
        self.f = test_runtime_slice1.Slice1RuntimeTests("test_nongit_unicode_path_run_resume_and_token_filtering")
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.ws = runtime.resolve_workspace(self.f.make_nongit())
        self.launcher = [sys.executable, str(test_runtime_slice1.FAKE_APP)]

    def run_worker(self, prompt="objective", **kwargs):
        return runtime.execute_run(self.ws, prompt, codex_cmd=self.launcher, timeout=15, **kwargs)

    def test_explicit_tier_overrides_config_and_explicit_model_wins(self):
        self.f.configure(backend="app-server", codex={"model": "configured"},
                         routing={"tiers": {"heavy": {"model": "tier-model", "reasoning_effort": "high"}}})
        first, _ = self.run_worker(tier="heavy")
        self.assertEqual(first["codex_requested"]["model"], "tier-model")
        self.assertEqual(first["model_selection_source"], "explicit_tier")
        second, _ = self.run_worker(tier="heavy", codex={"model": "override"})
        self.assertEqual(second["codex_requested"]["model"], "override")
        self.assertEqual(second["model_selection_source"], "explicit_model")

    def test_consecutive_handoffs_keep_raw_objective(self):
        first, _ = self.run_worker("ORIGINAL OBJECTIVE")
        second, _ = self.run_worker("SECOND OBJECTIVE", handoff_from=first["run_id"])
        third, _ = self.run_worker("THIRD OBJECTIVE", handoff_from=second["run_id"])
        text = (Path(third["artifact_dir"]) / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("ORIGINAL OBJECTIVE", text)
        self.assertEqual((Path(second["artifact_dir"]) / "task-prompt.txt").read_text(encoding="utf-8"), "SECOND OBJECTIVE")

    def test_changed_file_sources_and_usage(self):
        state, summary = self.run_worker()
        self.assertEqual(state["result_kind"], "final")
        self.assertEqual(state["worker_event_files"], ["value.py"])
        self.assertEqual(state["workspace_delta_files"], [])
        self.assertEqual(summary["usage"], state["usage"])
        self.assertEqual(state["context"]["last_input_tokens"], 12)
        self.assertEqual(state["context"]["model_context_window"], 1000)

    def test_failed_turn_preserves_error_and_usage(self):
        self.f.mode(terminal_error={"message": "Context too large", "codexErrorInfo": "contextWindowExceeded"})
        state, summary = self.run_worker()
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["failure_reason"], "context_window_exceeded")
        self.assertEqual(state["next_action"], "handoff")
        self.assertEqual(state["error"], "Context too large")
        self.assertEqual(summary["usage"], state["usage"])
        self.assertGreater(state["usage"]["input_tokens"], 0)

    def test_exec_context_failure_has_same_recovery_action(self):
        worker = self.f.tmp / "failed_exec.py"
        worker.write_text('import json\nprint(json.dumps({"type":"thread.started","thread_id":"exec-thread"}), flush=True)\nprint(json.dumps({"type":"turn.failed","error":{"message":"Too much context","codexErrorInfo":"contextWindowExceeded"}}), flush=True)\n', encoding="utf-8", newline="\n")
        state, _ = runtime.execute_run(self.ws, "work", backend_override="exec", codex_cmd=[sys.executable, str(worker)], timeout=10)
        self.assertEqual(state["failure_reason"], "context_window_exceeded")
        self.assertEqual(state["next_action"], "handoff")
        self.assertEqual(state["error"], "Too much context")

    def test_queued_second_turn_failure_does_not_reuse_first_answer(self):
        self.f.mode(terminal_error={"message": "second failed"}, fail_on_turn=2, failure_delta="second partial")
        original_open = inbox.open_window
        count = 0
        def open_and_queue(target, state):
            nonlocal count
            window = original_open(target, state)
            count += 1
            if count == 1:
                inbox.publish(target, "queue", "supplement")
            return window
        with mock.patch.object(inbox, "open_window", side_effect=open_and_queue):
            state, _ = self.run_worker()
        self.assertEqual(len(self.f.calls("turn/start")), 2)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["result_kind"], "partial")
        result = (Path(state["artifact_dir"]) / "last-message.md").read_text(encoding="utf-8")
        self.assertIn("second partial", result)
        self.assertNotIn("Fixture implementation", result)

    def test_soft_brake_rejection_and_accepted_queue_disposition(self):
        original_wait = app_server.Client.wait
        original_open = inbox.open_window
        real_clock = time.monotonic
        for rejected in (True, False):
            with self.subTest(rejected=rejected):
                self.f.mode(hold=True, other_steer_error=rejected)
                offset = [0]
                fake_time = types.SimpleNamespace(monotonic=lambda: real_clock() + offset[0])
                open_count = [0]
                def open_and_queue(target, state):
                    window = original_open(target, state)
                    open_count[0] += 1
                    if open_count[0] == 1:
                        inbox.publish(target, "queue", "queued clarification")
                    return window
                def accelerated_wait(client, predicate, tick=None, timeout=None):
                    offset[0] = 52
                    return original_wait(client, predicate, tick=tick, timeout=timeout)
                with (mock.patch.object(app_server, "time", fake_time),
                      mock.patch.object(app_server.Client, "wait", accelerated_wait),
                      mock.patch.object(inbox, "open_window", side_effect=open_and_queue)):
                    state, _ = runtime.execute_run(self.ws, "work", codex_cmd=self.launcher, timeout=60)
                self.assertTrue(state.get("soft_brake_attempted"), state)
                self.assertIs(state.get("soft_brake_accepted"), not rejected)
                if rejected:
                    self.assertIn("invalid input", state.get("soft_brake_error", ""))
                    self.assertEqual(state["queue_turns"], 1)
                else:
                    self.assertEqual(state["queue_turns"], 0)
                    acks = [runtime.read_json(p) for p in Path(state["inbox_dir"]).glob("*/ack/*.json")]
                    self.assertTrue(any(a.get("action") == "queue" and a.get("status") == "deferred" for a in acks))


class InstallerEncodingTests(unittest.TestCase):
    def test_cp1252_console(self):
        with tempfile.TemporaryDirectory() as directory:
            env = os.environ.copy()
            env.update(PYTHONIOENCODING="cp1252", HOME=directory, USERPROFILE=directory)
            installer = Path(__file__).resolve().parents[1] / "install.py"
            result = subprocess.run([sys.executable, str(installer), "--project", directory], env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_cp1252_json_with_unicode_path(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "参考资料😀"
            project.mkdir()
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "cp1252"
            installer = Path(__file__).resolve().parents[1] / "install.py"
            result = subprocess.run([sys.executable, str(installer), "--project", str(project), "--json"], env=env, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout.decode("cp1252"))
            self.assertIn(project.name, data["plugin"])

    def test_cli_cp1252_status_unicode_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / "项目资料😀"
            project.mkdir()
            env = os.environ.copy()
            env.update(PYTHONIOENCODING="cp1252", HOME=directory, USERPROFILE=directory)
            cli = Path(__file__).resolve().parents[1] / "skills" / "agy-codex" / "scripts" / "user_cli.py"
            for json_mode in (False, True):
                args = [sys.executable, str(cli), "status", "--cwd", str(project)]
                if json_mode:
                    args.append("--json")
                result = subprocess.run(args, env=env, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                if json_mode:
                    self.assertIn(project.name, json.loads(result.stdout.decode("cp1252"))["workspace"])
