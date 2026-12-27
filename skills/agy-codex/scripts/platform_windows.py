"""Owned subprocess trees, OS file locks, Codex launchers and sandbox TEMP."""

from __future__ import annotations

import contextlib
import errno
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
import warnings

from common import Interrupted, WorkflowError, _atomic_write, _metadata_io, atomic_json, now


def current_codex_home():
    return str(Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).resolve())


def plugin_state_root():
    custom = os.environ.get("AGY_CODEX_STATE_DIR")
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".gemini" / "config" / "agy-codex").resolve()


def _is_windows():
    return os.name == "nt"


def hidden_subprocess_kwargs():
    """Keep background console tools out of the desktop. Detached owners use ipc.detach."""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if _is_windows() else {}


def resolve_codex_info(executable=None):
    """Resolve an approved launcher without recursively searching the disk."""
    def excluded(value):
        parts = str(value).replace("\\", "/").lower().split("/")
        return ".sandbox-bin" in parts or ".plugin-appserver" in parts

    def locate(value):
        return shutil.which(value) or (str(Path(value).expanduser()) if Path(value).expanduser().is_file() else None)

    found, source = None, None
    if executable:
        found, source = locate(executable), "explicit"
        if not found:
            raise WorkflowError(f"Explicit Codex launcher not found: {executable}")
    else:
        for name in ("AGY_CODEX_EXE", "CODEX_CLI_PATH"):
            value = os.environ.get(name)
            if value and not excluded(value):
                found = locate(value)
                if found:
                    source = name
                    break
        if not found:
            candidate = shutil.which("codex")
            if candidate and not excluded(candidate):
                found, source = candidate, "PATH"
        if not found and _is_windows():
            local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
            apps = local / "Microsoft" / "WindowsApps"
            candidates = []
            try:
                candidates = list(apps.glob("OpenAI.Codex*/app/resources/codex.exe"))
            except OSError:
                pass
            if not candidates:
                try:
                    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                        "Get-AppxPackage -Name OpenAI.Codex | Select-Object -ExpandProperty InstallLocation"],
                        capture_output=True, text=True, timeout=5, check=False, **hidden_subprocess_kwargs())
                    candidates = [Path(line.strip()) / "app" / "resources" / "codex.exe"
                                  for line in result.stdout.splitlines() if line.strip()]
                except (OSError, subprocess.SubprocessError):
                    pass
            def version(path):
                version_dir = path.parent.parent.parent if path.parent.name.lower() == "resources" else path.parent
                values = re.findall(r"\d+", version_dir.name)
                try:
                    stamp = path.stat().st_mtime
                except OSError:
                    stamp = 0
                return (tuple(int(x) for x in values), stamp)
            candidates = sorted((p for p in candidates if p.is_file() and not excluded(p)), key=version, reverse=True)
            if candidates:
                found, source = str(candidates[0]), "WindowsApps"
            else:
                candidates = sorted((p for p in (local / "OpenAI" / "Codex" / "bin").glob("*/codex.exe")
                                     if p.is_file() and not excluded(p)), key=version, reverse=True)
                if candidates:
                    found, source = str(candidates[0]), "LOCALAPPDATA"
    if not found:
        raise WorkflowError("Codex CLI not found; checked --codex, AGY_CODEX_EXE, CODEX_CLI_PATH, PATH, WindowsApps and LOCALAPPDATA. Set --codex or AGY_CODEX_EXE, or add Codex to PATH.")
    path = Path(found).resolve()
    diagnostic = None
    if os.name == "nt" and source == "WindowsApps" and not (path.parent / "codex-code-mode-host.exe").is_file():
        diagnostic = "Desktop launcher is missing sibling codex-code-mode-host.exe."
    if os.name == "nt" and path.suffix.lower() in {".cmd", ".bat", ".ps1"}:
        js = path.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        node = shutil.which("node")
        if js.is_file() and node:
            return {"launcher": [node, str(js)], "path": str(path), "source": source, "diagnostic": diagnostic}
        raise WorkflowError("Found a Windows shell shim, but not its standard npm codex.js launcher. "
                            "Use --codex with a native codex.exe, or repair the npm installation.")
    return {"launcher": [str(path)], "path": str(path), "source": source, "diagnostic": diagnostic}


def resolve_codex(executable=None):
    """Do not pass user prompts through a Windows command shell."""
    return resolve_codex_info(executable)["launcher"]


def pid_alive(pid, process_group=False):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # Unknown/access denied is treated as live.
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        if process_group:
            os.killpg(pid, 0)
        else:
            os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_process(p):
    """Stop an owned group, including descendants after the leader has exited."""
    if os.name == "nt":
        job = getattr(p, "_superagent_job", None)
        if job:
            job.close()
        elif p.poll() is None:
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, **hidden_subprocess_kwargs())
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGTERM)
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        # The leader may already have exited; SIGKILL still targets surviving descendants.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
    p.wait(timeout=15)


