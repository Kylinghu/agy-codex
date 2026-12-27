"""Per-thread command accounting, agent topology and resumed token usage."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/agy-codex/scripts"
sys.path.insert(0, str(SCRIPTS))
from backends import usage
from progress import Activity


def event(method, tid, **params):
    return {"method": method, "params": {"threadId": tid, **params}}


def command(tid, iid, done=False, **fields):
    item = {"type": "commandExecution", "id": iid, "command": "pytest", **fields}
    return event("item/completed" if done else "item/started", tid, item=item)


def spawn(sender, iid, *receivers):
    return event("item/completed", sender, item={
        "type": "collabAgentToolCall", "tool": "spawnAgent", "id": iid,
        "senderThreadId": sender, "receiverThreadIds": list(receivers),
        "status": "completed" if receivers else "failed",
        "agentsStates": {tid: {"status": "pendingInit"} for tid in receivers},
        "model": "worker", "reasoningEffort": "medium", "prompt": "never publish",
    })


def tokens(thread, n, *, last=1, turn="now", size=475_000):
    def counts(x):
        return {"inputTokens": 10 * x, "cachedInputTokens": 3 * x, "outputTokens": x}
    return event("thread/tokenUsage/updated", thread, turnId=turn,
                 tokenUsage={"total": counts(n), "last": counts(last), "modelContextWindow": size})


class SwarmTests(unittest.TestCase):
    def test_idle_before_first_turn_is_not_success_and_system_error_is_visible(self):
        a = Activity(primary_thread_id="root")
        a.feed(event("thread/status/changed", "child", status={"type": "idle"}))
        self.assertEqual(a.snapshot()["agents_completed"], 0)
        a.feed(event("thread/status/changed", "child", status={"type": "active"}))
        self.assertEqual(a.snapshot()["agents_active"], 1)
        a.feed(event("thread/status/changed", "child", status={"type": "systemError"}))
        self.assertEqual(a.snapshot()["agents_failed"], 1)

    def test_nested_receivers_reused_thread_and_failed_spawn(self):
        a = Activity()
        a.primary_thread_id = "root"
        a.feed(spawn("root", "new", "one", "two"))
        a.feed(spawn("one", "child", "nested"))
        for _ in range(2):
            a.feed(spawn("root", "denied"))
        a.feed(event("turn/completed", "two", turn={"status": "completed"}))
        self.assertTrue(a.snapshot()["running"])
        self.assertEqual(a.snapshot()["agents_active"], 2)
        a.feed(event("turn/started", "two", turn={"status": "inProgress"}))
        a.feed(event("turn/completed", "two", turn={"status": "failed"}))
        a.feed(event("item/completed", "root", item={
            "type": "collabAgentToolCall", "tool": "wait", "receiverThreadIds": ["one"],
            "agentsStates": {"one": {"status": "completed", "message": "never publish"}}}))
        a.feed(event("turn/completed", "nested", turn={"status": "completed"}))
        s = a.finish("completed")
        self.assertEqual((s["agents_completed"], s["agents_failed"], s["agents_peak"]), (2, 2, 3))
        self.assertEqual(s["agents_active"], 0)
        by_thread = {agent["thread_id"]: agent for agent in s["agents"]}
        self.assertEqual(by_thread["nested"]["parent_thread_id"], "one")
        self.assertEqual(by_thread["nested"]["effort"], "medium")
        self.assertEqual(by_thread[None]["spawn_item_id"], "denied")
        self.assertNotIn("never publish", json.dumps(s))

    def test_command_ids_are_scoped_by_thread_and_frozen_on_interruption(self):
        a = Activity(primary_thread_id="r")
        for t in ("r", "child"):
            for _ in range(2):
                a.feed({**command(t, "same"), "emittedAtMs": 10})
            a.feed(event("item/commandExecution/outputDelta", t, itemId="same", delta=t))
        for _ in range(2):
            a.feed(command("child", "same", True, exitCode=7, durationMs=456))
        a.feed(command("child", "same"))
        a.feed({**event("turn/completed", "child", turn={"status": "completed"}), "emittedAtMs": 1010})
        live = a.snapshot()
        self.assertEqual((live["commands_total"], live["commands_running"]), (2, 1))
        self.assertEqual(live["active_commands"][0]["thread_id"], "r")
        self.assertEqual(live["unresolved_commands"], [])
        live["active_commands"][0]["command"] = "tampered"
        s = a.finish("interrupted")
        self.assertFalse(s["running"])
        self.assertEqual(s["commands_running"], 0)
        self.assertEqual(s["commands_completed"], 1)
        self.assertEqual(s["commands_failed"], 1)
        self.assertEqual(s["active_commands"], [])
        self.assertEqual(s["last_failed_command"], {
            "thread_id": "child", "item_id": "same", "command": "pytest", "exit_code": 7,
            "duration_ms": 456, "output_tail": "child"})
        unresolved, = s["unresolved_commands"]
        self.assertEqual(unresolved["command"], "pytest")
        self.assertEqual(unresolved["output_tail"], "r")
        self.assertGreaterEqual(unresolved["duration_ms"], 1000)
        self.assertEqual(s["primary_thread"]["commands_running"], 0)
        self.assertEqual(s["agents"][0]["commands_failed"], 1)
        self.assertEqual(s["agents"][0]["last_command"]["duration_ms"], 456)
        self.assertNotIn("output_tail", s["agents"][0]["last_command"])

    def test_utf8_tail_bound_and_orphan_completion(self):
        a = Activity(primary_thread_id="p")
        a.feed(command("p", "retry"))
        for chunk in ["not retained", "汉" * 2000, "😺" * 900, "最后一行"]:
            a.feed(event("item/commandExecution/outputDelta", "p", itemId="retry", delta=chunk))
        a.feed(command("p", "previous", True, status="failed", aggregatedOutput="旧" * 3000 + "exit"))
        a.feed(command("p", "ok", True, exitCode=0))
        a.feed(event("item/commandExecution/outputDelta", "p", itemId="ok", delta="late"))
        s = a.finish("failed")
        self.assertEqual(s["commands_total"], 3)
        self.assertEqual(s["commands_completed"], 2)
        failed = s["last_failed_command"]["output_tail"]
        retry = s["unresolved_commands"][0]["output_tail"]
        for tail in (failed, retry):
            self.assertLessEqual(len(tail.encode("utf-8")), 4096)
            self.assertGreaterEqual(len(tail.encode("utf-8")), 4093)
            self.assertNotIn("\ufffd", tail)
        self.assertTrue(failed.endswith("exit"))
        self.assertTrue(retry.endswith("最后一行"))

    def test_file_operations_are_observed_without_claiming_delivery(self):
        a = Activity(primary_thread_id="r")
        a.feed(event("item/completed", "r", item={"type": "fileChange", "changes": [{"path": "a"}]}))
        a.feed(event("item/completed", "c", item={"type": "fileChange", "changes": [
            {"path": "a", "kind": {"type": "update", "movePath": "b"}}, {"path": ".tmp/log"}]}))
        s = a.finish("completed")
        self.assertEqual(s["observed_files"], [".tmp/log", "a", "b"])
        self.assertNotIn("delivery_files", s)

    def test_global_sparse_quota_and_primary_context(self):
        a = Activity(primary_thread_id="p")
        a.feed(tokens("p", 100, last=50))
        a.feed(tokens("p", 110, last=75, size=None))
        a.feed(tokens("child", 1, size=100))
        a.feed({"method": "account/rateLimits/updated", "params": {
            "rateLimits": {"primary": {"usedPercent": 90}, "planType": "prolite"}}})
        a.feed({"method": "account/rateLimits/updated", "params": {
            "rateLimits": {"secondary": {"usedPercent": 30}, "primary": None, "planType": None}}})
        s = a.snapshot()
        self.assertEqual(s["context"]["last_input_tokens"], 750)
        self.assertEqual(s["context"]["model_context_window"], 475_000)
        self.assertEqual(s["context"]["remaining_tokens"], 474_250)
        self.assertEqual(s["context"]["estimated_utilization"], 750 / 475_000)
        self.assertEqual(s["quota"]["level"], "warning")
        self.assertEqual(s["quota"]["primary_used_percent"], 90)
        self.assertEqual(s["quota"]["secondary_used_percent"], 30)
        self.assertEqual(s["quota"]["plan_type"], "prolite")


class UsageTests(unittest.TestCase):
    def test_new_threads_use_full_counters_and_do_not_sum_notifications(self):
        u = usage.RoundUsage()
        u.primary_thread_id = "r"
        for tid, n in (("r", 10), ("c", 5), ("r", 10), ("s", 4), ("c", 3), ("c", 8)):
            u.update(tokens(tid, n)["params"])
        self.assertEqual(u.data["primary_thread"], {"input_tokens": 100, "cached_input_tokens": 30,
                                                    "output_tokens": 10})
        self.assertEqual(u.data["descendant_threads"]["input_tokens"], 120)
        self.assertEqual(u.data["observed_total"], {"input_tokens": 220, "cached_input_tokens": 66,
                                                    "output_tokens": 22})
        self.assertEqual(u.data["coverage"], "observed_threads")
        self.assertEqual(u.data["input_tokens"], 220)

    def test_resumed_raw_replay_before_bind_and_late_duplicate(self):
        u = usage.RoundUsage(resumed=True)
        u.feed(tokens("r", 97, turn="earlier"))
        u.feed(tokens("r", 100, turn="old"))
        u.feed(tokens("r", 97, turn="earlier"))
        self.assertEqual(u.data, {})
        u.feed(event("turn/started", "r", turn={"id": "now"}))
        self.assertEqual(u.primary_thread_id, "r")
        u.feed(tokens("r", 104))
        u.feed(tokens("r", 200, turn="old"))
        u.feed(tokens("child", 8, turn="other"))
        self.assertEqual(u.data["primary_thread"]["input_tokens"], 40)
        self.assertEqual(u.data["descendant_threads"]["input_tokens"], 80)
        u.feed(event("turn/started", "r", turn={"id": "queued"}))
        u.feed(tokens("r", 106, turn="queued"))
        self.assertEqual(u.data["input_tokens"], 140)

    def test_resume_with_known_per_thread_baselines_and_a_fresh_child(self):
        first = usage.RoundUsage(primary_thread_id="r")
        first.feed(tokens("r", 100))
        first.feed(tokens("existing", 30))
        u = usage.RoundUsage(None, "r", resumed=True, baselines=first.latest)
        u.bind_turn("now")
        u.update(tokens("existing", 30)["params"])
        u.update(tokens("r", 104)["params"])
        u.update(tokens("existing", 36)["params"])
        u.update(tokens("new", 9)["params"])
        self.assertEqual(u.data["input_tokens"], 190)
        self.assertEqual(first.data["input_tokens"], 1300)

    def test_unknown_resume_baseline_uses_first_current_increment_only(self):
        u = usage.RoundUsage(primary_thread_id="r", resumed=True)
        u.bind_turn("now")
        u.update(tokens("r", 1, last=3)["params"])
        u.update(tokens("r", 100, turn="old")["params"])
        self.assertEqual(u.data, {})
        u.update(tokens("r", 110, last=2)["params"])
        u.update(tokens("r", 115, last=3)["params"])
        self.assertEqual(u.data["input_tokens"], 70)
        self.assertEqual(u.baselines["r"]["input_tokens"], 1080)

    def test_usage_persistence_is_throttled_and_flush_saves_last_observation(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(usage.time, "monotonic") as clock:
            u = usage.RoundUsage(root, "r")
            clock.return_value = 10
            for n in range(1, 101):
                u.feed(tokens("r", n))
            self.assertEqual(usage.observed(root)["input_tokens"], 10)
            clock.return_value = 15
            u.feed(tokens("r", 101))
            self.assertEqual(usage.observed(root)["input_tokens"], 1010)
            u.feed(tokens("c", 12))
            u.flush()
            self.assertEqual(usage.observed(root), u.data)
            self.assertEqual(json.loads(u.path.read_bytes())["latest"], u.latest)
            with mock.patch.object(usage, "atomic_json") as write:
                u.feed(tokens("r", 101))
                u.flush()
                write.assert_not_called()

    def test_invalid_observations_do_not_overwrite_a_valid_sample(self):
        u = usage.RoundUsage(primary_thread_id="r")
        u.feed(tokens("r", 10))
        for bad in (True, -1, None, "12"):
            params = tokens("r", 11)["params"]
            params["tokenUsage"]["total"]["outputTokens"] = bad
            u.update(params)
        u.update({"threadId": "r", "tokenUsage": None})
        self.assertEqual(u.data["input_tokens"], 100)


if __name__ == "__main__":
    unittest.main()
