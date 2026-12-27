"""One authenticated JSON exchange per loopback connection. No shell or pickle."""
from __future__ import annotations

import contextlib
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading

from common import VERSION, WorkflowError, _metadata_io, now, read_json

LIMIT = 8 * 1024 * 1024


def _private_windows_file(path):
    """Give only the current token's user and its restricting SIDs access.

    Sandbox tokens must pass *both* ACL checks. A 0700 directory alone can
    exclude the creating process on Windows, and chmod(0600) does not set ACLs.
    """
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt

    kernel = c.WinDLL("kernel32", use_last_error=True)
    adv = c.WinDLL("advapi32", use_last_error=True)
    token = w.HANDLE()
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.LocalFree.argtypes = [c.c_void_p]
    adv.GetTokenInformation.argtypes = [w.HANDLE, w.DWORD, c.c_void_p, w.DWORD, c.POINTER(w.DWORD)]
    adv.ConvertSidToStringSidW.argtypes = [c.c_void_p, c.POINTER(w.LPWSTR)]

    class Entry(c.Structure):
        _fields_ = [("sid", c.c_void_p), ("flags", w.DWORD)]

    class Groups(c.Structure):
        _fields_ = [("count", w.DWORD), ("entries", Entry * 1)]

    def sids(kind):
        size = w.DWORD()
        adv.GetTokenInformation(token, kind, None, 0, c.byref(size))
        data = c.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, kind, data, size, c.byref(size)):
            raise c.WinError(c.get_last_error())
        if kind == 1:  # TokenUser
            entries = [Entry.from_buffer(data)]
        else:  # TokenRestrictedSids
            count = w.DWORD.from_buffer(data).value
            entries = (Entry * count).from_buffer(data, Groups.entries.offset) if count else []
        for entry in entries:
            string = w.LPWSTR()
            if not adv.ConvertSidToStringSidW(entry.sid, c.byref(string)):
                raise c.WinError(c.get_last_error())
            value = string.value
            kernel.LocalFree(string)
            yield value

    if not adv.OpenProcessToken(w.HANDLE(-1), 8, c.byref(token)):
        raise c.WinError(c.get_last_error())
    try:
        # Restricted tokens can include Everyone and a logon group. Never
        # grant those principals access to a secret. Use only a sandbox SID.
        user = next(iter(sids(1)))
        sandbox = next((s for s in sids(11) if s.startswith("S-1-5-21-") and s != user), None)
        acl = f"D:P(A;;FA;;;{user})" + (f"(A;;FA;;;{sandbox})" if sandbox else "")
    finally:
        kernel.CloseHandle(token)
    desc = c.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(acl, 1, c.byref(desc), None):
        raise c.WinError(c.get_last_error())
    class Attributes(c.Structure):
        _fields_ = [("size", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]

    try:
        attrs = Attributes(c.sizeof(Attributes), desc, False)
        kernel.CreateFileW.restype = w.HANDLE
        handle = kernel.CreateFileW(str(path), 0x40000000, 0, c.byref(attrs), 1, 0x80, None)
        if handle == w.HANDLE(-1).value:
            raise c.WinError(c.get_last_error())
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    finally:
        kernel.LocalFree(desc)


def private_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        name = path.parent / secrets.token_hex(16)
        fd = _private_windows_file(name)
    else:
        fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(wire(obj))
            f.flush()
            os.fsync(f.fileno())
        _metadata_io(lambda: os.replace(name, path))
    finally:
        Path(name).unlink(missing_ok=True)


def detach(script, *args, env=None):
    command = [sys.executable, "-B", "-X", "utf8", str(script), *map(str, args)]
    opts = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, env=env)
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x8  # DETACHED_PROCESS
        try:
            child = subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **opts)
        except OSError:
            child = subprocess.Popen(command, creationflags=flags, **opts)
    else:
        child = subprocess.Popen(command, start_new_session=True, **opts)
    # Reap POSIX children even if the client stays connected for days.
    threading.Thread(target=child.wait, daemon=True).start()
    return child


def wire(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode()


def receive(file):
    raw = file.readline(LIMIT + 1)
    if not raw.endswith(b"\n") or len(raw) > LIMIT:
        raise OSError("Closed or oversized bridge frame")
    msg = json.loads(raw)
    if not isinstance(msg, dict):
        raise ValueError("Expected IPC object")
    return msg


def connect(info):
    return socket.create_connection(("127.0.0.1", info["port"]), timeout=1)


def exchange(sock, info, method, params, timeout=165):
    with sock:
        sock.settimeout(timeout)
        sock.sendall(wire({"token": info["token"], "method": method, "params": params}))
        with sock.makefile("rb") as stream:
            reply = receive(stream)
    if "error" in reply:
        raise (ValueError if reply.get("invalid") else OSError)(reply["error"])
    return reply["result"]


def call(path, method, params, timeout=165):
    info = read_json(path)
    return exchange(connect(info), info, method, params, timeout)


class Handler(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        try:
            req = receive(self.rfile)
            token = req.get("token")
            if not isinstance(token, str) or not hmac.compare_digest(token.encode(), self.server.token.encode()):
                raise ValueError("Invalid bridge token")
            params = req.get("params", {})
            if not isinstance(params, dict):
                raise ValueError("Invalid parameters")
            self.connection.settimeout(None)
            result = self.server.dispatch(req.get("method"), params, self.connection)
            reply = wire({"result": result})
            if len(reply) > LIMIT:
                raise ValueError("Response too large")
        except (WorkflowError, ValueError, TypeError, KeyError) as exc:
            reply = wire({"invalid": True, "error": str(exc)})
        except Exception as exc:
            reply = wire({"error": str(exc) or type(exc).__name__})
        with contextlib.suppress(OSError):
            self.wfile.write(reply)


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, path, dispatch):
        super().__init__(("127.0.0.1", 0), Handler)
        self.dispatch = dispatch
        self.path = path
        self.token = secrets.token_hex(32)
        self.info = dict(pid=os.getpid(), port=self.server_address[1], token=self.token,
                         started_at=now(), version=VERSION)

    @contextlib.contextmanager
    def running(self):
        with self:
            private_json(self.path, self.info)
            thread = threading.Thread(target=self.serve_forever, args=(.05,), daemon=True)
            thread.start()
            try:
                yield self
            finally:
                self.path.unlink(missing_ok=True)
                self.shutdown()
                thread.join()
