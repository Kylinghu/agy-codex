"""Self-contained test workspaces. Never borrow the source checkout or user config."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zlib

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "agy-codex" / "scripts"
FAKE_APP = Path(__file__).with_name("fake_app_server.py").resolve()
FAKE_EXEC = Path(__file__).with_name("fake_codex.py").resolve()
sys.path.insert(0, str(SCRIPTS))

import runtime
from platform_windows import _long_path


class OfflineCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agy-")
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        # Keep ordinary paths for the code under test. Cleanup must also
        # traverse long Inbox claim and acknowledgment paths on Windows.
        temp.name = _long_path(temp.name)
        self.state_root = self.tmp / "state"
        self.mutex_root = self.tmp / "mutex"
        self.global_cfg = self.tmp / "config.json"
        self.fake_ctrl_dir = self.tmp / "control"
        self.fake_ctrl_dir.mkdir()
        self.codex_home = self.tmp / "codex"
        self.codex_home.mkdir()
        env = mock.patch.dict(os.environ, {
            "AGY_CODEX_STATE_DIR": str(self.state_root),
            "AGY_CODEX_MUTEX_DIR": str(self.mutex_root),
            "AGY_CODEX_CONFIG": str(self.global_cfg),
            "AGY_FAKE_CONTROL_DIR": str(self.fake_ctrl_dir),
            "CODEX_HOME": str(self.codex_home),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CEILING_DIRECTORIES": str(self.tmp), "GIT_DEFAULT_HASH": "sha1",
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG_COUNT"):
            os.environ.pop(name, None)
        self.configure(backend="app-server")

    def configure(self, **data):
        runtime.atomic_json(self.global_cfg, data)

    def mode(self, **data):
        runtime.atomic_json(self.fake_ctrl_dir / "fake-app-control.json", data)

    def calls(self, method=None):
        path = self.fake_ctrl_dir / "fake-app-calls.jsonl"
        if not path.is_file():
            return []
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [r for r in rows if r.get("method") == method] if method else rows

    def make_nongit(self, name="项目 文档 A"):
        path = self.tmp / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "source.txt").write_text("hello source", encoding="utf-8")
        return path

    def make_git_repo(self, name="repo"):
        """An empty fixture with one synthetic, detached baseline and no user refs."""
        root = self.tmp / name
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--quiet", str(root)], check=True, capture_output=True)
        (root / "value.py").write_bytes(b"VALUE = 0\n")
        runtime.git(root, "add", "--", "value.py")
        tree = runtime.git(root, "write-tree").strip()
        identity = b"Test <fixture@example.invalid> 1000000000 +0000\n"
        contents = b"tree " + tree + b"\nauthor " + identity + b"committer " + identity + b"\nfixture\n"
        raw = b"commit %d\0" % len(contents) + contents
        oid = hashlib.sha1(raw, usedforsecurity=False).hexdigest()
        obj = root / ".git" / "objects" / oid[:2] / oid[2:]
        obj.parent.mkdir(exist_ok=True)
        obj.write_bytes(zlib.compress(raw))
        (root / ".git" / "HEAD").write_bytes(oid.encode() + b"\n")
        return root
