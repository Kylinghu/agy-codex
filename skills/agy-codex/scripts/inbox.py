"""Run-local inbox. Producers do not take the writer lease.

Each Turn has a unique pending directory. Sealing renames the directory, so a
publish either belongs to that sealed batch or fails; it cannot silently land
in a later Run/Turn. Processing and acknowledgements are durable evidence.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

from common import WorkflowError, _metadata_io, atomic_json, now, read_json
from platform_windows import _long_path

MAX_MESSAGE_LENGTH = 8192
MAX_QUEUE_TURNS = 2
MAX_MESSAGES_PER_WINDOW = 32
ACTIONS = ("queue", "steer", "interrupt")


@dataclass
class InboxTarget:
    inbox_dir: Path
    owner_id: str
    load_state: object
    save_state: object

    def __post_init__(self):
        # A window ID, message ID and atomic-write suffix add up to 90
        # characters. Windows glob can silently miss a long pending path.
        if os.name == "nt":
            self.inbox_dir = Path(_long_path(self.inbox_dir))


def open_window(target, state):
    wid = uuid.uuid4().hex
    directory = target.inbox_dir / wid
    for name in ("pending", "processing", "ack"):
        (directory / name).mkdir(parents=True, exist_ok=False)
    state["inbox_window"] = wid
    target.save_state(state, "inbox_opened")
    return directory


def _is_active_status(status):
    return str(status or "").lower() == "running"


def publish(target, action, text="", *, images=()):
    if images and action != "steer":
        raise WorkflowError("Only inbox steer accepts images.")
    if action not in ACTIONS:
        raise WorkflowError("Inbox action must be queue, steer, or interrupt.")
    if not isinstance(text, str) or len(text) > MAX_MESSAGE_LENGTH or (action != "interrupt" and not text.strip() and not images):
        raise WorkflowError("Inbox message must be nonempty (except interrupt) and at most 8192 characters.")
    state = target.load_state()
    wid = state.get("inbox_window")
    if (not _is_active_status(state.get("status")) or state.get("backend") != "app-server"
            or not isinstance(wid, str) or not re.fullmatch(r"[0-9a-f]{32}", wid)):
        raise WorkflowError("No open App Server Turn inbox; current task was not changed.")
    directory = target.inbox_dir / wid
    pending = directory / "pending"
    if not pending.is_dir():
        raise WorkflowError("The Turn inbox has closed; no message was submitted.")
    mid = uuid.uuid4().hex
    message = {
        "id": mid,
        "owner_id": target.owner_id,
        "window": wid,
        "action": action,
        "text": text.strip(),
        "created_at": now(),
        "created_ns": time.time_ns(),
    }
    if images:
        from evidence import image_refs
        refs = image_refs(images, state.get("cwd") or Path.cwd())
        message["images"] = [ref["path"] for ref in refs]
        message["evidence_refs"] = refs
    # Temporary file is OUTSIDE pending. Never recreate a sealed pending directory.
    fd, temp = tempfile.mkstemp(prefix="publish-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(message, stream, ensure_ascii=False)
            stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
        try:
            _metadata_io(lambda: os.replace(temp, pending / (mid + ".json")))
        except FileNotFoundError as exc:
            raise WorkflowError("The Turn inbox closed before publication; no message was submitted.") from exc
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return dict(message, status="queued")


def seal(target, state, directory):
    pending, sealed = directory / "pending", directory / "sealed"
    if pending.exists():
        _metadata_io(lambda: os.replace(pending, sealed))
    if state.get("inbox_window") == directory.name:
        state["inbox_window"] = None
        target.save_state(state, "inbox_sealed")
    return sealed


def records(directory, name):
    result = []
    for path in sorted((directory / name).glob("*.json")):
        try:
            message = read_json(path)
        except FileNotFoundError:  # Reader raced an atomic claim/seal.
            continue
        result.append((path, message))
    return sorted(result, key=lambda pair: (pair[1].get("created_ns", 0), pair[1].get("id", "")))


def claim(directory, path):
    destination = directory / "processing" / path.name
    try:
        _metadata_io(lambda: os.replace(path, destination))
    except FileNotFoundError:
        return None
    return read_json(destination)


def ack(target, message, status, **extra):
    directory = target.inbox_dir / message["window"]
    value = dict(message, status=status, updated_at=now(), **extra)
    atomic_json(directory / "ack" / (message["id"] + ".json"), value)
    return value


def requeue(directory, message):
    # Same ID and durable payload; action changes only after the precise stale
    # steer response. The original requested action remains visible.
    source = directory / "processing" / (message["id"] + ".json")
    atomic_json(source, dict(message, delivery_action="queue", stale_steer=True))
    _metadata_io(lambda: os.replace(source, directory / "pending" / source.name))


def history(target):
    """Read-only, best-effort live view; ACK takes precedence over other locations."""
    directory = target.inbox_dir
    result = {}
    if not directory.is_dir():
        return []
    for window in sorted(directory.glob("*")):
        if not window.is_dir():
            continue
        for name, status in (("pending", "queued"), ("sealed", "queued"),
                             ("processing", "delivery_unknown"), ("ack", None)):
            for _, message in records(window, name):
                msg_owner = message.get("owner_id")
                if msg_owner != target.owner_id or not message.get("id"):
                    continue
                result[message["id"]] = dict(message, status=status or message.get("status"))
    return sorted(result.values(), key=lambda m: (m.get("created_ns", 0), m["id"]))


def finish_accepted(target, turn_id, term_status):
    """Only native terminal evidence may advance an already accepted ACK."""
    terminal = {"completed": "turn_completed", "interrupted": "turn_interrupted",
                "failed": "turn_failed"}.get(term_status)
    if not terminal:
        return
    for message in history(target):
        if message.get("status") == "rpc_accepted" and message.get("turn_id") == turn_id:
            ack(target, message, terminal, turn_id=turn_id)


def recover_window(target, state):
    """A crashed window is never replayed; retain uncertain claims and defer unclaimed input."""
    wid = state.get("inbox_window")
    if not isinstance(wid, str) or not re.fullmatch(r"[0-9a-f]{32}", wid):
        return
    directory = target.inbox_dir / wid
    drain(target, state, directory, allow_queue=False,
          reason="Interrupted window closed during recovery; input was not submitted.")


def drain(target, state, directory, *, allow_queue, reason):
    """Seal the active window and claim its final batch exactly once."""
    seal(target, state, directory)
    queued = []
    late_interrupt = False
    for path, _ in records(directory, "sealed"):
        message = claim(directory, path)
        if message is None:
            continue
        action = message.get("delivery_action", message["action"])
        if action == "interrupt":
            late_interrupt = True
            ack(target, message, "deferred", reason="Turn already ended; pause before further work.")
        elif allow_queue and len(queued) < MAX_MESSAGES_PER_WINDOW:
            queued.append(message)
        else:
            ack(target, message, "deferred", reason=reason)
    if late_interrupt:
        for message in queued:
            ack(target, message, "deferred", reason="User interrupted before the supplement Turn.")
        queued = []
    return queued, late_interrupt
