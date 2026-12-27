"""Offline checks of installed payload, recovery and user-facing contracts."""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest import mock

from support import OfflineCase, REPO_ROOT


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


class Wave2InstallTests(OfflineCase):
    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location("installer", REPO_ROOT / "install.py")
        self.inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.inst)
        self.target = Path(self.inst.install(home=self.tmp)["plugin"])

    def test_installed_mcp_and_docs(self):
        root = self.target
        template = load(REPO_ROOT / "mcp_config.json")
        config = load(root / "mcp_config.json")
        server = config["mcpServers"]["agy-codex"]
        self.assertEqual(server["command"], sys.executable)
        template["mcpServers"]["agy-codex"]["command"] = sys.executable
        self.assertEqual(config, template)
        self.assertEqual(server["env"]["PYTHONNOUSERSITE"], "1")
        self.assertEqual(server["env"]["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(server["args"], ["-B", "-X", "utf8",
            "${PLUGIN_ROOT}/skills/agy-codex/scripts/bridge/mcp_server.py", "--data-dir", "${PLUGIN_DATA}"])
        self.assertFalse((root.parent.parent / "mcp_config.json").exists())
        marker = load(root / self.inst.MARKER)
        self.assertEqual(marker["files"], self.inst.files(root))
        self.assertEqual(marker["version"], "1.1.0")
        self.assertEqual(marker["version"], load(root / "plugin.json")["version"])
        self.assertIn("assets/logo.svg", marker["files"])
        for name in ("panel.html", "mcp_server.py", "manager.py"):
            self.assertIn("skills/agy-codex/scripts/bridge/" + name, marker["files"].keys(), name)
        for name in ("tests", "tools", "panel-src", "node_modules"):
            self.assertFalse((root / name).exists())
        for name in ("README.md", "CHANGELOG.md", "skills/agy-codex/SKILL.md", "docs/wave1-runtime.md"):
            doc = root / name
            body = doc.read_text(encoding="utf-8")
            self.assertIn(marker["version"], body)
            if doc.name == "SKILL.md":
                self.assertLess(len(body.splitlines()), 80)
                for term in ("两句话反证", "codex_submit", "codex_inspect", "codex_control",
                             "codex_respond", "codex_consult", "wait RUN_ID --after", "CLI 兜底",
                             "Git", "images", "blind_review", "collaboration.md", "recovery.md"):
                    self.assertIn(term, body)
        references = root / "skills/agy-codex/references"
        recovery = (references / "recovery.md").read_text(encoding="utf-8")
        self.assertNotIn("--timeout 600", recovery)
        self.assertIn('action="reconcile"', recovery)
        for path in (references.parent / "SKILL.md", references / "collaboration.md"):
            guidance = path.read_text(encoding="utf-8")
            for term in ('effort="high"', 'subagent_effort="medium"', "max_subagents=3",
                         "timeout > effort > profile", "turn/steer"):
                self.assertIn(term, guidance)
        for doc in root.rglob("*.md"):
            body = doc.read_text(encoding="utf-8")
            for link in re.findall(r"\]\(([^)]+)\)", body):
                if "://" not in link:
                    self.assertTrue((doc.parent / link.split("#")[0]).exists(), link)

    def test_incomplete_upgrade_preserves_existing_install(self):
        old = self.inst.files(self.target)
        copy_tree = self.inst.shutil.copytree

        def incomplete(source, destination, *args, **kwargs):
            result = copy_tree(source, destination, *args, **kwargs)
            if Path(source) == REPO_ROOT / "skills":
                (destination / "agy-codex/scripts/bridge/panel.html").unlink()
            return result

        with mock.patch.object(self.inst.shutil, "copytree", side_effect=incomplete):
            with self.assertRaisesRegex(ValueError, "panel.html"):
                self.inst.install(home=self.tmp)
        self.assertEqual(self.inst.files(self.target), old)
        self.assertEqual(list(self.inst.locations(self.tmp, None)[1].iterdir()), [])

    def test_rejects_an_unusable_interpreter_before_staging(self):
        old = self.inst.files(self.target)
        with mock.patch.object(sys, "executable", str(self.tmp / "missing.exe")):
            with self.assertRaisesRegex(ValueError, "Python 3.10"):
                self.inst.install(home=self.tmp)
        self.assertEqual(self.inst.files(self.target), old)

    def test_upgrade_rollback_backup_and_uninstall(self):
        inst, target = self.inst, self.target
        state = self.state_root / "keep"
        state.parent.mkdir(exist_ok=True)
        state.write_bytes(b"keep")
        (target / "mcp_config.json").unlink()
        (target / "obsolete").write_bytes(b"v1")
        original = inst.files(target)
        replace = inst.os.replace

        def fail_publish(src, dst):
            if Path(src).name.startswith("stage-") and dst == target:
                raise OSError("publish failed")
            return replace(src, dst)

        with mock.patch.object(inst.os, "replace", side_effect=fail_publish):
            with self.assertRaisesRegex(OSError, "publish failed"):
                inst.install(home=self.tmp)
        self.assertEqual(inst.files(target), original)
        result = inst.install(home=self.tmp)
        self.assertEqual(inst.files(Path(result["backup"])), original)
        self.assertFalse((target / "obsolete").exists())
        self.assertFalse(inst.install(home=self.tmp)["changed"])
        installed = inst.files(target)
        removed = inst.install(home=self.tmp, uninstall=True)
        self.assertFalse(target.exists())
        self.assertEqual(inst.files(Path(removed["backup"])), installed)
        self.assertFalse(inst.install(home=self.tmp, uninstall=True)["changed"])
        self.assertEqual(state.read_bytes(), b"keep")

    def test_windows_locked_update_restores_mcp_and_marker(self):
        inst, target = self.inst, self.target
        (target / "mcp_config.json").write_bytes(b"old config")
        old = inst.files(target)
        marker = (target / inst.MARKER).read_bytes()
        replace, copy = inst.os.replace, inst.shutil.copy2

        def locked(src, dst):
            if src == target:
                error = PermissionError("watcher")
                error.winerror = 32
                raise error
            return replace(src, dst)

        def fail_last(src, dst, **kwargs):
            if dst == target / inst.MARKER and src.parent.name.startswith("stage-"):
                raise OSError("marker blocked")
            return copy(src, dst, **kwargs)

        with mock.patch.object(inst, "_is_windows", return_value=True), \
                mock.patch.object(inst.os, "replace", side_effect=locked):
            with mock.patch.object(inst.shutil, "copy2", side_effect=fail_last):
                with self.assertRaisesRegex(OSError, "marker blocked"):
                    inst.install(home=self.tmp)
            self.assertEqual(inst.files(target), old)
            self.assertEqual((target / inst.MARKER).read_bytes(), marker)
            result = inst.install(home=self.tmp)
        self.assertEqual(inst.files(Path(result["backup"])), old)
        self.assertEqual(inst.files(target), load(target / inst.MARKER)["files"])

    def run_probe(self, script, *args):
        probe = REPO_ROOT / "tools" / "probes" / script
        run = subprocess.run([sys.executable, "-B", str(probe), "--plugin", str(self.target), *args],
                             cwd=self.tmp, capture_output=True, encoding="utf-8", timeout=35)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_installed_stdio_panel(self):
        result = self.run_probe("s3_mcp.py")
        self.assertEqual(result["version"], load(self.target / "plugin.json")["version"])
        self.assertGreater(result["bytes"], 0)

    def test_installed_wait_shares_mcp_data(self):
        from bridge import ipc, manager
        data = self.tmp / "独立 MCP 数据"
        data.mkdir()
        calls = []
        rid = "RUN-20261227-123456-abcdef"

        service = manager.Manager(data)
        directory = data / "workspaces" / "fixture" / "runs" / rid
        directory.mkdir(parents=True)
        state = dict(run_id=rid, revision=7, status="running", managed=True,
                     owner_pid=os.getpid(), cwd=str(self.tmp), artifact_dir=str(directory))
        with service.changed:
            service._index(state)

        def respond(method, params, connection):
            calls.append((method, params))
            return service.dispatch(method, params, connection)

        with ipc.Server(data / "manager.json", respond).running():
            result = self.run_probe("s4_wait.py", "--data-dir", str(data), "--run", rid, "--timeout", "1")
        self.assertEqual(result["exit_code"], 3)
        self.assertEqual([m for m, _ in calls], ["inspect", "wait", "inspect"])
        self.assertEqual(calls[1][1]["after"], 7)
        self.assertTrue(all(params["run_id"] == rid for _, params in calls))
        requests = [dict(request_id="req-1", status="pending", name="host_request_decision",
                         arguments={"question": "Confirm?"})]
        actions = directory / "host-actions.json"
        actions.write_text(json.dumps({"requests": requests}), encoding="utf-8")
        with ipc.Server(data / "manager.json", service.dispatch).running():
            event = self.run_probe("s4_wait.py", "--data-dir", str(data), "--run", rid,
                                   "--timeout", "1", "--after", "7", "--expect", "escalation")
        self.assertEqual(event["request_ids"], ["req-1"])
        actions.unlink()
        (directory / "run.json").write_text(json.dumps(dict(state, status="completed", revision=8)),
                                            encoding="utf-8")
        with ipc.Server(data / "manager.json", service.dispatch).running():
            done = self.run_probe("s4_wait.py", "--data-dir", str(data), "--run", rid, "--timeout", "1")
        self.assertEqual((done["event"], done["revision"], done["exit_code"]), ("done", 8, 0))
