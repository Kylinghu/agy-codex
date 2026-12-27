"""Workspace discovery, content snapshots and per-worktree writer leases."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import socket
import stat
import subprocess

from common import WorkflowError, atomic_json, now, read_json
from platform_windows import (
    _lock_is_free, hidden_subprocess_kwargs, pid_alive, plugin_state_root, worktree_lock,
)


def git(repo, *args, allowed=(0,), input_bytes=None):
    env = os.environ.copy()
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    p = subprocess.run(["git", "-c", "core.quotepath=false", "-C", str(repo), *args],
                       input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=60,
                       **hidden_subprocess_kwargs())
    if p.returncode not in allowed:
        raise WorkflowError(p.stderr.decode("utf-8", "replace").strip() or f"git failed: {args[0]}")
    return p.stdout


def _mutex_base():
    """Stable host-local mutex root, independent of AGY_CODEX_STATE_DIR."""
    override = os.environ.get("AGY_CODEX_MUTEX_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".gemini" / "config" / "agy-codex" / "mutex").resolve()


def norm_path_key(path):
    resolved = str(Path(path).resolve())
    return os.path.normcase(resolved)


def _norm_parts(path):
    return Path(norm_path_key(path)).parts


def paths_overlap(a, b):
    """True if path a and path b are equal or one is an ancestor of the other (by components)."""
    pa, pb = _norm_parts(a), _norm_parts(b)
    if not pa or not pb:
        return False
    n = min(len(pa), len(pb))
    return pa[:n] == pb[:n]


@dataclass(frozen=True)
class Workspace:
    cwd: Path
    root_path: Path
    git_dir: Path | None
    state_dir: Path
    lock_path: Path
    workspace_key: str
    is_git: bool
    worktree_path: str | None = None
    base_commit: str | None = None
    branch: str | None = None


def _head(root):
    # --quiet returns 1 on an unborn branch without printing an ambiguous "HEAD".
    return git(root, "rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1)).decode().strip() or None


def resolve_workspace(cwd=".", *, worktree=None):
    """Select an existing worktree without changing any refs or Git metadata."""
    candidate = Path(cwd).expanduser().resolve()
    if worktree is not None:
        candidate = (candidate / Path(worktree).expanduser()).resolve()
    if not candidate.is_dir():
        raise WorkflowError(f"Workspace directory does not exist: {candidate}")
    try:
        repo = Path(os.fsdecode(git(candidate, "rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve()
        if worktree is not None and repo != candidate:
            raise WorkflowError(f"--worktree must name the root of an existing Git worktree: {repo}")
        gitdir = Path(os.fsdecode(git(repo, "rev-parse", "--absolute-git-dir").rstrip(b"\n"))).resolve()
        state_dir = gitdir / "superagent"
        key = "git:" + hashlib.sha256(norm_path_key(gitdir).encode("utf-8")).hexdigest()[:16]
        branch = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", allowed=(0, 1))
        return Workspace(
            cwd=candidate, root_path=repo, git_dir=gitdir,
            state_dir=state_dir, lock_path=state_dir / "worktree.lock",
            workspace_key=key, is_git=True, worktree_path=str(repo),
            base_commit=_head(repo), branch=os.fsdecode(branch.rstrip(b"\n")) or None,
        )
    except WorkflowError as exc:
        if worktree is not None or "not a git repository" not in str(exc).lower():
            raise WorkflowError(f"Cannot inspect Git workspace {candidate}: {exc}") from exc
        path_hash = hashlib.sha256(norm_path_key(candidate).encode("utf-8")).hexdigest()[:16]
        state_dir = plugin_state_root() / "workspaces" / path_hash
        lock_path = _mutex_base() / "locks" / f"{path_hash}.lock"
        return Workspace(
            cwd=candidate, root_path=candidate, git_dir=None,
            state_dir=state_dir, lock_path=lock_path,
            workspace_key="dir:" + path_hash, is_git=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkflowError(f"Cannot run Git for workspace {candidate}: {exc}") from exc


def thread_cwd_matches_workspace(ws, thread_cwd):
    """Verify a native Thread's recorded cwd belongs to this workspace (Git worktree or exact non-Git root)."""
    if not isinstance(thread_cwd, str) or not thread_cwd.strip():
        return False
    tcwd = Path(thread_cwd).expanduser().resolve()
    if ws.is_git:
        if tcwd.exists():
            try:
                top = Path(git(tcwd, "rev-parse", "--show-toplevel").decode().strip()).resolve()
                return norm_path_key(top) == norm_path_key(ws.root_path)
            except (WorkflowError, OSError, subprocess.SubprocessError):
                return False
        # If the historical subdir was later deleted, fall back to component containment inside ws.root_path.
        rp, tp = _norm_parts(ws.root_path), _norm_parts(tcwd)
        return bool(rp) and len(tp) >= len(rp) and tp[:len(rp)] == rp
    return norm_path_key(tcwd) == norm_path_key(ws.root_path)


def _persist_workspace_meta(ws):
    if not ws.is_git:
        atomic_json(ws.state_dir / "workspace.json", {
            "schema_version": 1,
            "workspace_key": ws.workspace_key,
            "cwd": str(ws.root_path),
            "norm_cwd": norm_path_key(ws.root_path),
            "is_git": False,
        })


def resolve_read_only_dirs(ws, values):
    directories = {}
    for value in values:
        try:
            path = (ws.cwd / Path(value).expanduser()).resolve(strict=True)
            if not path.is_dir():
                raise NotADirectoryError(str(path))
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkflowError(f"--ro-dir must name an existing directory: {value} ({exc})") from exc
        if paths_overlap(path, ws.root_path):
            raise WorkflowError(f"--ro-dir must be outside, and must not contain, the workspace: {path}")
        directories.setdefault(norm_path_key(path), str(path))
    return list(directories.values())


