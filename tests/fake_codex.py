#!/usr/bin/env python3
"""Offline exec peer. All control data and invocation logs live outside the fixture workspace."""
import json
import os
from pathlib import Path
import sys
import uuid


def emit(event):
    print(json.dumps(event), flush=True)


def edit_files(root, edits):
    changes = []
    for name, content in edits.items():
        path = (root / name).resolve()
        relative = path.relative_to(root)
        if ".git" in (part.lower() for part in relative.parts):
            raise ValueError("Invalid fixture edit")
        kind = "update" if path.exists() else "add"
        if content is None:
            path.unlink()
            kind = "delete"
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        changes.append({"path": name, "kind": kind})
    return changes


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    argv = sys.argv[1:]
    if (len(argv) < 5 or argv[:3] != ["-a", "never", "-s"]
            or argv[3] not in ("workspace-write", "read-only", "danger-full-access") or argv[4] != "exec"):
        print("Unexpected CLI contract: " + repr(argv), file=sys.stderr)
        return 64
    sandbox = argv[3]
    rest = argv[5:]
    resumed = rest[:1] == ["resume"]
    if resumed:
        rest = rest[1:]
    while rest and rest[0] in ("-m", "-c", "--image"):
        if len(rest) < 2:
            return 64
        if rest[0] == "-c" and not rest[1].startswith(("model_reasoning_effort=", "model_provider=",
                                                      "sandbox_workspace_write.network_access=", "agents.")):
            return 64
        if rest[0] == "--image" and not Path(rest[1]).is_file():
            return 64
        rest = rest[2:]
    if rest[:1] == ["--skip-git-repo-check"]:
        rest = rest[1:]
    if len(rest) < 4 or rest[:2] != ["--json", "-o"] or rest[-1] != "-":
        print("Unexpected exec arguments: " + repr(rest), file=sys.stderr)
        return 64
    output = Path(rest[2])
    tail = rest[3:-1]
    schema = tail[:1] == ["--output-schema"]
    if schema:
        if len(tail) < 2 or not isinstance(json.loads(Path(tail[1]).read_text(encoding="utf-8")), dict):
            return 64
        tail = tail[2:]
    if len(tail) != int(resumed):
        print("Unexpected exec tail: " + repr(tail), file=sys.stderr)
        return 64
    requested_session = tail[0] if resumed else None
    prompt = sys.stdin.buffer.read().decode("utf-8")
    if not prompt.strip() and "--image" not in argv:
        print("A prompt or image is required", file=sys.stderr)
        return 64

    root = Path.cwd().resolve()
    control_dir = Path(os.environ["AGY_FAKE_CONTROL_DIR"]).resolve()
    source = Path(__file__).resolve().parents[1]
    if root == source or control_dir.is_relative_to(source / ".git"):
        raise ValueError("Use a disposable fixture workspace and control directory")
    control_dir.mkdir(parents=True, exist_ok=True)
    control_path = control_dir / "fake-codex-control.json"
    control = json.loads(control_path.read_text(encoding="utf-8")) if control_path.exists() else {}
    mode = control.get("mode", "success")
    ledger = control_dir / "fake-codex-calls.jsonl"
    count = 1 + (len(ledger.read_text(encoding="utf-8").splitlines()) if ledger.exists() else 0)
    session = requested_session or str(uuid.uuid5(uuid.NAMESPACE_URL, f"{root}:{count}"))
    if resumed and mode == "mismatch-resume":
        session = str(uuid.uuid4())
    with ledger.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"argv": argv, "resume": resumed, "requested_session": requested_session,
                                 "returned_session": session, "prompt": prompt, "call": count}) + "\n")

    if mode != "missing-thread":
        emit({"type": "thread.started", "thread_id": session})
    emit({"type": "turn.started"})
    if sandbox != "read-only":
        edits = control.get("files", {"value.py": f"VALUE = {count}\n"})
        changes = edit_files(root, edits)
        emit({"type": "item.completed", "item": {"id": "item_1", "type": "file_change",
                                                   "status": "completed", "changes": changes}})
    emit({"type": "item.completed", "item": {"id": "item_2", "type": "command_execution",
                                               "command": "test-double internal check",
                                               "exit_code": 0, "status": "completed"}})
    if mode != "missing-answer":
        text = f"Fixture result {count}"
        output.write_text(json.dumps({"summary": text}) if schema else text, encoding="utf-8")
    if mode == "malformed":
        print("deliberately invalid JSON", flush=True)
    if mode != "missing-completed":
        emit({"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 8}})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