def gated_command(argv):
    """Only the gate skips site setup. The worker inherits its normal Python environment."""
    return [sys.executable, "-B", "-S", str(Path(__file__).resolve()), "_child-gate",
            json.dumps(list(map(os.fspath, argv)))]


def launch_gate(argv):
    """Wait until the Windows parent has assigned this process to its Job Object."""
    if os.read(0, 1) != b"1":
        return 125
    # Unbuffered os.read above consumes only the gate byte. The real command receives
    # the remaining stdin bytes intact and inherits the already-associated job.
    # A second hidden console does not implicitly inherit the gate's redirected pipes.
    return subprocess.call(argv, stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
                           **hidden_subprocess_kwargs())


class WindowsJob:
    """Keep the entire Windows worker tree owned by this process."""
    def __init__(self, p):
        import ctypes
        from ctypes import wintypes as w
        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]
        class IO(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]
        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        kernel.CreateJobObjectW.restype = w.HANDLE
        kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        kernel.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        kernel.CloseHandle.argtypes = [w.HANDLE]
        self.kernel, self.handle = kernel, kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise WorkflowError("Windows could not create an owned process job.")
        limits = Extended()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)) or not kernel.AssignProcessToJobObject(self.handle, w.HANDLE(int(p._handle))):
            error = ctypes.get_last_error()
            self.close()
            raise WorkflowError(f"Windows process-tree containment failed (error {error}); worker stopped.")

    def close(self):
        if self.handle:
            self.kernel.TerminateJobObject(self.handle, 1)
            self.kernel.CloseHandle(self.handle)
            self.handle = None