def delta_files(before, after):
    """Only on-disk changes belong in a workspace delta; staging has its own fingerprint."""
    if before is None or after is None:
        return []
    old, new = before["files"], after["files"]
    return sorted(p for p in old.keys() | new.keys()
                  if p not in old or p not in new or old[p] != new[p])


@contextlib.contextmanager
def acquire_writer_lease(ws, run_id, *, sandbox="workspace-write"):
    """Atomic single-writer lease across Git and non-Git workspaces, guarding ancestor/descendant overlap."""
    if sandbox == "read-only":
        yield
        return
    reg_root = _mutex_base()
    reg_lock = reg_root / "registry.lock"
    reg_file = reg_root / "active-writers.json"
    host = socket.gethostname()
    with contextlib.ExitStack() as held:
        with worktree_lock(reg_lock, wait_seconds=5.0):
            registry = read_json(reg_file) if reg_file.exists() else {}
            if not isinstance(registry, dict):
                raise WorkflowError(f"Invalid writer registry: {reg_file}")
            for key, entry in list(registry.items()):
                if not isinstance(entry, dict) or not entry.get("root_path"):
                    raise WorkflowError(f"Invalid writer lease in {reg_file}: {key}")
                if (entry.get("host") == host and not pid_alive(entry.get("pid"))
                        and entry.get("lock_path") and _lock_is_free(entry["lock_path"])):
                    del registry[key]
                    continue
                if paths_overlap(ws.root_path, entry["root_path"]):
                    raise WorkflowError(
                        f"Overlapping workspace already has an active writer "
                        f"({entry.get('run_id') or key} at {entry['root_path']})."
                    )

            held.enter_context(worktree_lock(ws.lock_path))
            registry[ws.workspace_key] = {
                "workspace_key": ws.workspace_key,
                "root_path": str(ws.root_path),
                "lock_path": str(ws.lock_path),
                "run_id": run_id,
                "pid": os.getpid(),
                "host": host,
                "is_git": ws.is_git,
                "started_at": now(),
            }
            atomic_json(reg_file, registry)

        try:
            yield
        finally:
            with worktree_lock(reg_lock, wait_seconds=5.0):
                registry = read_json(reg_file)
                if registry.get(ws.workspace_key, {}).get("run_id") == run_id:
                    del registry[ws.workspace_key]
                    atomic_json(reg_file, registry)


def _dirty_records(root):
    records = iter(git(root, "status", "--porcelain=v1", "-z", "-uall", "--no-renames").split(b"\0"))
    for record in records:
        if not record:
            break
        status, path = record[:2], os.fsdecode(record[3:])
        yield path, status


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.digest()


@lru_cache(maxsize=65536)
def _clean_digest(path, index_entry, metadata):
    # Cache only unchanged Git files. Dirty and untracked files are always read.
    return _digest(path)


def _directory_files(ws):
    """Walk plain directories without entering nested Git metadata, links or our own state."""
    excluded = {ws.state_dir, plugin_state_root(), _mutex_base()}
    pending = [ws.root_path]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                if entry.name == ".git" or path in excluded:
                    continue
                if (entry.is_dir(follow_symlinks=False) and
                        not getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                        & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    pending.append(path)
                else:
                    yield path.relative_to(ws.root_path).as_posix()


def _disk_hash(path, clean_entry):
    meta = path.lstat()
    if stat.S_ISLNK(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return hashlib.sha256(b"link\0" + os.fsencode(os.readlink(path))).hexdigest()
    if not stat.S_ISREG(meta.st_mode):
        raise WorkflowError(f"Cannot fingerprint special file: {path}")
    if clean_entry:
        key = (meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns, meta.st_ino)
        digest = _clean_digest(path, clean_entry, key)
    else:
        digest = _digest(path)
    if os.name != "nt" and meta.st_mode & 0o111:
        digest = hashlib.sha256(b"exec\0" + digest).digest()
    return digest.hex()


def snapshot(ws):
    """Snapshot actual on-disk bytes independently of staging and Git clean filters."""
    head = index_hash = None
    tracked = {}
    dirty = set()
    if ws.is_git:
        head = _head(ws.root_path) or "unborn"
        index = git(ws.root_path, "ls-files", "--stage", "-z")
        index_hash = hashlib.sha256(index).hexdigest()
        for row in index.split(b"\0"):
            if row:
                entry, name = row.split(b"\t", 1)
                tracked[os.fsdecode(name)] = entry
        for name, status in _dirty_records(ws.root_path):
            dirty.add(name)
            if status in (b" D", b"AD", b"MD", b"TD"):
                # The parent may now be a symlink. Never follow it to a deleted child.
                tracked.pop(name, None)
            else:
                tracked[name] = None
        names = tracked
    else:
        names = _directory_files(ws)

    files = {}
    unavailable = []
    fingerprint = hashlib.sha256()
    for name in sorted(names):
        try:
            value = _disk_hash(ws.root_path / name, tracked.get(name))
        except (FileNotFoundError, NotADirectoryError):
            # Staged deletions and absent sparse checkout paths have no disk content.
            continue
        except (OSError, WorkflowError):
            unavailable.append(name)
            value = None
        files[name] = value
        if value:
            fingerprint.update(os.fsencode(name) + b"\0" + bytes.fromhex(value))
    return {
        "is_git": ws.is_git,
        "git_head": head,
        "index_sha256": index_hash,
        "worktree_fingerprint": None if unavailable else fingerprint.hexdigest(),
        "dirty_files": sorted(dirty),
        "files": files,
        "unavailable_files": unavailable,
        "worktree_path": ws.worktree_path,
        "base_commit": ws.base_commit,
        "branch": ws.branch,
        "captured_at": now(),
    }
