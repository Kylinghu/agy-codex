"""Focused checks using fresh, uncommitted fixtures and isolated host state."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "agy-codex" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from common import Interrupted, WorkflowError, atomic_json, read_json
import platform_windows as platform
import workspace


class IsolatedTest(unittest.TestCase):
    def test_hidden_subprocess_flags_and_git_propagation(self):
        with mock.patch.object(platform, "_is_windows", return_value=False):
            self.assertEqual(platform.hidden_subprocess_kwargs(), {})
        with (mock.patch.object(platform, "_is_windows", return_value=True),
              mock.patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True),
              mock.patch.object(subprocess, "run") as launch):
            launch.return_value.returncode = 0
            workspace.git(self.project, "--version")
            self.assertEqual(launch.call_args.kwargs["creationflags"], 0x08000000)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.mutex = self.root / "mutex"
        self.state = self.root / "state"
        self.project = self.root / "project"
        self.project.mkdir()
        env = mock.patch.dict(os.environ, {
            "AGY_CODEX_STATE_DIR": str(self.state),
            "AGY_CODEX_MUTEX_DIR": str(self.mutex),
            "CODEX_HOME": str(self.root / "codex"),
            "HOME": str(self.root), "USERPROFILE": str(self.root),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CEILING_DIRECTORIES": str(self.root),
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                     "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_TEMPLATE_DIR"):
            os.environ.pop(name, None)

    def init_empty(self):
        subprocess.run(["git", "init", "-q", str(self.project)], cwd=self.root,
                       capture_output=True, check=True)
        return workspace.resolve_workspace(self.project)


class WorkspaceTests(IsolatedTest):
    def test_index_only_change_does_not_change_worktree(self):
        ws = self.init_empty()
        self.assertEqual(ws.git_dir, self.project / ".git")
        self.assertEqual(ws.state_dir, ws.git_dir / "superagent")
        path = self.project / "报告 A.txt"
        snapshots = []
        for staged in (b"first", b"second", b"working copy"):
            path.write_bytes(staged)
            workspace.git(self.project, "add", "--", path.name)
            path.write_bytes(b"working copy")
            before_index = (ws.git_dir / "index").read_bytes()
            observed = workspace.snapshot(ws)
            self.assertEqual((ws.git_dir / "index").read_bytes(), before_index)
            self.assertEqual(observed["dirty_files"], [path.name])
            self.assertEqual(observed["files"], {path.name: hashlib.sha256(path.read_bytes()).hexdigest()})
            index = workspace.git(self.project, "ls-files", "--stage", "-z")
            self.assertEqual(observed["index_sha256"], hashlib.sha256(index).hexdigest())
            snapshots.append(observed)
        self.assertEqual(len({s["index_sha256"] for s in snapshots}), 3)
        self.assertEqual(len({s["worktree_fingerprint"] for s in snapshots}), 1)
        self.assertEqual(workspace.delta_files(snapshots[0], snapshots[2]), [])

    def test_mm_same_status_and_same_bytes_with_new_staged_blob(self):
        # An unborn fixture cannot produce MM. Replay the two staged blob IDs.
        ws = workspace.Workspace(self.project, self.project, self.root / "admin",
                                 self.state, self.mutex / "lock", "fixture", True)
        (self.project / "source").write_bytes(b"unstaged")
        snapshots = []
        for oid in (b"a" * 40, b"b" * 40):
            responses = [b"c" * 40, b"100644 " + oid + b" 0\tsource\0", b"MM source\0"]
            with mock.patch.object(workspace, "git", side_effect=responses):
                snapshots.append(workspace.snapshot(ws))
        before, after = snapshots
        self.assertNotEqual(before["index_sha256"], after["index_sha256"])
        for key in ("dirty_files", "files", "worktree_fingerprint", "git_head"):
            self.assertEqual(before[key], after[key])
        self.assertEqual(workspace.delta_files(before, after), [])

    def test_disk_changes_include_existing_dirty_files_and_both_rename_paths(self):
        ws = self.init_empty()
        original = self.project / "original"
        dirty = self.project / "dirty"
        original.write_bytes(b"a")
        dirty.write_bytes(b"old")
        (self.project / ".gitignore").write_text("ignored/\n", encoding="utf-8")
        (self.project / "ignored").mkdir()
        (self.project / "ignored" / "noise").write_bytes(b"x")
        workspace.git(self.project, "add", "--", original.name)
        before = workspace.snapshot(ws)
        self.assertEqual(before["dirty_files"], [".gitignore", "dirty", "original"])
        original.rename(self.project / "renamed")
        dirty.write_bytes(b"new")
        after = workspace.snapshot(ws)
        self.assertNotEqual(before["worktree_fingerprint"], after["worktree_fingerprint"])
        self.assertEqual(before["index_sha256"], after["index_sha256"])
        self.assertEqual(workspace.delta_files(before, after),
                         ["dirty", "original", "renamed"])
        self.assertNotIn("ignored/noise", before["files"])

    def test_clean_git_cache_reuses_content_only_while_unchanged(self):
        path = self.project / "source"
        path.write_bytes(b"source")
        with mock.patch.object(workspace, "_digest", wraps=workspace._digest) as digest:
            a = workspace._disk_hash(path, b"clean")
            self.assertEqual(workspace._disk_hash(path, b"clean"), a)
            self.assertEqual(digest.call_count, 1)
            path.write_bytes(b"changed")
            self.assertNotEqual(workspace._disk_hash(path, b"clean"), a)
            workspace._disk_hash(path, None)
            self.assertEqual(digest.call_count, 3)

    def test_non_git_and_unavailable_file(self):
        ws = workspace.resolve_workspace(self.project)
        self.assertFalse(ws.is_git)
        workspace._persist_workspace_meta(ws)
        self.assertEqual(read_json(ws.state_dir / "workspace.json")["cwd"], str(self.project))
        self.assertEqual(platform.current_codex_home(), str(self.root / "codex"))
        path = self.project / "data"
        path.write_bytes(b"same size A")
        before = workspace.snapshot(ws)
        self.assertIsNone(before["git_head"])
        self.assertIsNone(before["index_sha256"])
        self.assertEqual(before["dirty_files"], [])
        path.write_bytes(b"same size B")
        self.assertNotEqual(workspace.snapshot(ws)["worktree_fingerprint"], before["worktree_fingerprint"])
        with mock.patch.object(workspace, "_digest", side_effect=PermissionError):
            partial = workspace.snapshot(ws)
        self.assertIsNone(partial["worktree_fingerprint"])
        self.assertEqual(partial["unavailable_files"], ["data"])

    def test_prebuilt_worktree_uses_its_own_gitdir_and_lease(self):
        # Simulate two existing linked worktrees without creating a checkout.
        sibling = self.root / "sibling"
        sibling.mkdir()

        def metadata(root, *args, **kwargs):
            outputs = {
                ("rev-parse", "--show-toplevel"): root,
                ("rev-parse", "--absolute-git-dir"): self.root / "admin" / "worktrees" / root.name,
                ("rev-parse", "--verify", "--quiet", "HEAD"): "a" * 40,
                ("symbolic-ref", "--quiet", "--short", "HEAD"): "host/" + root.name,
            }
            return os.fsencode(outputs[args]) + b"\n"

        with mock.patch.object(workspace, "git", side_effect=metadata):
            first = workspace.resolve_workspace(self.root, worktree="project")
            second = workspace.resolve_workspace(self.root, worktree=sibling)
        self.assertEqual(second.worktree_path, str(sibling))
        self.assertEqual(second.base_commit, "a" * 40)
        self.assertEqual(second.branch, "host/sibling")
        self.assertNotEqual(first.workspace_key, second.workspace_key)
        self.assertNotEqual(first.state_dir, second.state_dir)
        with workspace.acquire_writer_lease(first, "first"), workspace.acquire_writer_lease(second, "second"):
            self.assertEqual(len(read_json(self.mutex / "active-writers.json")), 2)
        self.assertEqual(read_json(self.mutex / "active-writers.json"), {})
        with self.assertRaises(WorkflowError):
            workspace.resolve_workspace(self.root, worktree=self.project)

    def test_non_git_locks_are_stable_and_survive_release(self):
        os.environ.pop("AGY_CODEX_MUTEX_DIR")
        self.assertEqual(workspace._mutex_base(), self.root / ".gemini" / "config" / "agy-codex" / "mutex")
        os.environ["AGY_CODEX_MUTEX_DIR"] = str(self.mutex)
        ws = workspace.resolve_workspace(self.project)
        os.environ["AGY_CODEX_STATE_DIR"] = str(self.root / "other")
        alternate = workspace.resolve_workspace(self.project)
        self.assertNotEqual(ws.state_dir, alternate.state_dir)
        self.assertEqual(ws.lock_path, alternate.lock_path)
        self.assertEqual(ws.lock_path.parent, self.mutex / "locks")
        child = self.project / "child"
        child.mkdir()
        nested = workspace.resolve_workspace(child)
        with workspace.acquire_writer_lease(ws, "writer"):
            self.assertFalse(workspace._lock_is_free(ws.lock_path))
            for other in (alternate, nested):
                with self.assertRaisesRegex(WorkflowError, "active writer"):
                    with workspace.acquire_writer_lease(other, "collision"):
                        self.fail("A second writer entered")
            with workspace.acquire_writer_lease(nested, "reader", sandbox="read-only"):
                self.assertEqual(len(read_json(self.mutex / "active-writers.json")), 1)
        self.assertEqual(ws.lock_path.read_bytes(), b"0")
        self.assertTrue(workspace._lock_is_free(ws.lock_path))
        self.assertEqual(read_json(self.mutex / "active-writers.json"), {})

    def test_stale_lease_requires_free_lock(self):
        ws = workspace.resolve_workspace(self.project)
        registry = self.mutex / "active-writers.json"
        atomic_json(registry, {ws.workspace_key: {
            "host": socket.gethostname(), "pid": 0, "run_id": "old",
            "root_path": str(self.project), "lock_path": str(ws.lock_path),
        }})
        with workspace.worktree_lock(ws.lock_path):
            with self.assertRaises(WorkflowError), workspace.acquire_writer_lease(ws, "overlap"):
                self.fail("Locked lease was considered dead")
        with workspace.acquire_writer_lease(ws, "new"):
            self.assertEqual(read_json(registry)[ws.workspace_key]["run_id"], "new")
        self.assertTrue(ws.lock_path.exists())


class PlatformTests(IsolatedTest):
    def test_long_readonly_path_cleanup_and_temp_owner(self):
        result = {}
        with platform.isolated_temp_dir("RUN-test", enabled=True, cleanup=result) as temp:
            self.assertRegex(temp.name, r"^[a-f0-9]{10}$")
            self.assertEqual(temp.parent, self.state / "run-temp")
            owner = read_json(temp / ".owner.json")
            self.assertEqual(owner["pid"], os.getpid())
            self.assertEqual(owner["run_id"], "RUN-test")
            target = temp / ("a" * 90) / ("b" * 90) / ("c" * 90) / "readonly.txt"
            self.assertGreater(len(str(target)), 265)
            actual = Path(platform._long_path(target))
            if os.name == "nt":
                self.assertTrue(str(actual).startswith("\\\\?\\"))
                self.assertEqual(platform._long_path(actual), str(actual))
            actual.parent.mkdir(parents=True)
            actual.write_bytes(b"payload")
            os.chmod(actual, stat.S_IREAD)
        self.assertFalse(actual.exists())
        self.assertFalse(temp.exists())
        self.assertEqual(result["cleanup_status"], "cleaned")
        self.assertEqual(result["residual_count"], 0)
        self.assertIsNone(result["first_error_type"])

    def test_partial_cleanup_reports_error_without_masking_worker_failure(self):
        result = {}
        with mock.patch.object(platform.shutil, "rmtree", side_effect=PermissionError):
            with self.assertRaisesRegex(Interrupted, "worker failed"):
                with platform.isolated_temp_dir("run", enabled=True, cleanup=result) as temp:
                    raise Interrupted("worker failed")
        self.assertEqual(result["cleanup_status"], "residual")
        self.assertEqual(result["first_error_type"], "PermissionError")
        self.assertEqual(result["residual_count"], 2)
        self.assertEqual(platform._rmtree_force(temp)["cleanup_status"], "cleaned")

    def test_isolation_and_shim(self):
        result = {}
        with platform.isolated_temp_dir("unused", sandbox="read-only", cleanup=result) as temp:
            self.assertIsNone(temp)
        self.assertEqual(result["cleanup_status"], "disabled")
        with platform.isolated_temp_dir("run", enabled=True) as temp:
            with platform.isolated_temp_dir("run", enabled=True) as other:
                self.assertNotEqual(other, temp)
            self.assertTrue(temp.is_dir())
            with mock.patch.dict(os.environ, {"AGY_CODEX_DISABLE_TEMP_ACL_SHIM": "0"}):
                env = platform.isolated_temp_env(temp, "workspace-write")
            for key in ("TEMP", "TMP", "TMPDIR"):
                self.assertEqual(env[key], str(temp))
            if os.name == "nt":
                self.assertEqual(env["AGY_CODEX_SANDBOX_TEMP"], str(temp))
                shim = Path(env["PYTHONPATH"].split(os.pathsep)[0]) / "sitecustomize.py"
                self.assertEqual(shim.read_bytes(), (SCRIPTS / "_win_sandbox_site" / shim.name).read_bytes())
        self.assertFalse(temp.exists())

    def test_process_gate_preserves_input_and_tracks_lifetime(self):
        events = []
        payload = "多字节 UTF-8\nsecond line"
        output = self.root / "stdout"
        error = self.root / "stderr"
        argv = [sys.executable, "-B", "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
        rc = platform.run_process(self.project, argv, payload, output, error,
                                  on_pid=lambda pid, active: events.append((pid, active)), timeout=5)
        self.assertEqual(rc, 0, error.read_text(errors="replace"))
        self.assertEqual(output.read_bytes(), payload.encode())
        self.assertEqual(events, [(events[0][0], True), (events[0][0], False)])
        self.assertFalse(platform.pid_alive(events[0][0]))

    @unittest.skipUnless(os.name == "nt", "Windows ACL shim")
    def test_nested_owner_replaces_its_parent_shim_without_duplicate_imports(self):
        parent = self.root / "parent"
        env = {"AGY_CODEX_STATE_DIR": str(parent), "AGY_CODEX_DISABLE_TEMP_ACL_SHIM": "0",
               "PYTHONPATH": str(self.root / "inherited")}
        with mock.patch.dict(os.environ, env):
            first = platform.isolated_temp_env(parent / "run-temp" / "outer", "workspace-write")
        with mock.patch.dict(os.environ, {**first, "AGY_CODEX_DISABLE_TEMP_ACL_SHIM": "0"}):
            second = platform.isolated_temp_env(self.state / "run-temp" / "inner", "workspace-write")
        self.assertEqual(second["PYTHONPATH"].split(os.pathsep),
                         [str(self.state / "win-sandbox-site"), str(self.root / "inherited")])
        child = subprocess.run([sys.executable, "-B", "-c", "import sitecustomize; print(sitecustomize.__file__)"],
                               cwd=self.project, capture_output=True, text=True, timeout=5,
                               env={**os.environ, **second})
        self.assertEqual(child.returncode, 0)
        self.assertEqual(child.stderr, "")
        self.assertEqual(Path(child.stdout.strip()), self.state / "win-sandbox-site" / "sitecustomize.py")

    def test_closed_gate_does_not_start_a_process(self):
        with mock.patch.object(platform.os, "read", return_value=b"") as read, \
                mock.patch.object(platform.subprocess, "call") as call:
            self.assertEqual(platform.launch_gate(["unused"]), 125)
            read.assert_called_once_with(0, 1)
            call.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows Job Object containment")
    def test_interrupt_closes_worker_and_descendant_job(self):
        child = "import threading; threading.Event().wait(5)"
        worker = ("import subprocess, sys; "
                  f"p = subprocess.Popen([sys.executable, '-B', '-c', {child!r}]); "
                  "print(p.pid, flush=True); p.wait()")
        pids = []

        def interrupt(line):
            pids.append(int(line))
            raise Interrupted("cancel after descendant started")

        with self.assertRaisesRegex(Interrupted, "descendant started"):
            platform.run_process(self.project, [sys.executable, "-B", "-c", worker], None,
                                 self.root / "out", self.root / "err", on_line=interrupt,
                                 on_pid=lambda pid, active: pids.append(pid) if active else None, timeout=5)
        self.assertEqual(len(pids), 2)
        self.assertFalse(any(platform.pid_alive(pid) for pid in pids))


if __name__ == "__main__":
    unittest.main()
