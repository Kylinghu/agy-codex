"""Offline tests for durable metadata, the exec wire protocol and child ownership."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest import mock

from support import FAKE_EXEC, OfflineCase, SCRIPTS
import common
from platform_windows import gated_command
import runtime


class MetadataTests(OfflineCase):
    def test_windows_metadata_read_retries_transient_permission_error(self):
        path = self.global_cfg
        path.write_text('{"value": "中文"}', encoding="utf-8-sig")
        self.assertEqual(common.read_json(path), {"value": "中文"})
        with mock.patch.object(common.sys, "platform", "win32"), \
                mock.patch.object(common.time, "sleep") as sleep, \
                mock.patch.object(Path, "read_text", side_effect=[
                    PermissionError(13, "sharing violation"), '{"value": 1}']) as read:
            self.assertEqual(common.read_json(path), {"value": 1})
        self.assertEqual(read.call_count, 2)
        sleep.assert_called_once_with(0.01)

    def test_windows_metadata_replace_retries_without_losing_atomicity(self):
        path = self.global_cfg
        common.atomic_json(path, {"value": "old"})
        original_replace = os.replace
        attempts = []

        def replace(source, destination):
            attempts.append(source)
            self.assertEqual(Path(source).parent, path.parent)
            self.assertEqual(common.read_json(destination), {"value": "old"})
            self.assertEqual(common.read_json(source), {"value": "new"})
            if len(attempts) == 1:
                raise PermissionError(13, "sharing violation")
            return original_replace(source, destination)

        with mock.patch.object(common.sys, "platform", "win32"), \
                mock.patch.object(common.time, "sleep") as sleep, \
                mock.patch.object(common.os, "replace", side_effect=replace):
            common.atomic_json(path, {"value": "new"})
        self.assertEqual(attempts, [attempts[0]] * 2)
        self.assertEqual(common.read_json(path), {"value": "new"})
        sleep.assert_called_once_with(0.01)
        self.assertFalse(Path(attempts[0]).exists())

    def test_windows_metadata_permanent_failure_is_bounded_and_preserves_old_file(self):
        path = self.global_cfg
        common.atomic_json(path, {"value": "old"})
        with mock.patch.object(common.sys, "platform", "win32"), \
                mock.patch.object(common.time, "sleep") as sleep, \
                mock.patch.object(common.os, "replace", side_effect=PermissionError(13, "denied")) as replace:
            with self.assertRaises(PermissionError):
                common.atomic_json(path, {"value": "new"})
        self.assertEqual(replace.call_count, 6)
        self.assertEqual(sleep.call_count, 5)
        self.assertEqual(common.read_json(path), {"value": "old"})
        self.assertEqual(list(path.parent.glob(path.name + ".*")), [])

    def test_metadata_read_does_not_retry_parse_missing_or_posix_permission_errors(self):
        path = self.global_cfg
        unrelated = PermissionError("unrelated")
        unrelated.winerror = 87
        for platform, error in (("win32", unrelated), ("win32", FileNotFoundError(2, "missing")),
                                ("linux", PermissionError(13, "denied"))):
            with self.subTest(platform=platform, error=error), \
                    mock.patch.object(common.sys, "platform", platform), \
                    mock.patch.object(common.time, "sleep") as sleep, \
                    mock.patch.object(Path, "read_text", side_effect=error) as read:
                with self.assertRaises(type(error)):
                    common.read_json(path)
                self.assertEqual(read.call_count, 1)
                sleep.assert_not_called()
        with mock.patch.object(common.sys, "platform", "win32"), \
                mock.patch.object(common.time, "sleep") as sleep, \
                mock.patch.object(Path, "read_text", return_value="{invalid") as read:
            with self.assertRaises(json.JSONDecodeError):
                common.read_json(path)
            self.assertEqual(read.call_count, 1)
            sleep.assert_not_called()


class ExecTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.ws = runtime.resolve_workspace(self.make_nongit())
        self.ledger = self.fake_ctrl_dir / "fake-codex-calls.jsonl"

    def exec_mode(self, **data):
        common.atomic_json(self.fake_ctrl_dir / "fake-codex-control.json", data)

    def execute(self, prompt="Check the fixture.", **kwargs):
        return runtime.execute_run(self.ws, prompt, backend_override="exec",
                                   codex_cmd=[sys.executable, str(FAKE_EXEC)], **kwargs)

    def test_stdin_utf8_metacharacters_and_invocation_parameters(self):
        prompt = '保持中文和换行\nquote " backtick ` dollar $(echo INJECTION) & semicolon ;'
        images = [self.tmp / "截图 1.png", self.tmp / "second.jpg"]
        for image in images:
            image.write_bytes(b"fixture")
        config_path = self.codex_home / "config.toml"
        config_path.write_bytes(b'model = "unchanged"\n')
        settings = {"model": "fixture/one", "model_provider": "fixture", "reasoning_effort": "high"}
        schema = {"type": "object", "properties": {"summary": {"type": "string"}}}
        with mock.patch.dict(os.environ, {"PYTHONIOENCODING": "cp1252"}):
            state, summary = self.execute(prompt, codex=settings, profile="quick-fix", network="enabled",
                                          images=images, output_schema=schema)
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(state["backend"], "exec")
        self.assertEqual(summary["usage"], {"input_tokens": 12, "output_tokens": 8})
        self.assertEqual(summary["swarm"]["commands_completed"], 1)
        self.assertEqual(summary["delivery_files"], ["value.py"])
        self.assertEqual(summary["effort_confirmation"], "accepted_not_reported")
        self.assertIsNone(summary["reported_turn_effort"])
        call = json.loads(self.ledger.read_text(encoding="utf-8"))
        argv = call["argv"]
        self.assertEqual(call["prompt"], prompt)
        self.assertNotIn(prompt, argv)
        self.assertEqual(argv[-1], "-")
        self.assertIn("--skip-git-repo-check", argv)
        self.assertEqual(argv[argv.index("-m") + 1], settings["model"])
        self.assertIn('model_provider="fixture"', argv)
        self.assertIn('model_reasoning_effort="high"', argv)
        self.assertIn("sandbox_workspace_write.network_access=true", argv)
        self.assertIn("agents.max_concurrent_threads_per_session=2", argv)
        self.assertIn('agents.default_subagent_reasoning_effort="medium"', argv)
        self.assertEqual([argv[i + 1] for i, flag in enumerate(argv) if flag == "--image"], list(map(str, images)))
        self.assertEqual(common.read_json(argv[argv.index("--output-schema") + 1]), schema)
        self.assertIn("summary", common.read_json(state["result_path"]))
        self.assertEqual(config_path.read_bytes(), b'model = "unchanged"\n')

    def test_read_only_resume_inherits_effective_route_and_accepts_image_only(self):
        settings = {"model": "fixture/one", "model_provider": "fixture", "reasoning_effort": "persistent"}
        first, _ = self.execute(codex=settings, profile="audit", network="inherit")
        self.assertEqual(first["status"], "completed", first)
        self.configure(codex={"model": "different", "reasoning_effort": "low"})
        image = self.ws.root_path / "续跑.png"
        image.write_bytes(b"fixture")
        second, _ = self.execute("", resume=first["run_id"], images=[image.name])
        self.assertEqual(second["status"], "completed", second)
        self.assertEqual(second["thread_id"], first["thread_id"])
        self.assertEqual(second["continued_from"], first["run_id"])
        self.assertEqual(second["codex_requested"], settings)
        self.assertEqual(second["timeout_seconds"], 7200)
        self.assertEqual(second["sandbox"], "read-only")
        self.assertEqual(second["network"], "inherit")
        self.assertEqual(second["delivery_files"], [])
        self.assertFalse((self.ws.root_path / "value.py").exists())
        self.assertEqual(second["provenance"], dict(
            dict.fromkeys(("model", "effort", "sandbox", "network", "timeout"), "inherited"),
            max_subagents="native", subagent_effort="native"))
        original, resumed = map(json.loads, self.ledger.read_text(encoding="utf-8").splitlines())
        self.assertEqual(resumed["requested_session"], original["returned_session"])
        self.assertEqual(resumed["argv"][2:6], ["-s", "read-only", "exec", "resume"])
        self.assertEqual(resumed["argv"][-2], first["thread_id"])
        self.assertIn(str(image), resumed["argv"])
        self.assertNotIn("network_access", " ".join(resumed["argv"]))

    def test_git_dirty_baseline_deletion_and_temporary_noise(self):
        self.ws = runtime.resolve_workspace(self.make_git_repo())
        dirty = self.ws.root_path / "local.txt"
        dirty.write_bytes(b"pre-existing")
        self.exec_mode(files={"value.py": None, "src/new.py": "new", ".tmp/log.txt": "noise",
                              "local.txt": "pre-existing"})
        state, _ = self.execute()
        self.assertEqual(state["status"], "completed", state)
        argv = json.loads(self.ledger.read_text(encoding="utf-8"))["argv"]
        self.assertNotIn("--skip-git-repo-check", argv)
        self.assertIn("sandbox_workspace_write.network_access=false", argv)
        self.assertEqual(state["preexisting_dirty_files"], ["local.txt"])
        self.assertEqual(dirty.read_bytes(), b"pre-existing")
        saved = common.read_json(Path(state["artifact_dir"]) / "summary.json")
        self.assertEqual(saved["observed_files"], [".tmp/log.txt", "local.txt", "src/new.py", "value.py"])
        self.assertEqual(saved["workspace_delta_files"], [".tmp/log.txt", "src/new.py", "value.py"])
        self.assertEqual(saved["delivery_files"], ["src/new.py", "value.py"])
        self.assertEqual(common.read_json(state["checkpoint_path"])["delivery_files"], saved["delivery_files"])

    def test_invalid_settings_and_paths_fail_before_worker_start(self):
        for kwargs in ({"codex": {"reasoning_effort": "high\nother=true"}},
                       {"codex": {"model": "--bogus"}}, {"run_id": "../escape"},
                       {"images": ["missing.png"]}, {"objective": "../outside"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(common.WorkflowError):
                self.execute(**kwargs)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(runtime.list_runs(self.ws), [])

    def test_zero_exit_requires_valid_stream_session_completion_and_final_answer(self):
        for mode in ("missing-completed", "malformed", "missing-thread", "missing-answer"):
            with self.subTest(mode=mode):
                self.exec_mode(mode=mode)
                state, summary = self.execute(profile="audit")
                self.assertEqual(summary["exit_code"], 0)
                self.assertEqual(state["status"], "failed")
                self.assertFalse(summary["completed"])
                self.assertEqual(state["result_kind"], "none")
                self.assertEqual(common.read_json(state["checkpoint_path"])["status"], "failed")
                if mode == "malformed":
                    self.assertEqual(summary["invalid_lines"], 1)
                if mode == "missing-answer":
                    self.assertEqual(state["failure_reason"], "missing_final_answer")

    def test_mismatched_or_missing_resume_identity_keeps_original_binding(self):
        first, _ = self.execute(profile="audit")
        self.assertEqual(first["status"], "completed", first)
        for mode in ("missing-thread", "mismatch-resume"):
            with self.subTest(mode=mode):
                self.exec_mode(mode=mode)
                state, summary = self.execute(resume=first["run_id"])
                self.assertEqual(state["status"], "failed")
                self.assertEqual(state["thread_id"], first["thread_id"])
                self.assertEqual(runtime.latest_run(self.ws)["thread_id"], first["thread_id"])
                self.assertEqual(summary["session_id"], first["thread_id"])
                wire = Path(state["artifact_dir"]) / "codex.jsonl"
                events = [json.loads(line) for line in wire.read_bytes().splitlines()]
                reported = [e["thread_id"] for e in events if e["type"] == "thread.started"]
                if mode == "missing-thread":
                    self.assertEqual(reported, [])
                else:
                    self.assertEqual(len(reported), 1)
                    self.assertNotEqual(reported[0], first["thread_id"])
                    self.assertIn("different Session ID", summary["runtime_error"])

    def test_failure_publishing_started_pid_stops_child_and_releases_lease(self):
        seen = []
        save = runtime.save_run

        def fail_once(ws, state, event=None, **kwargs):
            if event == "process_started":
                seen.append(state["child_pid"])
                raise OSError("Injected PID publication failure")
            save(ws, state, event, **kwargs)

        with mock.patch.object(runtime, "save_run", side_effect=fail_once):
            state, summary = self.execute()
        self.assertEqual(state["status"], "failed")
        self.assertIn("Injected PID", summary["runtime_error"])
        self.assertEqual(seen, [state["last_child_pid"]])
        self.assertIsInstance(seen[0], int)
        self.assertFalse(runtime.pid_alive(seen[0]))
        self.assertIsNone(runtime.latest_run(self.ws)["child_pid"])
        self.assertFalse(self.ledger.exists())
        self.assertTrue(runtime._lock_is_free(self.ws.lock_path))

    def test_precancelled_run_writes_checkpoint_without_launch(self):
        cancel = threading.Event()
        cancel.set()
        state, _ = self.execute(cancel=cancel, isolate_temp=True)
        self.assertEqual(state["status"], "interrupted")
        self.assertEqual(state["cleanup_status"], "cleaned")
        self.assertFalse(Path(state["temp_dir"]).exists())
        self.assertFalse(self.ledger.exists())
        checkpoint = common.read_json(state["checkpoint_path"])
        self.assertEqual(checkpoint["status"], "interrupted")
        self.assertEqual(checkpoint["workspace_delta_files"], [])
        self.assertEqual(checkpoint["unresolved_commands"], [])


class ChildProcessTests(OfflineCase):
    def test_launch_gate_preserves_exact_prompt_bytes_and_denies_bad_release(self):
        marker = self.tmp / "gate-started"
        code = ("import sys; from pathlib import Path; Path(sys.argv[1]).touch(); "
                "sys.stdout.buffer.write(sys.stdin.buffer.read())")
        child = [sys.executable, "-B", "-c", code, str(marker)]
        gate = gated_command(child)
        payload = ('Unicode 中文, quotes " ` $() &\r\n').encode("utf-8") * 300
        for release in (b"", b"0", b"1"):
            with self.subTest(release=release):
                result = subprocess.run(gate, cwd=self.tmp, input=release + payload if release else b"",
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0 if release == b"1" else 125, result.stderr)
                self.assertEqual(marker.exists(), release == b"1")
                self.assertEqual(result.stdout, payload if release == b"1" else b"")

    def test_normal_leader_exit_also_reaps_descendant_ignoring_sigterm(self):
        # An OS lock proves the child exited even on POSIX systems that retain zombies.
        lock = self.tmp / "descendant.lock"
        child = (
            "import signal, sys, time\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from platform_windows import worktree_lock\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "with worktree_lock(sys.argv[2]):\n"
            "    print('ready', flush=True)\n"
            "    time.sleep(5)\n"
        )
        leader = (
            "import subprocess, sys\n"
            "p = subprocess.Popen([sys.executable, '-B', '-c', *sys.argv[1:]], stdout=subprocess.PIPE)\n"
            "print(p.stdout.readline().decode().strip(), flush=True)\n"
        )
        out, err = self.tmp / "out", self.tmp / "err"
        rc = runtime.run_process(self.tmp, [sys.executable, "-B", "-c", leader, child, str(SCRIPTS), str(lock)],
                                 None, out, err, timeout=10)
        self.assertEqual(rc, 0, err.read_bytes())
        self.assertEqual(out.read_bytes().strip(), b"ready", err.read_bytes())
        self.assertTrue(lock.is_file())
        with runtime.worktree_lock(lock, wait_seconds=1):
            pass

    def test_separate_process_cannot_launch_an_overlapping_writer(self):
        ws = runtime.resolve_workspace(self.make_nongit())
        code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import runtime\n"
            "try:\n"
            "    runtime.execute_run(runtime.resolve_workspace(), 'second', backend_override='exec',\n"
            "                        codex_cmd=[sys.executable, sys.argv[2]])\n"
            "except runtime.WorkflowError as exc:\n"
            "    sys.stdout.buffer.write(str(exc).encode('utf-8'))\n"
        )
        with runtime.acquire_writer_lease(ws, "first"):
            result = subprocess.run([sys.executable, "-B", "-c", code, str(SCRIPTS), str(FAKE_EXEC)],
                                    cwd=ws.root_path, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"active writer", result.stdout)
        self.assertFalse((self.fake_ctrl_dir / "fake-codex-calls.jsonl").exists())
        self.assertEqual(runtime.list_runs(ws), [])


if __name__ == "__main__":
    unittest.main()
