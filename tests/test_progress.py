"""Host progress, exec compatibility and durable activity summaries."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/agy-codex/scripts"
sys.path.insert(0, str(SCRIPTS))
import progress


class ProgressTests(unittest.TestCase):
    def test_windows_wrappers_expose_tool_only(self):
        cases = {
            r'''"C:\Program Files\PowerShell\7\pwsh.exe" -NoProfile -Command "& 'C:\private\py.exe' -m pytest -k SECRET"''': "py -m pytest",
            'powershell.exe -Command "Set-Location C:\\private; cargo test --token SECRET"': "cargo test",
            'cmd.exe /d /s /c "cd private && npx vitest run SECRET"': "vitest",
            'cmd /c "git -C private status"': "git",
            'pwsh -c "[Console]::OutputEncoding=[Text.Encoding]::UTF8; rg SECRET"': "rg",
            'pwsh.exe -Command "Get-Process python,python3 | Select-Object Id"': "Get-Process",
            'pwsh -Command "node private/vitest.mjs SECRET"': "node vitest.mjs",
            'powershell -Command "py private/script.py SECRET"': "py script.py",
            'pwsh -Command "echo py SECRET.py"': "echo",
            'cmd /c "python -c SECRET.py"': "python",
            r'C:\Program Files\PowerShell\7\pwsh.exe -Command "pytest SECRET"': "pytest",
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(progress._summary(command), expected)

    def test_spawn_labels_and_actual_efforts_are_scoped_to_receivers(self):
        a = progress.Activity(primary_thread_id="root")
        for i, prompt in enumerate(("UI · 负责 SECRET", "你是 Brain 子代理，SECRET", "Runtime: SECRET",
                                    "Docs 负责 SECRET", "SECRET=private", "never publish")):
            item = dict(type="collabAgentToolCall", tool="spawnAgent", id=str(i), prompt=prompt,
                        receiverThreadIds=[str(i)], reasoningEffort="medium" if i else "high")
            for method in ("item/started", "item/completed"):
                a.feed(dict(method=method, params={"item": item}))
        a.feed(dict(method="item/completed", params={"item": dict(item, id="bad", status="failed",
                                                                   receiverThreadIds=[])}))
        state = a.snapshot()
        self.assertEqual(state["spawn_efforts"], {"medium": 5, "high": 1})
        self.assertEqual([r.get("role") for r in state["agents"]], ["UI", "Brain", "Runtime", "Docs", None, None, None])
        self.assertNotIn("SECRET", json.dumps(state))
        self.assertNotIn("never publish", json.dumps(state))

    def test_terminal_stage_and_thread_local_history(self):
        for status in ("interrupted", "completed", "failed", "unknown"):
            a = progress.Activity(primary_thread_id="root")
            a.feed(dict(kind="stage", stage="waiting_host_action"))
            for i, (tid, code) in enumerate((("child", 1), ("root", 1), ("child", 0),
                                              ("root", 0), ("root", 1), ("child", 0))):
                a.feed(dict(kind="command", command="pytest", completed=True, exit_code=code,
                            thread_id=tid, emittedAtMs=1700000000000 + i * 1000))
            a.feed(dict(kind="command", command="git", thread_id="child"))
            s = a.finish(status)
            self.assertEqual((s["stage"], s["agents_active"], len(s["unresolved_commands"])), (status, 0, 1))
            child, = s["agents"]
            self.assertEqual(child["status"], "interrupted" if status == "interrupted" else "unknown")
            self.assertEqual((child["last_failure_at"], child["successes_since_failure"]), (1700000000, 2))
            self.assertEqual(s["primary_thread"]["successes_since_failure"], 0)

    def test_stage_output_and_live_heartbeat_use_the_same_projection(self):
        stream = io.StringIO()
        with tempfile.TemporaryDirectory() as root, mock.patch.object(progress.time, "monotonic") as clock:
            path = Path(root) / "progress.json"
            clock.return_value = 10
            activity = progress.Activity(path, "RUN-A", stream=stream, timeout=30)
            activity.feed({"kind": "stage", "stage": "worker"})
            activity.feed({"kind": "command", "command": "pytest -q"})
            activity.feed({"kind": "files", "paths": ["a", "b", "a"]})
            clock.return_value = 24
            activity.feed({"kind": "heartbeat", "last_snapshot_at": "snapshot-a", "timeout_seconds": 45})
            live = json.loads(path.read_bytes())
            self.assertTrue(live["running"])
            self.assertEqual(live["remaining_seconds"], 31)
            self.assertEqual(live["active_commands"][0]["duration_ms"], 14_000)
            self.assertEqual(live["last_snapshot_at"], "snapshot-a")
            self.assertEqual(live["recent_files"], ["b", "a"])
            self.assertEqual(len(stream.getvalue().splitlines()), 1)
            activity.feed({"kind": "stage", "stage": "wrapping_up"})
            activity.feed({"kind": "command", "completed": True, "command": "pytest -q"})
            activity.finish("completed")
            saved = json.loads(path.read_bytes())
            self.assertEqual(saved["commands_completed"], 1)
            self.assertEqual(saved["observed_files"], ["a", "b"])
            self.assertFalse(saved["running"])
            lines = stream.getvalue().splitlines()
            self.assertEqual(len(lines), 3)
            for label, line in zip(("worker", "wrapping_up", "completed"), lines):
                self.assertIn(f"[agy-codex RUN-A] {label}", line)

    def test_quiet_persists_and_invalid_mode_fails_before_writing(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "progress.json"
            with self.assertRaisesRegex(progress.WorkflowError, "progress"):
                progress.Activity(path, mode="verbose")
            self.assertFalse(path.exists())
            stream = io.StringIO()
            activity = progress.Activity(path, mode="quiet", stream=stream)
            activity.feed({"kind": "stage", "stage": "waiting_host_action"})
            activity.finish("interrupted")
            saved = json.loads(path.read_bytes())
            self.assertEqual(saved["result_status"], "interrupted")
            self.assertEqual(stream.getvalue(), "")

    def test_detailed_coalesces_bursts_without_printing_model_or_command_output(self):
        stream = io.StringIO()
        with mock.patch.object(progress.time, "monotonic") as clock:
            clock.return_value = 1
            a = progress.Activity(stream=stream, mode="detailed", timeout=20)
            a.feed({"kind": "stage", "stage": "worker"})
            a.feed({"kind": "quota", "quota": {"primary_used_percent": 86}})
            a.feed({"kind": "context", "context": {"estimated_utilization": 0.765}})
            for i in range(100):
                a.feed({"kind": "command", "completed": True, "command": f"echo SECRET_{i}",
                        "aggregated_output": "DO_NOT_PRINT"})
                a.feed({"type": "item.completed", "item": {"type": "agent_message", "text": "PRIVATE"}})
            self.assertEqual(len(stream.getvalue().splitlines()), 1)
            clock.return_value = 6
            a.feed({"kind": "heartbeat"})
            a.finish("completed")
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("cmds=100/100", lines[1])
        self.assertIn("remaining=15s", lines[1])
        self.assertIn("ctx=76%", lines[1])
        self.assertIn("quota=86%", lines[1])
        for secret in ("SECRET", "DO_NOT_PRINT", "PRIVATE"):
            self.assertNotIn(secret, stream.getvalue() + json.dumps(a.snapshot()))

    def test_exec_events_and_final_freeze(self):
        a = progress.Activity()
        a.feed({"type": "thread.started", "thread_id": "primary"})
        command = {"type": "command_execution", "id": "i", "command": "python -m unittest"}
        a.feed({"type": "item.started", "item": command})
        a.feed({"type": "item.completed", "item": dict(command, exit_code=1, aggregated_output="failed")})
        a.feed({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "a"}]}})
        a.feed({"type": "turn.completed"})
        self.assertTrue(a.snapshot()["running"])
        state = a.finish("failed")
        self.assertEqual(state["primary_thread"]["thread_id"], "primary")
        self.assertEqual(state["commands_total"], 1)
        self.assertEqual(state["last_failed_command"]["command"], "python -m unittest")
        self.assertEqual(state["last_failed_command"]["output_tail"], "failed")
        self.assertEqual(state["observed_files"], ["a"])
        a.feed({"kind": "files", "paths": ["late"]})
        a.finish("completed")
        self.assertEqual(a.snapshot()["result_status"], "failed")
        self.assertEqual(a.snapshot()["observed_files"], ["a"])

    def test_summary_omits_arguments_and_keeps_the_script_after_a_long_wrapper(self):
        a = progress.Activity()
        for cmd in ('"C:\\Program Files\\PowerShell\\pwsh.exe" -Command "$env:KEY=SECRET; '
                    + " " * 300 + 'python -B scripts/verify_csc_flow.py --token SECRET"',
                    "curl https://host/path/SECRET", "curl -H 'Authorization: Bearer SECRET'",
                    "TOKEN=SECRET runner", "python -c 'print(\"SECRET\")'"):
            a.feed({"kind": "command", "command": cmd})
        state = a.snapshot()
        self.assertNotIn("SECRET", json.dumps(state))
        self.assertEqual(state["active_commands"][0]["command"], "python verify_csc_flow.py")

    def test_broken_stderr_does_not_lose_activity(self):
        stream = mock.Mock()
        stream.write.side_effect = BrokenPipeError()
        a = progress.Activity(stream=stream)
        a.feed({"kind": "command", "completed": True})
        self.assertEqual(a.finish("completed")["commands_completed"], 1)


if __name__ == "__main__":
    unittest.main()
