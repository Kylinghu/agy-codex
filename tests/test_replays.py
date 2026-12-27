"""Offline regression against the eight redacted traces documented in fixtures/."""
import gzip
import json
from contextlib import nullcontext
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(FIXTURES.parents[1] / "skills/agy-codex/scripts"))

from backends import codex_app_server
from backends.rpc import should_trace
from backends.usage import RoundUsage, observed
import evidence
import inbox
import progress


MANIFEST = json.loads((FIXTURES / "replays.json").read_bytes())
# Independent counts from the complete logs, including descendants.
# Completed commands (including nonzero exits), distinct observed paths, Git delta, input tokens.
EXPECTED = {
    "rest":     (68,    0,   0,  12_522_482),
    "next":     (353,  35,   0,  53_717_894),
    "wave-a":   (882, 823, 172, 110_719_550),
    "wave-b":   (809, 250, 158, 193_459_103),
    "wave-c":   (453,  63,  82,  78_116_855),
    "vision-1": (34,    0,   0,   2_910_545),
    "vision-2": (27,    0,   0,   4_482_710),
    "vision-3": (23,    0,   0,   4_716_753),
}


def events(name):
    with gzip.open(FIXTURES / f"{name}.jsonl.gz", "rb") as stream:
        yield from map(json.loads, stream)


def replay(name, trace):
    primary = MANIFEST[name]["primary_thread_id"]
    usage = RoundUsage(primary_thread_id=primary, resumed=name in ("vision-2", "vision-3"))
    activity = progress.Activity(primary_thread_id=primary)
    terminal = None
    count = 0
    for event in events(name):
        if not should_trace(event, trace=trace):
            continue
        count += 1
        activity.feed(event)
        usage.feed(event)
        params = event["params"]
        if event["method"] == "turn/completed" and params["threadId"] == primary:
            terminal = params["turn"]
    activity.finish(terminal["status"])
    return activity.snapshot(), usage, terminal, count


