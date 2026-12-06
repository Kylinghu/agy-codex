"""Offline integration tests for v0.3.2 worker execution."""
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

import test_runtime_slice1 as fixtures
import routing
import runtime
import user_cli
from backends.codex_app_server import Client


class V032RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.Slice1RuntimeTests("test_cli_run_status_models_and_nongit_doctor")
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.ws = runtime.resolve_workspace(self.f.make_nongit())

    def run_worker(self, **kwargs):
        return runtime.execute_run(
            self.ws, "Complete the fixture task.", timeout=10,
            codex_cmd=[sys.executable, str(fixtures.FAKE_APP)], **kwargs,
        )

    def cli(self, *args):
        out, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(user_cli, "resolve_codex", return_value=[sys.executable, str(fixtures.FAKE_APP)]),
              redirect_stdout(out), redirect_stderr(stderr)):
            rc = user_cli.main(["--cwd", str(self.ws.cwd), "run", "--codex", "fixture", *args])
        return rc, out.getvalue(), stderr.getvalue()

    def test_bound_silent_turn_is_interrupted_and_can_resume(self):
        self.f.mode(hold=True)
        state, _ = self.run_worker(first_activity_timeout=0.3, auto_reconcile=True)
        self.assertEqual(state["status"], "interrupted", state)
        self.assertEqual(state["failure_reason"], "provider_stalled")
        self.assertFalse(state["turn_pending"])
        self.assertIsNone(state["child_pid"])
        self.assertEqual(len(self.f.calls("turn/interrupt")), 1)
        self.f.mode()
        resumed, _ = self.run_worker(resume=state["run_id"])
        self.assertEqual(resumed["status"], "completed", resumed)

    def test_empty_notifications_cannot_hide_stall_before_turn_start_reply(self):
        self.f.mode(hold=True, hold_start_reply=True, silent_noise=True)
        state, summary = self.run_worker(first_activity_timeout=0.3)
        self.assertEqual(state["failure_reason"], "provider_stalled", state)
        self.assertEqual(summary["failure_reason"], "provider_stalled")
        self.assertEqual(state["last_turn_status"], "interrupted")

    def test_silent_turn_submission_stalls_without_interrupting_an_unknown_turn(self):
        self.f.mode(silent_start=True)
        rc, output, _ = self.cli("--first-activity-timeout", "1", "--timeout", "5", "--quiet", "--json", "work")
        run = json.loads(output)
        self.assertEqual(rc, 2)
        self.assertEqual(run.get("failure_reason"), "provider_stalled", run)
        self.assertEqual(run["status"], "unknown")
        self.assertTrue(run["turn_pending"])
        self.assertIsNone(run["active_turn_id"])
        self.assertEqual(len(self.f.calls("turn/start")), 1)
        self.assertEqual(self.f.calls("turn/interrupt"), [])

    def test_unconfirmed_interrupt_leaves_pending_turn_and_reports_stall_in_cli(self):
        self.f.mode(hold=True, unconfirmed_interrupt=True)
        rc, output, _ = self.cli("--first-activity-timeout", "1", "--timeout", "8", "--quiet", "--json", "work")
        run = json.loads(output)
        self.assertEqual(rc, 2)
        self.assertEqual(run["status"], "unknown")
        self.assertEqual(run["failure_reason"], "provider_stalled")
        self.assertTrue(run["turn_pending"])
        self.assertTrue(runtime._lock_is_free(self.ws.lock_path))

    def test_any_real_activity_permanently_disarms_first_activity_deadline(self):
        for activity in ("reasoning", "command", "usage"):
            with self.subTest(activity=activity):
                self.f.mode(hold=True, held_activity=activity, finish_after=0.75)
                state, _ = self.run_worker(first_activity_timeout=0.3)
                self.assertEqual(state["status"], "completed", state)
        self.assertEqual(self.f.calls("turn/interrupt"), [])

    def test_zero_disables_first_activity_deadline(self):
        self.f.mode(hold=True, finish_after=0.55)
        state, _ = self.run_worker(first_activity_timeout=0)
        self.assertEqual(state["status"], "completed", state)

    def test_exec_backend_detects_silence_after_turn_start(self):
        worker = self.f.tmp / "silent_exec.py"
        worker.write_text(
            'import time\nprint(\'{"type":"thread.started","thread_id":"T"}\', flush=True)\n'
            'print(\'{"type":"turn.started"}\', flush=True)\ntime.sleep(10)\n',
            encoding="utf-8", newline="\n",
        )
        state, _ = runtime.execute_run(self.ws, "Try the worker.", backend_override="exec",
                                       codex_cmd=[sys.executable, str(worker)], timeout=8, first_activity_timeout=0.3)
        self.assertEqual(state["failure_reason"], "provider_stalled", state)
        self.assertEqual(state["status"], "interrupted")
        self.assertIsNone(state["child_pid"])

    def test_catalog_classifies_gateway_models_and_recommends_external_route_at_85(self):
        self.f.mode(models=["gpt-6.2-sol", "openai/gpt-6.2-sol", "codex/gpt-6.2-sol",
                            "agentrouter/gpt-6.2-sol", "any/gpt-6.1-sol", "google/models/gemini"],
                    primary_used=85)
        data = routing.probe(self.ws, codex_cmd=[sys.executable, str(fixtures.FAKE_APP)])
        self.assertEqual({m["model"]: m["route_scope"] for m in data["models"]}, {
            "gpt-6.2-sol": "account", "openai/gpt-6.2-sol": "account", "codex/gpt-6.2-sol": "account",
            "agentrouter/gpt-6.2-sol": "external", "any/gpt-6.1-sol": "external",
            "google/models/gemini": "external",
        })
        self.assertEqual(data["quota_status"]["level"], "warning")
        self.assertIsNone(data["quota_status"]["recommended_external_cli_args"])
        self.assertEqual(routing.route_scope("magpie", "gpt-6.2-sol"), "external")
        self.f.mode(primary_used=84)
        data = routing.probe(self.ws, codex_cmd=[sys.executable, str(fixtures.FAKE_APP)], refresh=True)
        self.assertEqual(data["quota_status"]["level"], "ok")

    def test_quota_warning_uses_effective_route_and_account_thread_history(self):
        self.f.mode(primary_used=85, models=["gpt-6.2-sol", "any/gpt-6.1-sol"])
        routing.probe(self.ws, codex_cmd=[sys.executable, str(fixtures.FAKE_APP)])
        rc, output, stderr = self.cli("--json", "--model", "gpt-6.2-sol", "work")
        self.assertEqual(rc, 0)
        account = json.loads(output)
        self.assertTrue(account["quota_applies"])
        self.assertIn("primary=85%", stderr)
        self.assertIn("split the task", account["quota_warning"]["message"])

        crossing, _ = self.run_worker(resume=account["run_id"], codex={"model": "any/gpt-6.1-sol"})
        self.assertEqual(crossing["route_scope"], "external")
        self.assertTrue(crossing["quota_applies"])
        self.assertIn("compaction", crossing["quota_warning"]["message"])

        handoff, _ = self.run_worker(handoff_from=crossing["run_id"], codex={"model": "any/gpt-6.1-sol"})
        resumed, _ = self.run_worker(resume=handoff["run_id"])
        self.f.mode(default_model="agentrouter/gpt-6.2-sol")
        default_external, _ = self.run_worker()
        for run in (handoff, resumed, default_external):
            self.assertEqual(run["status"], "completed", run)
            self.assertFalse(run["quota_applies"])
            self.assertNotIn("quota_warning", run)
        self.assertEqual(resumed["codex_requested"]["model"], "any/gpt-6.1-sol")

    def test_non_openai_provider_resume_inherits_route_despite_default_config(self):
        self.f.mode(provider="magpie")
        self.f.configure(backend="app-server", codex={"model_provider": "openai", "model": "native"})
        first, _ = self.run_worker(codex={"model_provider": "magpie", "model": "external"})
        second, _ = self.run_worker(resume=first["run_id"])
        self.assertEqual(second["status"], "completed", second)
        self.assertEqual(second["codex_requested"], {"model_provider": "magpie", "model": "external"})
        self.assertFalse(second["quota_applies"])

    def test_git_snapshot_includes_script_edits_and_omits_preexisting_dirt(self):
        repo = self.f.make_git_repo()
        self.ws = runtime.resolve_workspace(repo)
        (repo / "keep dirty.txt").write_text("unchanged", encoding="utf-8", newline="\n")
        (repo / "dirty.py").write_text("before", encoding="utf-8", newline="\n")
        (repo / "remove.txt").write_text("before", encoding="utf-8", newline="\n")
        self.f.mode(script_edits={"dirty.py": "afters", "脚本.txt": "new", "remove.txt": None}, absolute_event_path=True)
        rc, output, _ = self.cli("--quiet", "--json", "work")
        self.assertEqual(rc, 0)
        run = json.loads(output)
        expected = {"value.py", "dirty.py", "脚本.txt", "remove.txt"}
        self.assertCountEqual(run["changed_files"], expected)
        self.assertEqual(run["progress"]["changed_file_count"], 4)
        saved = runtime.load_run(self.ws, run["run_id"])
        self.assertCountEqual(saved["changed_files"], expected)
        self.assertCountEqual(runtime.read_json(Path(saved["artifact_dir"]) / "summary.json")["changed_files"], expected)
        self.f.mode()
        handoff, _ = self.run_worker(handoff_from=run["run_id"])
        prompt = (Path(handoff["artifact_dir"]) / "prompt.txt").read_text(encoding="utf-8")
        recorded = next(line for line in prompt.splitlines() if line.startswith("- Recorded changed files:"))
        self.assertCountEqual(recorded.removeprefix("- Recorded changed files: ").split(", "), expected)

    def test_git_snapshot_keeps_tracking_other_files_when_entries_are_inaccessible(self):
        repo = self.f.make_git_repo()
        locked = repo / "locked.xlsx"
        inaccessible = repo / "unavailable.sqlite"
        dirty = repo / "dirty.py"
        locked.write_bytes(b"locked content")
        inaccessible.write_bytes(b"inaccessible content")
        dirty.write_bytes(b"before")
        metadata = locked.stat()
        open_file, stat_file = Path.open, Path.stat

        def open_unless_locked(path, *args, **kwargs):
            if path == locked:
                raise PermissionError(path)
            return open_file(path, *args, **kwargs)

        def stat_if_accessible(path, *args, **kwargs):
            if path == inaccessible:
                raise PermissionError(path)
            return stat_file(path, *args, **kwargs)

        with (mock.patch.object(Path, "open", open_unless_locked),
              mock.patch.object(Path, "stat", stat_if_accessible)):
            before = runtime.worktree_snapshot(repo)
            dirty.write_bytes(b"afters")
            after = runtime.worktree_snapshot(repo)

        self.assertEqual(before["locked.xlsx"][1], (metadata.st_size, metadata.st_mtime_ns))
        self.assertIsNone(before["unavailable.sqlite"][1])
        self.assertEqual(runtime.changed_paths(repo, [], before, after), ["dirty.py"])

    def test_git_snapshot_resolves_deletions_and_renames(self):
        repo = self.f.make_git_repo()
        before = runtime.worktree_snapshot(repo)
        (repo / "value.py").rename(repo / "renamed.py")
        self.assertCountEqual(runtime.changed_paths(repo, [], before, runtime.worktree_snapshot(repo)),
                              ["renamed.py", "value.py"])
        # Porcelain v1 -z puts the new name before the original for a staged rename.
        with mock.patch.object(runtime, "git", return_value=b"R  renamed.py\0value.py\0"):
            after = runtime.worktree_snapshot(repo)
            self.assertCountEqual(runtime.changed_paths(repo, [], before, after), ["renamed.py", "value.py"])

    def test_nongit_and_read_only_runs_skip_git_snapshot(self):
        for sandbox in ("workspace-write", "read-only"):
            self.f.mode(script_edits={"script.txt": "written without an event"})
            if sandbox == "read-only":
                self.ws = runtime.resolve_workspace(self.f.make_git_repo())
            with mock.patch.object(runtime, "worktree_snapshot") as snapshot:
                run, summary = self.run_worker(sandbox=sandbox)
                self.assertEqual(run["status"], "completed", run)
                self.assertEqual(summary["changed_files"], ["value.py"])
                snapshot.assert_not_called()

    def test_external_dirs_are_canonical_inherited_and_never_writable(self):
        reference = self.f.make_nongit("参考资料")
        other = self.f.make_nongit("more")
        rc, output, _ = self.cli("--quiet", "--json", "--ro-dir", "../参考资料", "--ro-dir", str(other), "work")
        self.assertEqual(rc, 0)
        first = json.loads(output)
        refs = [str(reference.resolve()), str(other.resolve())]
        self.assertEqual(first["read_only_dirs"], refs)
        resumed, _ = self.run_worker(resume=first["run_id"], isolate_temp=True)
        handoff, _ = self.run_worker(handoff_from=resumed["run_id"], isolate_temp=True)
        extra = self.f.make_nongit("extra")
        read_only, _ = self.run_worker(resume=handoff["run_id"], sandbox="read-only", read_only_dirs=[extra])
        for run in (resumed, handoff):
            self.assertEqual(run["read_only_dirs"], refs)
        self.assertEqual(read_only["read_only_dirs"], [*refs, str(extra.resolve())])
        turn_params = [c["params"] for c in self.f.calls("turn/start")]
        self.assertIn(refs[0], turn_params[0]["input"][0]["text"])
        self.assertNotIn(refs[0], turn_params[1]["input"][0]["text"])
        self.assertIn(refs[0], turn_params[2]["input"][0]["text"])
        self.assertNotIn(refs[0], turn_params[3]["input"][0]["text"])
        self.assertIn(str(extra.resolve()), turn_params[3]["input"][0]["text"])
        for params in turn_params:
            policy = params.get("sandboxPolicy") or {}
            self.assertTrue(set(policy.get("writableRoots", [])).isdisjoint([*refs, str(extra.resolve())]))
            self.assertNotIn("readableRoots", policy)
        self.assertEqual(turn_params[3]["sandboxPolicy"]["type"], "readOnly")
        run, _ = self.run_worker(backend_override="exec", read_only_dirs=[other])
        inv = runtime.read_json(Path(run["artifact_dir"]) / "invocation.json")
        self.assertNotIn("--add-dir", inv["argv"])

    def test_bad_reference_path_fails_before_launch(self):
        for bad in (self.f.tmp / "absent", self.ws.root_path / "source.txt", self.ws.root_path, self.f.tmp):
            with self.subTest(bad=bad), self.assertRaisesRegex(runtime.WorkflowError, "--ro-dir"):
                self.run_worker(read_only_dirs=[bad])
        self.assertEqual(self.f.calls(), [])


