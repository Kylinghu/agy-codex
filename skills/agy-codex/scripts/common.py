"""Shared exception types and durable, atomic metadata I/O."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time

VERSION = "1.0.0"
FIRST_ACTIVITY_TIMEOUT = 180


class WorkflowError(RuntimeError):
    pass


class Interrupted(WorkflowError):
    pass


class ProviderStalled(Interrupted):
    def __init__(self, seconds):
        super().__init__(f"No model or tool activity within {seconds:g}s of Turn start. "
                         "Retry, or select another model with --handoff-from RUN_ID.")


class FirstActivity:
    """A one-shot deadline. Once work has begun the run timeout takes over."""
    def __init__(self, seconds):
        self.seconds = seconds
        self.deadline = None
        self.seen = False

    def bind(self):
        if self.seconds and self.deadline is None and not self.seen:
            self.deadline = time.monotonic() + self.seconds

    def observe(self):
        self.seen = True
        self.deadline = None

    def check(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise ProviderStalled(self.seconds)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def _metadata_io(operation):
    """Bounded retry for transient Windows sharing failures during publication.

    Windows readers can briefly reject open/replace while another handle holds
    the file. Keep the atomic rename protocol; never retry JSON parse errors,
    missing files, unrelated I/O failures, or POSIX permission errors.
    """
    for delay in (0.01, 0.02, 0.04, 0.08, 0.16, None):
        try:
            return operation()
        except PermissionError as exc:
            if (sys.platform != "win32" or delay is None
                    or getattr(exc, "winerror", None) not in (None, 5, 32, 33)):
                raise
            time.sleep(delay)


def _atomic_write(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        _metadata_io(lambda: os.replace(name, path))
    finally:
        if os.path.exists(name):
            os.unlink(name)


def atomic_json(path, value):
    _atomic_write(Path(path), encode(value).encode("utf-8"))


def read_json(path):
    path = Path(path)
    return json.loads(_metadata_io(lambda: path.read_text(encoding="utf-8-sig")))
