"""Round-local deltas from the cumulative counters of each observed thread."""
from pathlib import Path
import time

from common import atomic_json, read_json

FIELDS = {"inputTokens": "input_tokens", "cachedInputTokens": "cached_input_tokens",
          "outputTokens": "output_tokens"}
ZERO = dict.fromkeys(FIELDS.values(), 0)
PERSIST_SECONDS = 2


def counters(value):
    if not isinstance(value, dict):
        return None
    result = {dest: value.get(source) for source, dest in FIELDS.items()}
    if any(type(n) is not int or n < 0 for n in result.values()):
        return None
    return result


class RoundUsage:
    """Use update(params) for bound notifications, or feed(event) for a raw stream.

    New threads start at zero even when a condensed trace omits early updates.
    On resume, pass previous per-thread latest counters as baselines if known.
    Otherwise the primary's first *current-turn* total minus last is the baseline.
    """

    def __init__(self, directory=None, primary_thread_id=None, *, resumed=False, baselines=None):
        self.path = Path(directory) / "round-usage.json" if directory is not None else None
        self.primary_thread_id = primary_thread_id
        self.resumed = resumed
        self.turn_id = None
        self.baselines = dict(baselines or {})
        self.latest = {}
        self._last_write = float("-inf")
        self._dirty = False

    def bind_turn(self, turn_id):
        self.turn_id = turn_id

    def feed(self, event):
        method = event.get("method")
        params = event.get("params") or {}
        if method == "thread/started" and not self.primary_thread_id:
            self.primary_thread_id = params["thread"]["id"]
        elif method == "turn/started":
            if not self.primary_thread_id:
                self.primary_thread_id = params.get("threadId")
            if params.get("threadId") == self.primary_thread_id:
                self.bind_turn(params["turn"]["id"])
        elif method == "thread/tokenUsage/updated":
            tid = params.get("threadId")
            if self.resumed and not self.turn_id and tid:
                # thread/resume can replay a prior Turn before turn/started.
                total = counters((params.get("tokenUsage") or {}).get("total"))
                prior = self.baselines.get(tid, ZERO)
                if total is not None and all(total[k] >= prior[k] for k in total):
                    self.baselines[tid] = total
                return
            self.update(params)

    def update(self, params):
        tid = params.get("threadId") or self.primary_thread_id
        primary = tid == self.primary_thread_id
        if not tid or (primary and self.turn_id and params.get("turnId") != self.turn_id):
            return
        usage = params.get("tokenUsage")
        total = counters(usage.get("total")) if isinstance(usage, dict) else None
        if total is None:
            return
        if tid not in self.baselines:
            baseline = ZERO.copy()
            if primary and self.resumed:
                last = counters(usage.get("last"))
                if last is None or any(last[k] > total[k] for k in total):
                    return
                baseline = {k: total[k] - last[k] for k in total}
            self.baselines[tid] = baseline
        previous = self.latest.get(tid, self.baselines[tid])
        if total == self.latest.get(tid) or any(total[k] < previous[k] for k in total):
            return
        self.latest[tid] = total
        self._dirty = True
        if self.path is not None and time.monotonic() - self._last_write >= PERSIST_SECONDS:
            self.flush()

    def flush(self):
        """Publish pending deltas at a milestone or in the run owner's finally block."""
        if self.path is not None and self._dirty:
            atomic_json(self.path, {"primary_thread_id": self.primary_thread_id,
                                    "baselines": self.baselines, "latest": self.latest,
                                    "usage": self.data})
            self._last_write = time.monotonic()
            self._dirty = False

    @property
    def data(self):
        if not self.latest:
            return {}
        primary, descendants = ZERO.copy(), ZERO.copy()
        for tid, total in self.latest.items():
            group = primary if tid == self.primary_thread_id else descendants
            for k in group:
                group[k] += total[k] - self.baselines[tid][k]
        observed_total = {k: primary[k] + descendants[k] for k in primary}
        return {**observed_total, "primary_thread": primary, "descendant_threads": descendants,
                "observed_total": observed_total, "coverage": "observed_threads"}


def observed(directory):
    try:
        data = read_json(Path(directory) / "round-usage.json")
        value = data.get("usage") if isinstance(data, dict) else None
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}
