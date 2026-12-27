"""One projection for live progress, recovery evidence and offline RPC replay."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import re
import threading
import time

from common import WorkflowError, atomic_json, now
from config import EFFORT_TIMEOUTS
from routing import _rates, quota_status, resolve_context_window

TAIL_BYTES = 4096
PERSIST_SECONDS = 2
CLI_THROTTLE_SECONDS = 3


_WORD = re.compile(r'''"([^"]+)"|'([^']+)'|([^\s;"'|&]+)''')
_SETUP = re.compile(
    r'''(?:\$(?:env:)?\w+\s*=|\[Console\]::\w+\s*=|(?:cd|set-location|set|chcp)\s+)'''
    r'''(?:[^;"'&\n]|"[^"]*"|'[^']*')*(?:;|&&?|\n)\s*''', re.I)
_SHELL = {"pwsh": r"-(?:command|c)", "powershell": r"-(?:command|c)",
          "cmd": r"/c", "bash": r"-l?c", "sh": r"-l?c"}
SPAWN_EFFORTS = frozenset(EFFORT_TIMEOUTS) | {"none", "minimal", "unknown"}


def _summary(command):
    """Read only command positions. Never search arbitrary argument strings for tools."""
    text = (command or "").strip()[:4096]
    for _ in range(4):
        while setup := _SETUP.match(text):
            text = text[setup.end():]
        text = text.removeprefix("&").lstrip()
        # Some RPC renderers join argv without quoting the PowerShell installation path.
        text = re.sub(r"^[A-Z]:\\Program Files(?: \(x86\))?\\PowerShell\\[\w.-]+\\(?=pwsh\.exe\s)",
                      "", text, flags=re.I)
        first = _WORD.match(text)
        if not first or "=" in first[first.lastindex] or "://" in first[first.lastindex]:
            return "[command]"
        program = re.split(r"[/\\]", first[first.lastindex])[-1]
        if not re.fullmatch(r"[\w.+-]{1,80}", program):
            return "[command]"
        tool = program.lower().removesuffix(".exe").removesuffix(".cmd")
        args = text[first.end():].lstrip()
        if tool not in _SHELL:
            break
        wrapper = re.match(r"(?:(?:-no\w+|-executionpolicy\s+\w+|/[ds])\s+)*"
                           + _SHELL[tool] + r"\s+", args, re.I)
        if not wrapper:
            break
        text = args[wrapper.end():].strip()
        if len(text) > 1 and text[0] in "'\"" and text[-1] == text[0]:
            text = text[1:-1].strip()
    if tool == "cargo" and re.match(r"test\b", args):
        return "cargo test"
    if tool in ("npm", "npx", "pnpm", "yarn", "bun", "uv"):
        runner = re.match(r"(?:(?:run|exec)\s+)?(vitest|pytest|jest|playwright|test)\b", args)
        if runner:
            return tool + " test" if runner[1] == "test" else runner[1]
    if re.fullmatch(r"python[\d.]*|py|node|bash|pwsh|powershell", tool):
        args = re.sub(r"^(?:(?:-[BIuO]+|-3[\d.]*|-File)\s+)*", "", args)
        module = re.match(r"-m\s+([\w.]{1,80})(?=\s|$)", args)
        if module:
            return f"{tool} -m {module[1]}"
        script = _WORD.match(args)
        if script and "://" not in script[script.lastindex]:
            name = re.split(r"[/\\]", script[script.lastindex])[-1]
            if re.fullmatch(r"[\w.-]{1,96}\.(?:py|[cm]?js|sh|ps1)", name, re.I):
                return f"{tool} {name}"
    return tool if tool in ("pytest", "git", "rg", "vitest") else program


def _role(prompt):
    """Accept a role label at the start only, never free-form task text."""
    if not isinstance(prompt, str):
        return None
    match = re.match(
        r"^\s*(?:你是|你负责|角色\s*[:：]|role\s*:|you are(?: the)?)?\s*[\[【*]*"
        r"([A-Za-z]{2,18}|[\u4e00-\u9fff]{2,8})(?=[\]】*·:：，,。]|$|\s*(?:[·:：—-]|负责|子?代理|agent\b|worker\b))",
        prompt[:128], re.I)
    if match and not re.search(r"secret|password|token|key|密钥|密码", match[1], re.I):
        return match[1]
    return None


def _tail(text):
    return text[-TAIL_BYTES:].encode("utf-8", "replace")[-TAIL_BYTES:]


class Activity:
    """Feed native RPC notifications, exec JSONL events or host stage/heartbeat facts.

    A Turn finishing does not finish the Run. Only finish() freezes elapsed times
    and moves open commands to the unresolved list.
    """

    def __init__(self, path=None, run_id=None, *, stream=None, mode="stages",
                 primary_thread_id=None, timeout=None, throttle_seconds=CLI_THROTTLE_SECONDS):
        if mode not in ("stages", "detailed", "quiet"):
            raise WorkflowError("progress must be stages, detailed or quiet.")
        self.path = Path(path) if path else None
        self.run_id = run_id
        self.primary_thread_id = primary_thread_id
        self.timeout = timeout
        self.mode = mode
        self.stream = stream if mode != "quiet" else None
        self.throttle_seconds = throttle_seconds
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._event_ms = None
        self._ended = None
        self._status = None
        self._last_emit = self._last_write = float("-inf")
        self._signature = None
        self._facts = {"stage": "worker", "last_event_at": None, "last_snapshot_at": None,
                       "context": None, "quota": None}
        self._rates = None
        self._files = {}
        self._agents = {}
        self._spawns = {}
        self._peak = 0
        self._open = {}
        self._closed = set()
        self._counts = Counter()
        self._failures = Counter()
        self._failed_at = {}
        self._since_failure = Counter()
        self._recent = {}
        self._last_failure = None

    def _agent(self, tid, status=None, **details):
        if not tid or tid == self.primary_thread_id:
            return
        agent = self._agents.setdefault(tid, {"thread_id": tid, "status": "active"})
        if status in ("pendingInit", "running", "inProgress"):
            agent["status"] = "active"
        elif status in ("completed", "failed"):
            agent["status"] = status
        elif status in ("errored", "notFound", "interrupted", "shutdown"):
            if agent["status"] != "completed" or status != "shutdown":
                agent["status"] = "failed"
        agent.update({key: val for key, val in details.items() if val is not None})
        self._peak = max(self._peak, sum(a["status"] == "active" for a in self._agents.values()))

    def _collab(self, sender, item):
        spawn = item.get("tool") == "spawnAgent"
        receivers = item.get("receiverThreadIds") or []
        states = item.get("agentsStates") or {}
        failed = item.get("status") in ("failed", "interrupted")
        if spawn and failed and not receivers and not states:
            # Failed spawns have no receiver thread. Keep them out of live concurrency.
            key = (sender, item.get("id"))
            self._agents[key] = {"thread_id": None, "parent_thread_id": sender,
                                 "spawn_item_id": item.get("id"), "status": "failed"}
        for tid in dict.fromkeys([*receivers, *states]):
            status = (states.get(tid) or {}).get("status")
            if spawn:
                effort = item.get("reasoningEffort")
                if tid and tid != self.primary_thread_id:
                    if failed:
                        self._spawns.pop(tid, None)
                    elif isinstance(effort, str) and effort in SPAWN_EFFORTS:
                        self._spawns[tid] = effort
                    else:
                        self._spawns.setdefault(tid, "unknown")
                self._agent(tid, "failed" if failed else status, parent_thread_id=sender,
                            spawn_item_id=item.get("id"), model=item.get("model"),
                            effort=self._spawns.get(tid), role=_role(item.get("prompt")))
            elif status or tid in self._agents:
                self._agent(tid, status)

    def _command(self, tid, item, done, tick):
        name = _summary(item.get("command"))
        iid = item.get("id") or item.get("item_id")
        if not iid:  # Older exec progress callbacks omit item IDs.
            if done:
                iid = next((i for (t, i), cmd in self._open.items()
                            if t == tid and (cmd["command"] == name or not item.get("command"))), None)
            iid = iid or f"exec-{len(self._open) + len(self._closed)}"
        key = tid, iid
        if key in self._closed:
            return
        if key not in self._open:
            self._agent(tid)
            self._counts[tid] += 1
            self._open[key] = {"thread_id": tid, "item_id": iid, "command": name,
                               "start": tick, "start_ms": self._event_ms, "tail": b""}
        if not done:
            return
        self._closed.add(key)
        cmd = self._open.pop(key)
        code = item.get("exitCode", item.get("exit_code"))
        failed = code not in (None, 0) or item.get("status") in ("failed", "declined", "interrupted")
        report = self._report(cmd, tick, code, item.get("durationMs", item.get("duration_ms")))
        self._recent[tid] = {k: report[k] for k in ("item_id", "command", "duration_ms", "exit_code")}
        if failed:
            output = item.get("aggregatedOutput") or item.get("aggregated_output")
            if output:
                report["output_tail"] = _tail(output).decode("utf-8", "ignore")
            self._failures[tid] += 1
            self._failed_at[tid] = self._event_ms / 1000 if self._event_ms is not None else time.time()
            self._since_failure[tid] = 0
            self._last_failure = report
        elif tid in self._failed_at and (code == 0 or item.get("status") == "completed"):
            self._since_failure[tid] += 1

    def _report(self, cmd, tick, code=None, duration=None):
        if duration is None:
            duration = int(1000 * (tick - cmd["start"]))
            if cmd["start_ms"] is not None and self._event_ms is not None:
                # Rapid offline replay must not collapse long-running commands to 0 ms.
                duration = max(duration, self._event_ms - cmd["start_ms"])
        return {"thread_id": cmd["thread_id"], "item_id": cmd["item_id"], "command": cmd["command"],
                "exit_code": code, "output_tail": cmd["tail"].decode("utf-8", "ignore"),
                "duration_ms": duration}

    def _observe(self, paths):
        for path in paths:
            if isinstance(path, str) and path:
                self._files.pop(path, None)
                self._files[path] = None

    def feed(self, event):
        with self._lock:
            if self._ended is not None:
                return
            self._event_ms = event.get("emittedAtMs")
            tick = time.monotonic()
            method = event.get("method") or event.get("type")
            params = event.get("params") or event
            tid = params.get("threadId") or params.get("thread_id") or self.primary_thread_id
            kind = event.get("kind")
            if method == "item/commandExecution/outputDelta":
                cmd = self._open.get((tid, params.get("itemId")))
                if cmd:
                    cmd["tail"] = (cmd["tail"] + _tail(params["delta"]))[-TAIL_BYTES:]
                    if self.path or self.stream is not None:
                        self._publish(tick, force=False)
                return
            if kind in ("stage", "heartbeat", "context", "quota", "snapshot"):
                for key in ("stage", "context", "quota", "last_snapshot_at"):
                    if key in event:
                        self._facts[key] = deepcopy(event[key])
                if "timeout_seconds" in event:
                    self.timeout = event["timeout_seconds"]
                if kind == "heartbeat":
                    self._facts["last_heartbeat_at"] = now()
            elif kind == "command":
                self._command(tid, event, event.get("completed"), tick)
            elif kind == "files":
                self._observe(event["paths"])
            elif method in ("thread/started", "thread.started"):
                if not self.primary_thread_id:
                    self.primary_thread_id = (params.get("thread") or {}).get("id") or tid
            elif method == "thread/status/changed":
                status = (params.get("status") or {}).get("type")
                # Idle can precede the very first Turn. Only a terminal Turn proves success.
                if not self.primary_thread_id or status not in ("active", "systemError"):
                    return
                self._agent(tid, "running" if status == "active" else "failed")
            elif method in ("turn/started", "turn/completed"):
                turn = params.get("turn") or {}
                if not self.primary_thread_id and method == "turn/started":
                    self.primary_thread_id = tid
                self._agent(tid, "running" if method == "turn/started" else turn.get("status"))
            elif method in ("item/started", "item/completed", "item.started", "item.completed"):
                item = params.get("item") or {}
                done = method.endswith("completed")
                item_type = item.get("type")
                if item_type in ("commandExecution", "command_execution"):
                    self._command(tid, item, done, tick)
                elif item_type in ("fileChange", "file_change"):
                    self._agent(tid)
                    for change in item.get("changes", []):
                        operation = change.get("kind")
                        self._observe([change.get("path")])
                        if isinstance(operation, dict):
                            self._observe([operation.get("movePath") or operation.get("move_path")])
                elif item_type == "collabAgentToolCall" and (done or item.get("receiverThreadIds")):
                    self._collab(item.get("senderThreadId") or tid, item)
                else:
                    return
            elif method == "thread/tokenUsage/updated" and tid != self.primary_thread_id:
                if not self.primary_thread_id:
                    return
                self._agent(tid)
            elif method == "thread/tokenUsage/updated":
                usage = params.get("tokenUsage") or {}
                tokens = (usage.get("last") or {}).get("inputTokens")
                window = resolve_context_window(usage, previous=self._facts["context"])
                size = window["model_context_window"]
                if type(tokens) is int and size:
                    self._facts["context"] = {**window, "last_input_tokens": tokens,
                                              "remaining_tokens": max(0, size - tokens),
                                              "estimated_utilization": tokens / size}
            elif method == "account/rateLimits/updated":
                self._rates = _rates(params, self._rates)
                self._facts["quota"] = {**quota_status(self._rates), "observed_at": time.time()}
            else:
                return
            if kind != "heartbeat":
                self._facts["last_event_at"] = now()
            self._publish(tick, force=kind in ("stage", "heartbeat"))

    def snapshot(self):
        with self._lock:
            return self._snapshot(time.monotonic())

    def _snapshot(self, tick):
        running = self._ended is None
        if not running:
            tick = self._ended
        elapsed = int(tick - self._started)
        pending = [self._report(cmd, tick) for cmd in self._open.values()]
        active = pending if running else []
        counts = Counter(cmd["thread_id"] for cmd in active)

        def stats(tid):
            return {"commands_total": self._counts[tid], "commands_running": counts[tid],
                    "commands_failed": self._failures[tid],
                    "last_failure_at": self._failed_at.get(tid),
                    "successes_since_failure": self._since_failure[tid],
                    "last_command": self._recent[tid].copy() if tid in self._recent else None}

        agents = [{**a, **stats(a["thread_id"])} for a in self._agents.values()
                  if a["thread_id"] is None or a["thread_id"] != self.primary_thread_id]
        statuses = Counter(a["status"] for a in agents)
        return {
            "schema_version": 2, "run_id": self.run_id, "display_mode": self.mode,
            "running": running, "result_status": self._status, "updated_at": now(),
            "elapsed_seconds": elapsed, **deepcopy(self._facts),
            "remaining_seconds": max(0, self.timeout - elapsed) if self.timeout is not None else None,
            "primary_thread": {"thread_id": self.primary_thread_id, **stats(self.primary_thread_id)},
            "agents": agents, "agents_active": statuses["active"], "agents_peak": self._peak,
            "spawn_efforts": dict(Counter(self._spawns.values())),
            "agents_completed": statuses["completed"], "agents_failed": statuses["failed"],
            "commands_total": len(self._closed) + len(pending), "commands_completed": len(self._closed),
            "commands_failed": self._failures.total(), "commands_running": len(active),
            "active_commands": active, "unresolved_commands": [] if running else pending,
            "last_failed_command": self._last_failure.copy() if self._last_failure else None,
            "observed_files": sorted(self._files), "recent_files": list(self._files)[-3:],
        }

    def finish(self, status):
        with self._lock:
            if self._ended is None:
                self._ended = time.monotonic()
                self._status = status
                self._facts["stage"] = status
                for agent in self._agents.values():
                    if agent["status"] == "active":
                        agent["status"] = "interrupted" if status == "interrupted" else "unknown"
                self._publish(self._ended, force=True)
            return self._snapshot(self._ended)

    def _publish(self, tick, *, force):
        persist = self.path and (force or tick - self._last_write >= PERSIST_SECONDS)
        stage = self._facts["stage"]
        final = self._ended is not None
        emit = self.stream is not None and (
            final or not self._signature or stage != self._signature[0] or
            (self.mode == "detailed" and tick - self._last_emit >= self.throttle_seconds))
        if not persist and not emit:
            return
        state = self._snapshot(tick)
        if persist:
            atomic_json(self.path, state)
            self._last_write = tick
        if emit:
            line = self._line(state)
            if final or self._signature != (stage, line):
                try:
                    print(line, file=self.stream, flush=True)
                except (OSError, UnicodeError):
                    self.stream = None
                self._last_emit = tick
                self._signature = stage, line

    def _line(self, state):
        label = state["result_status"] or state["stage"]
        prefix = f"agy-codex {self.run_id}" if self.run_id else "agy-codex"
        line = (f"[{prefix}] {label} ({state['elapsed_seconds']}s) | "
                f"cmds={state['commands_completed']}/{state['commands_total']}, "
                f"agents={state['agents_active']}/{len(state['agents'])}, "
                f"files={len(self._files)}")
        if state["unresolved_commands"]:
            line += f", unresolved={len(state['unresolved_commands'])}"
        if self.mode == "detailed":
            if state["active_commands"]:
                command = max(state["active_commands"], key=lambda cmd: cmd["duration_ms"])
                line += f", active={command['command']} ({command['duration_ms'] // 1000}s)"
            if state["agents_failed"]:
                line += f", agents_failed={state['agents_failed']}"
            if state["remaining_seconds"] is not None:
                line += f", remaining={state['remaining_seconds']}s"
            utilization = (state["context"] or {}).get("estimated_utilization")
            if utilization is not None:
                line += f", ctx={utilization:.0%}"
            used = (state["quota"] or {}).get("primary_used_percent")
            if used is not None:
                line += f", quota={used}%"
        return line