def file_ledger(directory, name, snapshot):
    # The old Run recorded the changed names, not the original file contents.
    delta = MANIFEST[name]["workspace_delta_files"]
    return evidence.file_ledger(directory, snapshot["observed_files"], {"files": {}},
                                {"files": dict.fromkeys(delta, "changed")})


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.normal = {name: replay(name, "normal") for name in EXPECTED}

    def test_original_rpc_bytes_by_trace_policy(self):
        self.assertEqual(MANIFEST.keys(), EXPECTED.keys())
        self.assertEqual(len({m["sha256"] for m in MANIFEST.values()}), 8)
        totals = {"full": 0, "normal": 0}
        count = 0
        for meta in MANIFEST.values():
            for method, stats in meta["raw"].items():
                count += stats["count"]
                for trace in totals:
                    if should_trace({"method": method}, trace=trace):
                        totals[trace] += stats["bytes"]
        self.assertEqual(count, 587_657)
        self.assertEqual(totals, {"full": 383_404_629, "normal": 96_219_942})
        self.assertLessEqual(totals["normal"], min(100 * 1024**2, totals["full"] * 0.30))

    def test_production_adapter_receives_the_same_thread_stream_as_offline_replay(self):
        # Exercise the actual owner callback path as well as Activity/RoundUsage
        # in isolation. The previous total can arrive during thread/resume.
        for name, (_, _, _, expected) in EXPECTED.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                tid = MANIFEST[name]["primary_thread_id"]
                replies = iter(events(name))
                client = SimpleNamespace(argv=["replay"], stop=threading.Event())
                resumed = name in ("vision-2", "vision-3")
                state = {"sandbox": "read-only", "network": "restricted", "trace": "normal",
                         "provenance": {}, "status": "running", "queue_turns": 0, "evidence_refs": [],
                         "thread_id": tid if resumed else None}
                target = inbox.InboxTarget(root / "mail", "replay", lambda: state, lambda *_: None)

                def call(method, params, **kwargs):
                    if method == ("thread/resume" if resumed else "thread/start"):
                        if resumed:
                            client.notify(next(replies))
                            client.notify(next(replies))
                        return {"thread": {"id": tid, "status": {"type": "idle"}}, "modelProvider": "openai"}
                    self.assertEqual(method, "turn/start")
                    for event in replies:
                        client.notify(event)
                        if event["method"] == "turn/started":
                            return {"turn": event["params"]["turn"]}
                    self.fail("missing start notification")

                def wait(predicate, tick):
                    for event in replies:
                        client.notify(event)
                        if predicate():
                            break
                    self.assertTrue(predicate())
                    self.assertIsNone(next(replies, None))

                client.call, client.wait = call, wait
                activity = progress.Activity()
                ws = SimpleNamespace(root_path=root, state_dir=root / "state")
                with (patch.dict(os.environ, {"AGY_CODEX_CONFIG": str(root / "absent")}),
                      patch.object(codex_app_server, "Client", return_value=nullcontext(client))):
                    rc = codex_app_server.run(ws, state, lambda *_: None, client.argv, {}, root, target,
                                              "Replay", lambda _: None, projector=activity)
                snapshot = activity.finish(state["last_turn_status"])
                self.assertEqual(rc, 1 if name == "wave-c" else 0)
                self.assertEqual(state["usage"]["observed_total"]["input_tokens"], expected)
                self.assertEqual(observed(root), state["usage"])
                self.assertEqual(state["last_turn_status"], self.normal[name][2]["status"])
                for key in ("commands_total", "agents_peak", "agents_completed", "agents_failed", "observed_files"):
                    self.assertEqual(snapshot[key], self.normal[name][0][key])

    def test_full_and_normal_preserve_terminal_state(self):
        fields = ("running", "result_status", "primary_thread", "agents", "agents_peak",
                  "agents_completed", "agents_failed", "commands_completed", "commands_failed",
                  "commands_total", "commands_running", "last_failed_command", "observed_files", "context")
        for name, (completed, paths, _, _) in EXPECTED.items():
            with self.subTest(name=name):
                full, usage, terminal, count = replay(name, "full")
                normal, filtered, end, _ = self.normal[name]
                self.assertEqual(count, MANIFEST[name]["retained"])
                self.assertEqual(terminal["status"], MANIFEST[name]["status"])
                self.assertEqual(terminal, end)
                self.assertEqual(usage.data, filtered.data)
                for key in fields:
                    self.assertEqual(full[key], normal[key], key)
                # Elapsed time for an open command depends on replay speed.
                self.assertEqual([c["item_id"] for c in full["unresolved_commands"]],
                                 [c["item_id"] for c in normal["unresolved_commands"]])
                self.assertFalse(normal["running"])
                self.assertEqual(normal["commands_running"], 0)
                self.assertEqual(normal["commands_completed"], completed)
                self.assertEqual(len(normal["observed_files"]), paths)
                self.assertEqual(normal["context"]["model_context_window"], 475_000)

    def test_swarm_includes_failed_spawn_without_receiver(self):
        for name, expected in (("next", (5, 0, 5)), ("wave-a", (10, 0, 6)),
                               ("wave-b", (8, 1, 6)), ("wave-c", (7, 0, 6))):
            with self.subTest(name=name):
                state = self.normal[name][0]
                self.assertEqual((state["agents_completed"], state["agents_failed"],
                                  state["agents_peak"]), expected)
                self.assertEqual(state["agents_active"], 0)
                threads = [state["primary_thread"], *state["agents"]]
                self.assertEqual(sum(t["commands_total"] for t in threads), state["commands_total"])
        wave_b = self.normal["wave-b"][0]
        self.assertEqual(wave_b["commands_total"], 809)
        self.assertEqual(wave_b["primary_thread"]["commands_total"], 171)
        failed, = [a for a in wave_b["agents"] if a["status"] == "failed"]
        self.assertIsNone(failed["thread_id"])
        efforts = [agent["effort"] for agent in self.normal["wave-c"][0]["agents"]]
        self.assertCountEqual(efforts, ["high"] * 6 + ["medium"])

    def test_budget_notice_keeps_verification_in_scope(self):
        for name, remaining in (("wave-a", 14), ("wave-b", 10)):
            meta = MANIFEST[name]
            self.assertTrue(meta["soft_brake_accepted"])
            notice_seen = False
            completed = 0
            for event in events(name):
                params = event["params"]
                if event["method"] != "item/completed" or params["threadId"] != meta["primary_thread_id"]:
                    continue
                item = params["item"]
                if item["type"] == "userMessage":
                    self.assertEqual(item["content"][0]["text"], "[budget notice]")
                    # Exercise today's outbound steer at the historical notice boundary.
                    rpc = Mock()
                    state = {"thread_id": params["threadId"]}
                    codex_app_server._brake(rpc, state, params["turnId"], None, Mock())
                    method, request = rpc.call.call_args.args
                    self.assertEqual(method, "turn/steer")
                    self.assertEqual(request["expectedTurnId"], params["turnId"])
                    self.assertIn("necessary verification, including regression tests", request["input"][0]["text"])
                    notice_seen = True
                elif notice_seen and item["type"] == "commandExecution":
                    completed += 1
            self.assertEqual(completed, remaining)

    def test_only_primary_final_answer_can_close_delivery(self):
        for name, meta in MANIFEST.items():
            with self.subTest(name=name):
                messages = []
                for event in events(name):
                    p = event["params"]
                    item = p.get("item", {})
                    if (event["method"] == "item/completed" and item.get("type") == "agentMessage"
                            and p["threadId"] == meta["primary_thread_id"]):
                        messages.append(item)
                self.assertTrue(any(m["phase"] == "commentary" for m in messages))
                answer = codex_app_server.final_text({"items": messages}, fallback="partial")
                self.assertEqual(answer, None if name == "wave-c" else "[message]")

    def test_usage_by_thread_and_resume(self):
        total = primary = children = 0
        previous = None
        for name, (_, _, _, expected) in EXPECTED.items():
            with self.subTest(name=name):
                usage = self.normal[name][1]
                data = usage.data
                self.assertEqual(data["coverage"], "observed_threads")
                self.assertEqual(data["primary_thread"], MANIFEST[name]["primary_usage"])
                self.assertEqual(data["observed_total"]["input_tokens"], expected)
                total += data["observed_total"]["input_tokens"]
                if name.startswith("wave-"):
                    primary += data["primary_thread"]["input_tokens"]
                    children += data["descendant_threads"]["input_tokens"]
                if name.startswith("vision-"):
                    tid = MANIFEST[name]["primary_thread_id"]
                    if previous is not None:
                        self.assertEqual(usage.baselines[tid], previous[tid])
                    previous = usage.latest
        self.assertEqual((primary, children), (135_749_449, 246_546_059))
        self.assertEqual(total, 460_645_892)

    def test_resumed_round_ignores_repeated_cumulative_update(self):
        name = "vision-3"
        with tempfile.TemporaryDirectory() as directory:
            usage = RoundUsage(Path(directory), primary_thread_id=MANIFEST[name]["primary_thread_id"],
                               resumed=True, baselines=self.normal["vision-2"][1].latest)
            updates = [e["params"] for e in events(name) if e["method"] == "thread/tokenUsage/updated"]
            self.assertNotEqual(updates[0]["turnId"], updates[-1]["turnId"])
            usage.bind_turn(updates[-1]["turnId"])
            for params in (updates[0], updates[-1], updates[-1]):
                usage.update(params)
            self.assertEqual(observed(Path(directory)), self.normal[name][1].data)

    def test_temporary_paths_and_workspace_delta(self):
        with tempfile.TemporaryDirectory() as directory:
            for name in ("next", "wave-a", "wave-b", "wave-c"):
                with self.subTest(name=name):
                    state = self.normal[name][0]
                    delta = MANIFEST[name]["workspace_delta_files"]
                    ledger = file_ledger(directory, name, state)
                    paths = ledger["observed_files"]
                    self.assertEqual(paths, state["observed_files"])
                    self.assertEqual(ledger["workspace_delta_files"], sorted(delta))
                    self.assertEqual(ledger["delivery_files"], sorted(delta))
                    self.assertEqual((len(paths), len(delta)), EXPECTED[name][1:3])
                    temporary = {p for p in paths if p.startswith(".tmp/")}
                    self.assertTrue(temporary.isdisjoint(ledger["delivery_files"]))
                    if name == "wave-a":
                        self.assertEqual(len(temporary), 799)
                    if name == "wave-b":
                        primary = set()
                        tid = MANIFEST[name]["primary_thread_id"]
                        for event in events(name):
                            p = event["params"]
                            if event["method"] == "item/completed" and p["threadId"] == tid:
                                primary.update(c["path"] for c in p["item"].get("changes", []))
                        self.assertEqual((len(temporary & primary), len(temporary)), (65, 107))

    def test_wave_c_quota_checkpoint(self):
        activity, usage, terminal, _ = self.normal["wave-c"]
        self.assertEqual(terminal["error"]["codexErrorInfo"], "usageLimitExceeded")
        self.assertEqual(activity["result_status"], "failed")
        self.assertEqual(activity["commands_total"], 454)
        self.assertEqual(activity["commands_running"], 0)
        with tempfile.TemporaryDirectory() as directory:
            ledger = file_ledger(directory, "wave-c", activity)
            state = dict(ledger, status=terminal["status"], usage=usage.data, context=activity["context"])
            checkpoint = evidence.write_checkpoint(Path(directory), state, activity)
            self.assertEqual(checkpoint, json.loads((Path(directory) / "checkpoint.json").read_bytes()))
        self.assertEqual(len(checkpoint["workspace_delta_files"]), 82)
        failure = checkpoint["last_failed_command"]
        self.assertEqual((failure["item_id"], failure["command"], failure["exit_code"], failure["output_tail"]),
                         ("i646", "cmd-440", 1, "[output]"))
        retry, = checkpoint["unresolved_commands"]
        self.assertEqual((retry["item_id"], retry["command"], retry["exit_code"]), ("i654", "cmd-446", None))
        self.assertEqual(retry["thread_id"], MANIFEST["wave-c"]["primary_thread_id"])
        self.assertEqual(checkpoint["context"]["last_input_tokens"], 328_878)
