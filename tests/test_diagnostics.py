"""Offline diagnostics. No Git repository, real Codex launcher or user state required."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "agy-codex" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import doctor
import runtime
from backends import codex_app_server as backend


class DoctorTests(unittest.TestCase):
    def patched(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agy-diag-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cwd = self.root / "work"
        self.home = self.root / "home"
        self.mutex = self.root / "mutex"
        state = self.root / "state"
        self.scratch = state / "run-temp"
        self.cwd.mkdir()
        self.home.mkdir()
        self.ws = SimpleNamespace(is_git=True, root_path=self.cwd, state_dir=state / "virtual")
        self.patched(mock.patch.dict(os.environ, {
            "CODEX_HOME": str(self.home), "AGY_CODEX_STATE_DIR": str(state),
            "AGY_CODEX_MUTEX_DIR": str(self.mutex), "AGY_FAKE_CONTROL_DIR": str(self.root / "control"),
        }))
        self.patched(mock.patch.object(tempfile, "tempdir", str(self.root)))
        self.patched(mock.patch.object(runtime, "_mutex_base", return_value=self.mutex))
        self.patched(mock.patch.object(runtime, "pid_alive", side_effect=lambda pid, **kw: pid == 111))
        self.find_workspace = self.patched(mock.patch.object(runtime, "resolve_workspace", return_value=self.ws))
        self.git = self.patched(mock.patch.object(runtime, "git", return_value=b""))
        self.which = self.patched(mock.patch.object(doctor.shutil, "which", side_effect={"git": "git-double"}.get))
        self.run = self.patched(mock.patch.object(subprocess, "run", side_effect=self.run_command))

    @staticmethod
    def run_command(argv, **kwargs):
        if argv == ["git-double", "--version"]:
            return subprocess.CompletedProcess(argv, 0, "git version test", "")
        if argv[0] in ("codex-double", sys.executable):
            return subprocess.CompletedProcess(argv, 0, "ChatGPT --json --output-last-message --output-schema", "")
        raise AssertionError(f"Unexpected subprocess {argv}")

    def diagnose(self, **kwargs):
        return doctor.doctor(self.cwd, ["codex-double"], **kwargs)

    def test_environment_and_git_no_state_created(self):
        with mock.patch.object(backend, "Client") as client:
            report = self.diagnose(require_git=True)
        client.assert_not_called()
        self.assertEqual(report["python_executable"], sys.executable)
        self.assertEqual(report["git_executable"], "git-double")
        self.assertTrue(report["git_version"].startswith("git version"))
        self.assertTrue(report["checks"]["git_repository"])
        self.assertTrue(report["clean_worktree"])
        self.assertTrue(report["static_checks_passed"], report)
        self.assertEqual(report["authentication"], "ChatGPT")
        self.assertEqual(report["live_exec"], "NOT_RUN")
        self.assertEqual(report["live_resume"], "NOT_RUN")
        self.assertFalse(self.ws.state_dir.exists())
        self.assertFalse(self.mutex.exists())
        self.assertEqual(list(self.cwd.iterdir()) + list(self.home.iterdir()), [])

    def test_git_optional_missing_or_non_repository(self):
        self.ws.is_git = False
        report = self.diagnose()
        self.assertTrue(report["static_checks_passed"])
        self.assertFalse(report["checks"]["git_repository"])
        self.assertTrue(report["checks"]["git_invocation"])
        self.assertEqual(report["state_directory"], str(self.ws.state_dir))
        self.assertFalse(self.diagnose(require_git=True)["static_checks_passed"])
        self.git.assert_not_called()
        self.find_workspace.reset_mock()
        self.which.side_effect = None
        self.which.return_value = None
        report = self.diagnose(require_git=True)
        self.assertFalse(report["checks"]["git_on_path"])
        self.assertFalse(report["checks"]["git_invocation"])
        self.assertFalse(report["static_checks_passed"])
        self.assertIn("not found on PATH", report["git_error"])
        self.assertIn("Not checked", report["git_repository_error"])
        self.assertTrue(self.diagnose()["static_checks_passed"])
        self.find_workspace.assert_not_called()

    def test_broken_git_not_used_for_repository_checks(self):
        for failure in (OSError("Executable could not start"), subprocess.TimeoutExpired(["git-double"], 10),
                        subprocess.CompletedProcess([], 1, "", "Executable failed")):
            with self.subTest(failure=failure):
                self.run.side_effect = [failure] + [self.run_command(["codex-double"])] * 4
                report = self.diagnose(require_git=True)
                self.assertTrue(report["checks"]["git_on_path"])
                self.assertFalse(report["checks"]["git_invocation"])
                self.assertFalse(report["static_checks_passed"])
                self.assertTrue(report["git_error"])
                self.assertIn("Not checked", report["git_repository_error"])
        self.find_workspace.assert_not_called()

    def test_native_launcher_metadata_and_windows_readiness(self):
        info = {"launcher": ["codex-double"], "path": "desktop.exe", "source": "WindowsApps",
                "diagnostic": "missing sibling codex-code-mode-host.exe"}
        with mock.patch.object(runtime, "resolve_codex_info", return_value=info), \
                mock.patch.object(backend, "probe_windows_sandbox_readiness", return_value="ready") as probe:
            report = doctor.doctor(self.cwd, check_windows_sandbox=True)
        self.assertEqual(report["codex_launcher_path"], info["path"])
        self.assertEqual(report["codex_launcher_source"], "WindowsApps")
        self.assertEqual(report["codex_companion_diagnostic"], info["diagnostic"])
        if os.name == "nt":
            probe.assert_called_once_with(self.cwd, info["launcher"])
            self.assertEqual(report["windows_sandbox_readiness"], "ready")
        else:
            probe.assert_not_called()

    def test_unavailable_launcher_does_not_attempt_native_probe(self):
        with mock.patch.object(runtime, "resolve_codex_info", side_effect=runtime.WorkflowError("no launcher")), \
                mock.patch.object(backend, "Client") as client:
            report = doctor.doctor(self.cwd, sandbox=True)
        client.assert_not_called()
        self.assertFalse(report["static_checks_passed"])
        self.assertEqual(report["codex_error"], "no launcher")
        self.assertIn("command/exec", report["sandbox_probe"]["unknown"])

    def make_temp(self, name="abcde01234", *, old=True, owner=None):
        path = self.scratch / name
        path.mkdir(parents=True)
        (path / "file").write_bytes(b"123")
        if owner is not None:
            (path / ".owner.json").write_text(json.dumps(owner), encoding="utf-8")
        if old:
            stamp = time.time() - 48 * 3600
            for entry in [*path.iterdir(), path]:
                os.utime(entry, (stamp, stamp))
        return path

    def lease(self, pid=222, run_id="RUN-test", host=None):
        return {"pid": pid, "host": host or socket.gethostname(), "run_id": run_id}

    def test_read_only_inventory_distinguishes_anchor_and_leases(self):
        path = self.make_temp()
        anchor = self.mutex / "locks" / "ws.lock"
        anchor.parent.mkdir(parents=True)
        anchor.write_bytes(b"1")
        registry = self.mutex / "active-writers.json"
        registry.write_text(json.dumps({"a": self.lease(111), "b": self.lease(),
                                        "c": self.lease(host="another-host")}), encoding="utf-8")
        before = registry.read_bytes()
        report = self.diagnose()
        self.assertEqual(report["run_temp"]["directories"], 1)
        self.assertEqual(report["run_temp"]["files"], 1)
        self.assertEqual(report["run_temp"]["bytes"], 3)
        self.assertEqual(report["locks"]["persistent_anchors"], 1)
        for key in ("active_leases", "inactive_leases", "unknown_leases"):
            self.assertEqual(report["locks"][key], 1)
        self.assertEqual((path / "file").read_bytes(), b"123")
        self.diagnose(clean_temp=True)
        self.assertEqual(anchor.read_bytes(), b"1")
        self.assertEqual(registry.read_bytes(), before)
        self.assertTrue(path.exists())

    def test_clean_only_old_inactive_local_owned_temp(self):
        inactive = self.make_temp(owner=self.lease())
        keep = [self.make_temp("0000000001", owner=self.lease(111)),
                self.make_temp("0000000002", owner=self.lease(host="another-host")),
                self.make_temp("0000000003", owner=self.lease(), old=False),
                self.make_temp("0000000004", owner=self.lease(0)),
                self.make_temp("0000000005", owner=self.lease(run_id="RUN-live")),
                self.make_temp("unrelated", owner=self.lease()),
                self.make_temp("0000000007")]
        self.mutex.mkdir()
        registry = self.mutex / "active-writers.json"
        registry.write_text("{", encoding="utf-8")
        report = self.diagnose(clean_temp=True)
        self.assertIn("error", report["locks"])
        self.assertTrue(inactive.exists())
        registry.write_text(json.dumps({"a": self.lease(111, "RUN-live")}), encoding="utf-8")
        report = self.diagnose(clean_temp=True)
        self.assertEqual(report["run_temp"]["cleaned"], 1)
        self.assertFalse(inactive.exists())
        self.assertTrue(all(p.exists() for p in keep))

    def test_old_run_ids_require_terminal_local_run_and_no_live_child(self):
        paths = []
        for i, changes in enumerate(({}, {"turn_pending": True}, {"status": "running"}, {"last_child_pid": 111},
                                     {"host": "another-host"}, {"isolated_temp": False}, {"last_child_pid": None})):
            run_id = f"RUN-20250101-010101-{i:06x}"
            paths.append(self.make_temp(run_id))
            record = {"run_id": run_id, "host": socket.gethostname(), "isolated_temp": True,
                      "last_child_pid": 222, "status": "completed", **changes}
            runtime.atomic_json(self.ws.state_dir / "runs" / run_id / "run.json", record)
        report = self.diagnose(clean_temp=True)
        self.assertEqual(report["run_temp"]["cleaned"], 1)
        self.assertFalse(paths[0].exists())
        self.assertTrue(all(p.exists() for p in paths[1:]))

    def test_partial_cleanup_removed_owner_marker_uses_exact_residual_record(self):
        paths = []
        for i, changes in enumerate(({}, {"owner_pid": 111}, {"child_pid": 111}, {"cleanup_status": "pending"})):
            path = self.make_temp(f"{i:010x}")
            paths.append(path)
            run_id = f"RUN-residue-{i}"
            record = {"run_id": run_id, "owner_pid": 222, "host": socket.gethostname(), "isolated_temp": True,
                      "status": "failed", "temp_dir": str(path), "cleanup_status": "residual", **changes}
            runtime.atomic_json(self.ws.state_dir / "runs" / run_id / "run.json", record)
        report = self.diagnose(clean_temp=True)
        self.assertEqual(report["run_temp"]["cleaned"], 1)
        self.assertFalse(paths[0].exists())
        self.assertTrue(all(p.exists() for p in paths[1:]))

    def test_link_or_reparse_point_never_targeted(self):
        path = self.make_temp(owner=self.lease())
        with mock.patch.object(doctor, "_is_link", return_value=True), \
                mock.patch.object(doctor.platform, "_rmtree_force") as remove:
            report = self.diagnose(clean_temp=True)
        self.assertIn("error", report["run_temp"])
        remove.assert_not_called()
        self.assertTrue(path.exists())
        self.assertTrue(doctor._is_link(SimpleNamespace(st_mode=0o040755, st_file_attributes=1024)))

    def test_cleanup_failure_reports_remaining_files(self):
        path = self.make_temp(owner=self.lease())
        failure = {"cleanup_status": "residual", "residual_count": 2, "first_error_type": "PermissionError"}
        with mock.patch.object(doctor.platform, "_rmtree_force", return_value=failure) as remove:
            report = self.diagnose(clean_temp=True)
        remove.assert_called_once_with(path)
        self.assertFalse(report["checks"]["clean_temp"])
        entry = report["run_temp"]["entries"][0]
        self.assertEqual(entry["residual_count"], 2)
        self.assertEqual(entry["first_error_type"], "PermissionError")

    def test_nested_long_temp_measured_before_cleanup(self):
        path = self.make_temp(owner=self.lease())
        nested = path
        while len(str(nested)) < 270:
            nested /= "nested-0123456789"
        target = Path(doctor.platform._long_path(nested / "test.bin"))
        target.parent.mkdir(parents=True)
        target.write_bytes(b"payload")
        self.assertEqual(self.diagnose()["run_temp"]["files"], 3)
        with mock.patch.object(doctor.time, "time", return_value=time.time() + 48 * 3600):
            report = self.diagnose(clean_temp=True)
        self.assertEqual(report["run_temp"]["cleaned"], 1)
        self.assertFalse(path.exists())

    def test_custom_mutex_inside_candidate_is_protected(self):
        path = self.make_temp(owner=self.lease())
        anchor = path / "mutex" / "locks" / "ws.lock"
        anchor.parent.mkdir(parents=True)
        anchor.write_bytes(b"1")
        with mock.patch.object(runtime, "_mutex_base", return_value=path / "mutex"), \
                mock.patch.object(doctor.time, "time", return_value=time.time() + 48 * 3600):
            report = self.diagnose(clean_temp=True)
        self.assertEqual(report["run_temp"]["entries"][0]["skipped"], "mutex_directory")
        self.assertEqual(anchor.read_bytes(), b"1")

    def test_windows_sandbox_resolves_console_launchers_without_a_shell(self):
        node = self.root / "node.exe"
        cli = self.root / "node_modules" / "npm" / "bin" / "npm-cli.js"
        cli.parent.mkdir(parents=True)
        cli.write_bytes(b"")
        self.which.side_effect = {"node": str(node), "npm": str(self.root / "npm.cmd"),
                                  "ngspice_con": "ngspice_con.exe"}.get
        with mock.patch.object(doctor.platform, "_is_windows", return_value=True):
            self.assertEqual(doctor._probe_command("npm", ["npm", "--version"]),
                             [str(node), str(cli), "--version"])
            self.assertEqual(doctor._probe_command("ngspice", ["ngspice", "--version"]),
                             ["ngspice_con.exe", "--version"])

    def test_sandbox_profiles_policy_and_partial_failures(self):
        policy = {"type": "workspaceWrite", "networkAccess": True}
        success = {"exitCode": 0, "stdout": "version\n", "stderr": ""}
        failure = {"exitCode": 1, "stdout": "", "stderr": "unavailable"}
        with mock.patch.object(backend, "Client") as client:
            execute = client.return_value.__enter__.return_value.call
            execute.side_effect = [success, failure, TimeoutError(), {}, success, success, success]
            report = self.diagnose(sandbox=True, profile="python, node,rust,hardware,python",
                                   sandbox_mode="workspace-write", network="enabled")
        self.assertEqual(execute.call_count, 7)
        for call in execute.call_args_list:
            self.assertEqual(call.args[0], "command/exec")
            params = call.args[1]
            self.assertEqual(params["cwd"], str(self.cwd))
            self.assertEqual(params["sandboxPolicy"], policy)
            self.assertEqual(params["timeoutMs"], 15000)
            self.assertIsInstance(params["command"], list)
        probe = report["sandbox_probe"]
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["declared"]["network"], "enabled")
        self.assertIn("network", probe["unknown"])
        self.assertEqual(probe["observed"]["pip"]["exitCode"], 1)
        self.assertEqual(probe["observed"]["ngspice"]["stdout"], "version")
        self.assertIn("node", probe["unknown"])
        self.assertIn("npm", probe["unknown"])
        self.assertFalse(Path(client.call_args.args[2]).exists())

    def test_network_inherit_does_not_claim_measured_access(self):
        with mock.patch.object(backend, "Client") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.call.return_value = {"exitCode": 0, "stdout": "ok", "stderr": ""}
            report = self.diagnose(sandbox=True, network="inherit")
        self.assertTrue(report["sandbox_probe"]["ok"])
        self.assertIn("network", report["sandbox_probe"]["unknown"])
        for call in rpc.call.call_args_list:
            self.assertEqual(call.args[1]["sandboxPolicy"], {"type": "readOnly"})

    def test_unsupported_command_exec_is_unknown_without_fallback(self):
        with mock.patch.object(backend, "Client") as client:
            rpc = client.return_value.__enter__.return_value
            rpc.call.side_effect = backend.RpcError("command/exec", {"code": -32601, "message": "unsupported"})
            report = self.diagnose(sandbox=True, profile="hardware")
        self.assertEqual(rpc.call.call_count, 1)
        self.assertEqual(rpc.call.call_args.args[0], "command/exec")
        self.assertEqual(rpc.call.call_args.args[1]["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
        self.assertFalse(report["checks"]["sandbox_probe"])
        self.assertIn("unsupported", report["sandbox_probe"]["unknown"]["ngspice"])
        self.assertEqual(report["sandbox_probe"]["observed"], {})

    def test_invalid_sandbox_profile_rejected_before_launch(self):
        with self.assertRaises(runtime.WorkflowError):
            self.diagnose(sandbox=True, profile="python,other")
        self.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
