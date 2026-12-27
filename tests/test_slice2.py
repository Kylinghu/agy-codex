"""Offline installer, CLI inbox/status and independent catalog/cache contracts."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest import mock

from support import FAKE_APP, OfflineCase, REPO_ROOT
import inbox
import routing
import runtime
import user_cli


class InstallerTests(OfflineCase):
    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location("agy_installer", REPO_ROOT / "install.py")
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)

    def test_project_install_contains_read_only_reviewer_and_runtime_only(self):
        project = self.make_nongit("项目 A")
        result = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "install.py"), "--project", str(project), "--json"],
            cwd=self.tmp, env={**os.environ, "PYTHONIOENCODING": "cp1252"},
            capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        data = json.loads(result.stdout.decode("cp1252"))
        target = project / ".agents" / "plugins" / "agy-codex"
        self.assertEqual(Path(data["plugin"]), target)
        self.assertEqual(data["scope"], "project")
        self.assertTrue(data["changed"])
        reviewer = target / "agents" / "agy-codex-reviewer.md"
        self.assertEqual(reviewer.read_bytes(), (REPO_ROOT / reviewer.relative_to(target)).read_bytes())
        text = reviewer.read_text(encoding="utf-8")
        self.assertIn("subagent: true", text)
        self.assertIn("inheritMcp: false", text)
        self.assertIn("  - read_file", text)
        manifest = runtime.read_json(target / self.installer.MARKER)
        self.assertEqual(manifest["files"], self.installer.files(target))
        for name in ("backends/rpc.py", "workspace.py", "evidence.py", "_win_sandbox_site/sitecustomize.py"):
            self.assertIn("skills/agy-codex/scripts/" + name, manifest["files"])
        self.assertFalse(any(p.name == "smoke.py" or p.suffix == ".pyc" for p in target.rglob("*")))
        self.assertFalse(self.installer.install(project=project)["changed"])
        removed = self.installer.install(project=project, uninstall=True)
        self.assertFalse(target.exists())
        self.assertTrue((Path(removed["backup"]) / reviewer.relative_to(target)).is_file())
        self.assertTrue((project / "source.txt").is_file())

    def test_unowned_install_directory_is_preserved(self):
        target, _ = self.installer.locations(self.tmp, None)
        target.mkdir(parents=True)
        sentinel = target / "personal.txt"
        sentinel.write_bytes(b"untouched")
        for uninstall in (False, True):
            with self.subTest(uninstall=uninstall):
                with self.assertRaisesRegex(ValueError, "preserved"):
                    self.installer.install(home=self.tmp, uninstall=uninstall)
                self.assertEqual(sentinel.read_bytes(), b"untouched")

    def test_windows_locked_directory_sync_restores_on_failure_then_upgrades(self):
        inst = self.installer
        target = Path(inst.install(home=self.tmp)["plugin"])
        stale = target / "skills" / "agy-codex" / "scripts" / "obsolete.py"
        stale.write_bytes(b"# obsolete")
        (target / "plugin.json").write_bytes(b'{"name":"agy-codex","version":"0.2.0"}')
        original = inst.files(target)
        replace = inst.os.replace
        sync = inst._sync_in_place

        def deny_top_rename(src, dst):
            if Path(src) == target:
                error = PermissionError(13, "Access is denied", str(src))
                error.winerror = 5
                raise error
            return replace(src, dst)

        def fail_during_update(src, dst):
            if Path(src).name.startswith("stage-"):
                stale.unlink()
                (target / "plugin.json").write_bytes(b"partial")
                raise OSError("injected copy failure")
            sync(src, dst)

        with mock.patch.object(inst, "_is_windows", return_value=True), \
                mock.patch.object(inst.os, "replace", side_effect=deny_top_rename):
            with mock.patch.object(inst, "_sync_in_place", side_effect=fail_during_update):
                with self.assertRaisesRegex(OSError, "injected copy failure"):
                    inst.install(home=self.tmp)
            self.assertEqual(inst.files(target), original)
            result = inst.install(home=self.tmp)
        self.assertTrue(result["changed"])
        backup = Path(result["backup"])
        self.assertEqual(inst.files(backup), original)
        self.assertFalse(stale.exists())
        self.assertEqual((target / "plugin.json").read_bytes(), (REPO_ROOT / "plugin.json").read_bytes())
        self.assertEqual(inst.files(target), runtime.read_json(target / inst.MARKER)["files"])
        self.assertEqual(list(backup.parent.glob("stage-*")), [])


class RunCliTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.ws = runtime.resolve_workspace(self.make_nongit())
        self.run_id = runtime.make_run_id()
        directory = runtime.run_dir_for(self.ws, self.run_id)
        self.state = {
            "run_id": self.run_id, "cwd": str(self.ws.root_path), "is_git": False,
            "backend": "app-server", "status": "running", "activity": "waiting_host_action",
            "pending_actions": 1, "artifact_dir": str(directory), "inbox_dir": str(directory / "inbox"),
        }

    def cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = user_cli.main([*args, "--cwd", str(self.ws.root_path), "--json"])
        self.assertEqual(rc, 0, stderr.getvalue() + stdout.getvalue())
        return json.loads(stdout.getvalue())

    def test_message_alias_with_image_while_waiting_for_host_action(self):
        target = runtime.inbox_for(self.ws, self.state)
        inbox.open_window(target, self.state)
        image = self.ws.root_path / "图 1.png"
        image.write_bytes(b"fixture")
        message = self.cli("inbox", "steer", "--message", "补充标签", "--image", str(image))
        self.assertEqual(message["status"], "queued")
        saved, = inbox.history(target)
        self.assertEqual(saved["id"], message["id"])
        self.assertEqual(saved["text"], "补充标签")
        self.assertEqual(saved["images"], [str(image)])
        self.assertEqual(saved["evidence_refs"][0]["size_bytes"], image.stat().st_size)

    def test_status_counts_delivery_files_separately_from_activity_and_noise(self):
        self.state.update(status="completed", activity="idle", pending_actions=0,
                          observed_files=["outside.txt", "new.py", ".tmp/log"],
                          workspace_delta_files=["new.py", ".tmp/log"], delivery_files=["new.py"])
        runtime.save_run(self.ws, self.state)
        result = self.cli("status", "--run", self.run_id)
        self.assertEqual(result["file_counts"], {
            "observed_files": 3, "workspace_delta_files": 2, "delivery_files": 1})
        self.assertEqual(result["progress"]["changed_file_count"], 1)
        self.assertEqual(result["changed_files"], ["new.py"])


class CatalogCacheTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.ws = runtime.resolve_workspace(self.make_nongit())
        self.catalog = self.ws.state_dir / routing.CATALOG_CACHE
        self.quota = self.ws.state_dir / routing.QUOTA_CACHE

    def probe(self, **kwargs):
        return routing.probe(self.ws, codex_cmd=[sys.executable, str(FAKE_APP)], **kwargs)

    def test_probe_reuses_catalog_and_invalidates_on_refresh_config_change_and_expiry(self):
        first = self.probe()
        self.assertFalse(first["from_cache"])
        self.assertTrue(first["models"])
        calls = self.calls()
        self.assertEqual(len(self.calls("model/list")), 1)
        second = self.probe()
        self.assertTrue(second["from_cache"])
        self.assertEqual(self.calls(), calls)
        self.assertEqual(second["models"], first["models"])
        self.mode(models=["refreshed-model"])
        refreshed = self.probe(refresh=True)
        self.assertFalse(refreshed["from_cache"])
        self.assertEqual(refreshed["models"][0]["model"], "refreshed-model")
        self.assertEqual(len(self.calls("model/list")), 2)
        (self.codex_home / "config.toml").write_text('model = "different"\n', encoding="utf-8")
        self.assertFalse(self.probe()["from_cache"])
        self.assertEqual(len(self.calls("model/list")), 3)
        raw = runtime.read_json(self.catalog)
        raw["cached_at"] = time.time() - routing.CATALOG_TTL_SECONDS - 1
        runtime.atomic_json(self.catalog, raw)
        quota = self.quota.read_bytes()
        self.assertFalse(self.probe()["from_cache"])
        self.assertEqual(len(self.calls("model/list")), 4)
        self.assertEqual(self.quota.read_bytes(), quota)

    def test_model_only_probe_and_account_change_do_not_rewrite_catalog(self):
        first = self.probe(include_rates=False)
        self.assertIsNone(first["quota_status"])
        self.assertEqual(self.calls("account/rateLimits/read"), [])
        self.assertFalse(self.quota.exists())
        catalog = self.catalog.read_bytes()
        self.assertNotIn("rate_limits", runtime.read_json(self.catalog)["data"])
        self.assertEqual(self.probe()["quota_status"]["level"], "ok")
        self.mode(primary_used=100)
        (self.codex_home / "auth.json").write_bytes(b"{}")
        self.assertEqual(self.probe()["quota_status"]["level"], "critical")
        self.assertEqual(self.catalog.read_bytes(), catalog)
        self.assertEqual(len(self.calls("model/list")), 1)
        self.assertEqual(len(self.calls("account/rateLimits/read")), 2)
        self.assertTrue(self.probe()["from_cache"])


if __name__ == "__main__":
    unittest.main()
