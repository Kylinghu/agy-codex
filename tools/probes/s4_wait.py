"""Observe one existing Run via installed MCP, CLI wait and a fresh MCP session."""
import argparse
import json
import os
from pathlib import Path
import subprocess

from s3_mcp import exchange


def inspect_run(plugin, data, run_id):
    _, response = exchange(plugin, data, [
        ("tools/call", {"name": "codex_inspect", "arguments": {"run_id": run_id}})])
    selected = response["structuredContent"]["selected"]
    if not selected or selected["run_id"] != run_id:
        raise RuntimeError("Wrong selected Run")
    return selected


def probe(plugin, data, run_id, timeout, cursor=None, expected=None):
    before = inspect_run(plugin, data, run_id)
    config = json.loads((plugin / "mcp_config.json").read_text(encoding="utf-8"))
    server = config["mcpServers"]["agy-codex"]
    cli = plugin / "skills/agy-codex/scripts/user_cli.py"
    env = {**os.environ, **server["env"]}
    env.pop("PYTHONPATH", None)
    run = subprocess.run([server["command"], "-B", "-X", "utf8", str(cli), "wait", run_id,
                          "--after", str(before["revision"] if cursor is None else cursor), "--timeout", str(timeout),
                          "--data-dir", str(data), "--json"],
                         cwd=data, env=env, capture_output=True, encoding="utf-8", timeout=timeout + 20)
    if run.returncode not in (0, 3):
        raise RuntimeError(f"wait failed ({run.returncode}): {run.stderr[-512:]}")
    result = json.loads(run.stdout)
    if result["run_id"] != run_id or (result["event"] == "timeout") != (run.returncode == 3):
        raise RuntimeError("Inconsistent wait result")
    after = inspect_run(plugin, data, run_id)
    if not before["revision"] <= result["revision"] <= after["revision"]:
        raise RuntimeError("Revision regressed across sessions")
    if expected and result["event"] != expected:
        raise RuntimeError(f"Expected {expected}, got {result['event']}")
    if result["event"] == "escalation" and not result["requests"]:
        raise RuntimeError("Escalation is missing its Host Action batch")
    return {key: result[key] for key in ("run_id", "event", "run_status", "revision")} | {
        "exit_code": run.returncode, "request_count": result.get("pending_actions", len(result["requests"])),
        "request_ids": [r["request_id"] for r in result["requests"]]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugin", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--timeout", type=int, default=5)
    parser.add_argument("--after", type=int, help="Original submit or previous wait revision")
    parser.add_argument("--expect", choices=("done", "escalation", "timeout"))
    args = parser.parse_args()
    print(json.dumps(probe(args.plugin.resolve(), args.data_dir.resolve(), args.run, args.timeout,
                           args.after, args.expect)))
