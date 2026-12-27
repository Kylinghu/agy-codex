#!/usr/bin/env python3
"""Development smoke test. Default to an offline Run and resume in a disposable directory."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/agy-codex/scripts"))

import runtime
from backends import codex_app_server as native


def probe(root, launcher):
    """No model turn, account read or workspace change."""
    version = subprocess.run([*launcher, "--version"], capture_output=True, text=True, timeout=10)
    with native.Client(root, launcher, root / "probe", timeout=30) as rpc:
        result = native.command_exec(rpc, [sys.executable, "-I", "-B", "-c",
                                           "print('AGY_SANDBOX_OK')"], root)
        return {"version": version.stdout.strip(), "capabilities": rpc.capabilities,
                "command_exit": result["exitCode"], "stderr": result["stderr"][-512:],
                "passed": result["exitCode"] == 0 and result["stdout"].strip() == "AGY_SANDBOX_OK"}


def offline(root):
    work = root / "workspace"
    work.mkdir()
    ws = runtime.resolve_workspace(work)
    launcher = [sys.executable, str(ROOT / "tests/fake_app_server.py")]
    options = dict(codex_cmd=launcher, backend_override="app-server", timeout=10)
    first, _ = runtime.execute_run(ws, "Write the fixture.", profile="quick-fix", **options)
    resumed, _ = runtime.execute_run(ws, "Continue.", resume=first["run_id"], **options)
    checkpoint = runtime.read_json(resumed["checkpoint_path"])
    return {"status": [first["status"], resumed["status"]], "passed": (
        first["status"] == resumed["status"] == "completed"
        and first["thread_id"] == resumed["thread_id"]
        and checkpoint["workspace_delta_files"] == ["value.py"]
        and resumed["usage"]["observed_total"]["input_tokens"] == 12
        and not (root / "state" / "run-temp").exists()
    )}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true", help="Use the installed CLI for a read-only command/exec")
    parser.add_argument("--codex")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="agy-smoke-") as temp:
        root = Path(temp).resolve()
        (root / "home").mkdir()
        with patch.dict(os.environ, {
            "AGY_CODEX_CONFIG": str(root / "config.json"), "AGY_CODEX_STATE_DIR": str(root / "state"),
            "AGY_CODEX_MUTEX_DIR": str(root / "mutex"), "AGY_FAKE_CONTROL_DIR": str(root / "fake"),
            "CODEX_HOME": str(root / "home"), "GIT_CEILING_DIRECTORIES": str(root),
        }):
            try:
                report = probe(root, runtime.resolve_codex(args.codex)) if args.native else offline(root)
            except (OSError, runtime.WorkflowError, subprocess.SubprocessError) as error:
                report = {"passed": False, "error": str(error)}
    print(json.dumps(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