@contextlib.contextmanager
def worktree_lock(path, *, wait_seconds=0.0):
    """Advisory OS file lock. Non-blocking by default; optional bounded wait for short locks."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            f.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise WorkflowError("This worktree already has an active writer; no second worker was started.") from exc
                time.sleep(0.02)
        try:
            # Both file locks and Windows byte-range locks can extend past
            # EOF. Only the winner may initialize a newly-created lock file.
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b"0")
                f.flush()
            yield
        finally:
            if os.name == "nt":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


def _lock_is_free(path):
    path = Path(path)
    if not path.exists():
        return True
    try:
        with worktree_lock(path):
            return True
    except (WorkflowError, OSError):
        return False


def run_process(cwd, argv, prompt, stdout_path, stderr_path, *,
                on_line=None, on_pid=None, timeout=900, cancel=None, extra_env=None, check=None):
    """Run an owned child process tree with Windows Job containment or POSIX process group."""
    if cancel is not None and cancel.is_set():
        raise Interrupted("Execution was canceled before process startup; inspect saved state before continuing.")
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        env.update(extra_env)
    opts = hidden_subprocess_kwargs()
    if os.name == "nt":
        opts["creationflags"] |= subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        opts["start_new_session"] = True
    q = queue.Queue()
    Path(stdout_path).parent.mkdir(parents=True, exist_ok=True)
    Path(stderr_path).parent.mkdir(parents=True, exist_ok=True)
    with Path(stdout_path).open("wb") as out, Path(stderr_path).open("wb") as err:
        gated = os.name == "nt"
        launch_argv = gated_command(argv) if gated else argv
        p = subprocess.Popen(
            launch_argv, cwd=cwd, env=env,
            stdin=subprocess.PIPE if prompt is not None or gated else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=err, **opts,
        )
        t = None
        writer = None
        group_stopped = False
        try:
            if os.name == "nt":
                p._superagent_job = WindowsJob(p)
            if on_pid:
                on_pid(p.pid, True)
            def reader():
                try:
                    for line in iter(p.stdout.readline, b""):
                        q.put(line)
                finally:
                    q.put(None)
            t = threading.Thread(target=reader, daemon=True)
            t.start()
            if prompt is not None or gated:
                def send_input():
                    try:
                        p.stdin.write((b"1" if gated else b"") + (prompt or "").encode("utf-8"))
                        p.stdin.close()
                    except (BrokenPipeError, OSError, ValueError):
                        pass
                writer = threading.Thread(target=send_input, daemon=True)
                writer.start()
            deadline = time.monotonic() + (timeout or 900)
            stream_done = False
            while not stream_done or p.poll() is None:
                if cancel is not None and cancel.is_set():
                    raise Interrupted("Worker was canceled; inspect saved state to resume its Session.")
                if time.monotonic() > deadline:
                    raise Interrupted("Process timeout; the owned process tree was stopped. Inspect saved state to continue.")
                if p.poll() is not None and not group_stopped:
                    stop_process(p)
                    group_stopped = True
                try:
                    line = q.get(timeout=0.15)
                except queue.Empty:
                    if check and p.poll() is None:
                        check()
                    continue
                if line is None:
                    stream_done = True
                else:
                    out.write(line)
                    out.flush()
                    if on_line:
                        on_line(line)
                    if check and p.poll() is None:
                        check()
            return p.wait()
        finally:
            if not group_stopped:
                stop_process(p)
            if t:
                t.join(timeout=2)
            if writer:
                writer.join(timeout=2)
            p.stdout.close()
            if p.stdin and not p.stdin.closed:
                p.stdin.close()
            if on_pid:
                on_pid(p.pid, False)


def _materialize_temp_acl_shim():
    source = Path(__file__).resolve().parent / "_win_sandbox_site" / "sitecustomize.py"
    contents = _metadata_io(source.read_bytes)
    # Older in-place installs can retain ACLs that prevent the sandbox from reading the plugin.
    shim = plugin_state_root() / "win-sandbox-site" / source.name

    def is_current():
        try:
            return _metadata_io(shim.read_bytes) == contents
        except FileNotFoundError:
            return False

    if not is_current():
        with worktree_lock(shim.parent / ".publish.lock", wait_seconds=5.0):
            if not is_current():
                _atomic_write(shim, contents)
    return shim.parent


def isolated_temp_env(temp_dir, sandbox):
    if temp_dir is None:
        return None
    temp = str(temp_dir)
    env = dict.fromkeys(("TEMP", "TMP", "TMPDIR"), temp)
    if (os.name == "nt" and sandbox == "workspace-write"
            and os.environ.get("AGY_CODEX_DISABLE_TEMP_ACL_SHIM") != "1"):
        shim_dir = _materialize_temp_acl_shim()
        # A nested Run can inherit another copy of our shim. Chaining the
        # two copies would make each import the other as sitecustomize.
        exclude = {shim_dir}
        if parent := os.environ.get("AGY_CODEX_SANDBOX_TEMP"):
            exclude.add(Path(parent).parent.parent / "win-sandbox-site")
        inherited = os.environ.get("PYTHONPATH", "").split(os.pathsep)
        env["PYTHONPATH"] = os.pathsep.join([str(shim_dir)] + [
            entry for entry in inherited if entry and Path(entry) not in exclude
        ])
        env["AGY_CODEX_SANDBOX_TEMP"] = temp
    return env


def _long_path(path):
    """Use the extended namespace for local drives and UNC paths without resolving links."""
    path = os.path.abspath(path)
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _rmtree_force(path):
    """Remove an owned scratch directory, reporting any residue to the caller."""
    root = _long_path(path)
    first_error = None

    def failed(func, name, info):
        nonlocal first_error
        error = info[1]
        if isinstance(error, FileNotFoundError):
            return
        if (os.name == "nt" and isinstance(error, PermissionError)
                and func in (os.unlink, os.remove, os.rmdir)):
            try:
                if not os.lstat(name).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    os.chmod(name, stat.S_IREAD | stat.S_IWRITE)
                    func(name)
                    return
            except OSError:
                first_error = first_error or type(error).__name__
                return
        first_error = first_error or type(error).__name__

    try:
        shutil.rmtree(root, onerror=failed)
    except FileNotFoundError:
        pass
    except OSError as exc:
        first_error = first_error or type(exc).__name__

    # Do not follow a link if the sandbox replaced the directory during teardown.
    pending = [root]
    count = 0
    while pending:
        directory = pending.pop()
        try:
            meta = os.lstat(directory)
            if (stat.S_ISDIR(meta.st_mode) and
                    not getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                with os.scandir(directory) as entries:
                    pending.extend(entry.path for entry in entries)
            count += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            first_error = first_error or type(exc).__name__
            count += 1
    return {"cleanup_status": "residual" if count else "cleaned",
            "residual_count": count, "first_error_type": first_error}


@contextlib.contextmanager
def isolated_temp_dir(run_id, *, sandbox="workspace-write", enabled=None, cleanup=None):
    """Yield a fresh short scratch path. Populate cleanup even on exceptional exit."""
    if enabled is None:
        enabled = os.name == "nt" and sandbox == "workspace-write"
    if not enabled:
        if cleanup is not None:
            cleanup.update(cleanup_status="disabled", residual_count=0, first_error_type=None)
        yield None
        return

    base = plugin_state_root() / "run-temp"
    directory = base / uuid.uuid4().hex[:10]
    directory.mkdir(parents=True)
    if cleanup is not None:
        cleanup.update(temp_dir=str(directory), cleanup_status="pending")
    try:
        atomic_json(directory / ".owner.json", {
            "host": socket.gethostname(), "pid": os.getpid(), "run_id": run_id, "started_at": now(),
        })
        yield directory
    finally:
        result = _rmtree_force(directory)
        try:
            base.rmdir()
        except OSError as exc:
            if exc.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
                result["first_error_type"] = result["first_error_type"] or type(exc).__name__
        if cleanup is not None:
            cleanup.update(result)
        elif result["residual_count"] or result["first_error_type"]:
            warnings.warn(f"Sandbox TEMP cleanup for {directory}: {result}", RuntimeWarning)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "_child-gate":
    raise SystemExit(launch_gate(json.loads(sys.argv[2])))