class AppServerClientTests(unittest.TestCase):
    def test_late_interrupt_reply_does_not_hide_turn_completion(self):
        rpc = Client(Path.cwd(), [], Path.cwd(), timeout=10)
        rpc.trace = io.StringIO()
        rpc.p = mock.Mock(poll=lambda: None)
        notifications = []
        rpc.notify = notifications.append

        with self.assertRaisesRegex(runtime.Interrupted, "RPC/Turn timeout"):
            rpc.call("turn/interrupt", {"threadId": "thread-1", "turnId": "turn-1"}, timeout=0.01)
        request = json.loads(rpc.outgoing.get_nowait())
        completed = {"method": "turn/completed", "params": {
            "threadId": "thread-1", "turn": {"id": "turn-1", "status": "interrupted"},
        }}
        for event in ({"id": request["id"], "result": {}}, completed):
            rpc.incoming.put(json.dumps(event).encode("utf-8"))

        rpc.wait(lambda: completed in notifications, timeout=2)
        self.assertEqual(notifications, [completed])


class TempAclShimTests(unittest.TestCase):
    shim_dir = fixtures.SCRIPTS / "_win_sandbox_site"

    def test_mkdir_only_rewrites_restricted_modes_inside_temp(self):
        spec = spec_from_file_location("agy_test_site", self.shim_dir / "sitecustomize.py")
        shim = module_from_spec(spec)
        spec.loader.exec_module(shim)
        original = mock.Mock()
        root = Path.cwd() / "isolated-temp"
        inside = root / "child"
        outside = root.with_name("isolated-temp-sibling") / "child"
        mkdir = shim._mkdir_with_inherited_acl(original, root)
        mkdir(inside, 0o700)
        mkdir(os.fsencode(inside), mode=0o700)
        mkdir(inside, mode=0o755)
        mkdir(outside, mode=0o700)
        mkdir(root / ".." / "escape", 0o700)
        mkdir(root, mode=0o700)
        mkdir(inside, 0o700, dir_fd=7)
        self.assertEqual(original.call_args_list, [
            mock.call(inside, 0o777, dir_fd=None), mock.call(os.fsencode(inside), 0o777, dir_fd=None),
            mock.call(inside, 0o755, dir_fd=None), mock.call(outside, 0o700, dir_fd=None),
            mock.call(root / ".." / "escape", 0o700, dir_fd=None), mock.call(root, 0o700, dir_fd=None),
            mock.call(inside, 0o700, dir_fd=7),
        ])

    def test_mkdir_callable_does_not_bind_as_class_method(self):
        spec = spec_from_file_location("agy_test_site", self.shim_dir / "sitecustomize.py")
        shim = module_from_spec(spec)
        spec.loader.exec_module(shim)
        original = mock.Mock()
        root = Path.cwd() / "isolated-temp"
        mkdir = shim._mkdir_with_inherited_acl(original, root)
        class Accessor:
            pass
        Accessor.mkdir = mkdir
        target = root / "child"
        Accessor().mkdir(target, 0o700)
        original.assert_called_once_with(target, 0o777, dir_fd=None)

    def test_chain_load_executes_downstream_sitecustomize_with_its_own_identity(self):
        with TemporaryDirectory() as directory:
            downstream = Path(directory) / "sitecustomize.py"
            downstream.write_text('VALUE = "downstream"\n', encoding="utf-8", newline="\n")
            env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(self.shim_dir), directory)),
                       AGY_CODEX_SANDBOX_TEMP=directory, AGY_CODEX_DISABLE_TEMP_ACL_SHIM="1")
            probe = subprocess.run(
                [sys.executable, "-B", "-c", "import os, sitecustomize; "
                 "print(sitecustomize.VALUE, os.path.basename(os.path.dirname(sitecustomize.__file__)), os.mkdir.__module__)"],
                cwd=directory, env=env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(probe.stdout.strip(), f"downstream {downstream.parent.name} {'nt' if os.name == 'nt' else 'posix'}")

    @unittest.skipUnless(os.name == "nt", "Windows environment injection")
    def test_auto_shim_only_for_windows_workspace_write_and_honors_opt_out(self):
        with TemporaryDirectory() as directory:
            state = Path(directory).resolve()
            temp = state / "run-temp" / "test-run"
            temp.mkdir(parents=True)
            shim_dir = state / "win-sandbox-site"
            shim = shim_dir / "sitecustomize.py"
            with mock.patch.dict(os.environ, {"AGY_CODEX_STATE_DIR": str(state), "PYTHONPATH": "inherited",
                                               "AGY_CODEX_DISABLE_TEMP_ACL_SHIM": "1"}):
                self.assertNotIn("PYTHONPATH", runtime.isolated_temp_env(temp, "workspace-write"))
                with mock.patch.dict(os.environ, {"AGY_CODEX_DISABLE_TEMP_ACL_SHIM": "0"}):
                    self.assertNotIn("PYTHONPATH", runtime.isolated_temp_env(temp, "read-only"))
                    self.assertFalse(shim_dir.exists())
                    env = runtime.isolated_temp_env(temp, "workspace-write")
                    child_env = dict(os.environ, **env)
            self.assertEqual(env["PYTHONPATH"].split(os.pathsep), [str(shim_dir), "inherited"])
            self.assertEqual(env["AGY_CODEX_SANDBOX_TEMP"], str(temp))
            self.assertEqual(shim.read_bytes(), (self.shim_dir / "sitecustomize.py").read_bytes())
            probe = subprocess.run(
                [sys.executable, "-B", "-c", "import os, sitecustomize; from pathlib import Path; "
                 "assert os.mkdir.__module__ == 'sitecustomize'; "
                 "root = Path(os.environ['AGY_CODEX_SANDBOX_TEMP']); "
                 "(root / 'path-child').mkdir(mode=0o700); "
                 "Accessor = type('Accessor', (), {'mkdir': os.mkdir}); "
                 "Accessor().mkdir(root / 'accessor-child', 0o777); "
                 "print(sitecustomize.__file__)"],
                cwd=state, env=child_env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(Path(probe.stdout.strip()), shim)

    @unittest.skipUnless(os.name == "nt", "Windows environment injection")
    def test_stale_shim_is_replaced_and_current_copy_is_reused(self):
        with TemporaryDirectory() as directory:
            state = Path(directory).resolve()
            shim = state / "win-sandbox-site" / "sitecustomize.py"
            shim.parent.mkdir()
            shim.write_bytes(b"# old shim\n")
            temp = state / "run-temp" / "test-run"
            with mock.patch.dict(os.environ, {"AGY_CODEX_STATE_DIR": str(state),
                                               "AGY_CODEX_DISABLE_TEMP_ACL_SHIM": "0"}):
                runtime.isolated_temp_env(temp, "workspace-write")
                self.assertEqual(shim.read_bytes(), (self.shim_dir / "sitecustomize.py").read_bytes())
                with mock.patch.object(runtime.os, "replace", wraps=runtime.os.replace) as replace:
                    runtime.isolated_temp_env(temp, "workspace-write")
                    replace.assert_not_called()
