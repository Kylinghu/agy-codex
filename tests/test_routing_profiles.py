"""Offline execution policy and quota regression tests. No Codex or Git subprocesses."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPTS = str(Path(__file__).resolve().parents[1] / "skills" / "agy-codex" / "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import config
import routing
import runtime


class ExecutionTests(unittest.TestCase):
    def test_profile_defaults(self):
        for name, mode, seconds, count, effort in (
            ("audit", "read-only", 1800, None, None),
            ("quick-fix", "workspace-write", 1200, 2, "medium"),
            ("deep-build", "workspace-write", 7200, 4, "high"),
        ):
            with self.subTest(profile=name):
                run = config.resolve_execution(profile=name)
                self.assertEqual(run["profile"], name)
                self.assertEqual(run["codex_requested"], {})
                self.assertEqual((run["sandbox"], run["network"], run["trace"]), (mode, "restricted", "normal"))
                self.assertEqual((run["max_subagents"], run["subagent_effort"]), (count, effort))
                self.assertEqual((run["timeout_seconds"], run["timeout_source"]), (seconds, "profile"))
                self.assertEqual(run["provenance"], {"model": "native", "effort": "native", "sandbox": "profile",
                                                     "network": "native", "timeout": "profile",
                                                     "max_subagents": "profile" if count else "native",
                                                     "subagent_effort": "profile" if effort else "native"})

    def test_explicit_effort_and_timeout_precedence(self):
        for effort, seconds in (("low", 900), ("medium", 1200), ("high", 1800), ("xhigh", 2400),
                                ("max", 3600), ("ultra", 5400), ("persistent", 7200)):
            with self.subTest(effort=effort):
                settings = {"reasoning_effort": effort}
                run = config.resolve_execution(codex=settings, profile="quick-fix", tier="heavy")
                self.assertEqual(config.default_timeout_for(settings, "heavy"), seconds)
                self.assertEqual((run["timeout_seconds"], run["timeout_source"]), (seconds, "effort"))
                self.assertEqual(run["provenance"]["effort"], "explicit")
        run = config.resolve_execution(codex=settings, timeout=75, network="inherit", trace="full",
                                       sandbox="read-only", profile="deep-build", max_subagents=1, subagent_effort="low")
        self.assertEqual((run["timeout_seconds"], run["timeout_source"]), (75, "explicit"))
        self.assertEqual((run["network"], run["sandbox"], run["trace"]), ("inherit", "read-only", "full"))
        self.assertEqual((run["max_subagents"], run["subagent_effort"]), (1, "low"))
        self.assertEqual(run["provenance"]["max_subagents"], "explicit")
        self.assertEqual(run["provenance"]["subagent_effort"], "explicit")

    def test_config_and_tier_precedence_by_field(self):
        tier = {"model": "tier-worker", "reasoning_effort": "high"}
        cfg = {"model": "configured", "model_provider": "local"}
        implicit = config.resolve_execution(tier_settings=tier, configured=cfg)
        self.assertEqual(implicit["codex_requested"], {**cfg, "reasoning_effort": "high"})
        self.assertEqual(implicit["timeout_source"], "tier")
        explicit = config.resolve_execution(tier="heavy", tier_settings=tier, configured=cfg, profile="quick-fix")
        self.assertEqual(explicit["codex_requested"], {**tier, "model_provider": "local"})
        self.assertEqual(explicit["provenance"]["effort"], "tier")
        self.assertEqual(explicit["provenance"]["model"], "tier")
        self.assertEqual(explicit["timeout_seconds"], 1200)
        self.assertEqual(config.resolve_execution(tier="standard")["timeout_seconds"], 1800)
        self.assertEqual(config.resolve_execution(tier="heavy")["timeout_seconds"], 2400)
        default = config.resolve_execution()
        self.assertEqual((default["timeout_seconds"], default["timeout_source"]), (900, "default"))
        self.assertEqual(default["codex_requested"], {})

    def test_resume_inherits_accepted_effort_even_without_turn_report(self):
        prior = {"codex_requested": {"reasoning_effort": "persistent", "model": "requested"},
                 "thread_default_effort": "medium", "reported_turn_effort": None, "backend_model": "effective",
                 "model_provider": "local", "sandbox": "read-only", "network": "enabled", "timeout_seconds": 15}
        run = config.resolve_execution(prior=prior, configured={"model": "different", "reasoning_effort": "low"},
                                       tier_settings={"model_provider": "other"}, profile="quick-fix")
        self.assertEqual(run["codex_requested"],
                         {"reasoning_effort": "persistent", "model": "effective", "model_provider": "local"})
        self.assertEqual((run["sandbox"], run["network"]), ("read-only", "enabled"))
        self.assertEqual((run["timeout_seconds"], run["timeout_source"]), (7200, "effort"))
        self.assertEqual(run["provenance"], dict(
            dict.fromkeys(("model", "effort", "sandbox", "network", "timeout"), "inherited"),
            max_subagents="profile", subagent_effort="profile"))
        prior["reported_turn_effort"] = "max"
        override = config.resolve_execution(prior=prior, codex={"model": "override"}, network="restricted")
        self.assertEqual(override["timeout_seconds"], 3600)
        self.assertEqual(override["codex_requested"]["model"], "override")
        self.assertEqual(override["provenance"]["network"], "explicit")
        self.assertEqual(override["provenance"]["effort"], "inherited")

    def test_implicit_named_budget_never_overrides_config_or_manual_strategy(self):
        cfg = {"model": "configured"}
        automatic = config.resolve_execution(default_tier="heavy", tier_settings={"model": "tier"},
                                              configured=cfg)
        self.assertEqual(automatic["codex_requested"], cfg)
        self.assertEqual((automatic["timeout_source"], automatic["timeout_seconds"]), ("tier", 2400))
        manual = config.resolve_execution(default_tier="heavy", tier_settings={}, configured=cfg)
        self.assertEqual(manual["timeout_source"], "default")
        self.assertEqual(runtime.default_timeout_for({"reasoning_effort": "persistent"}), 7200)

    def test_danger_requires_explicit_selection(self):
        prior = {"sandbox": "danger-full-access"}
        safe = config.resolve_execution(prior=prior, profile="deep-build")
        self.assertEqual(safe["sandbox"], "read-only")
        self.assertEqual(safe["network"], "restricted")
        explicit = config.resolve_execution(prior=prior, sandbox="danger-full-access")
        self.assertEqual(explicit["sandbox"], "danger-full-access")
        self.assertEqual(explicit["provenance"]["sandbox"], "explicit")

    def test_configured_full_access_applies_to_writes_but_keeps_audit_and_readonly_safe(self):
        for profile in (None, "quick-fix", "deep-build"):
            run = config.resolve_execution(profile=profile, configured_sandbox="danger-full-access",
                                           configured_network="enabled")
            self.assertEqual(run["sandbox"], "danger-full-access")
            self.assertEqual(run["network"], "enabled")
            self.assertEqual(run["provenance"]["sandbox"], "configured")
            self.assertEqual(run["provenance"]["network"], "configured")
        audit = config.resolve_execution(profile="audit", configured_sandbox="danger-full-access",
                                         configured_network="enabled")
        self.assertEqual(audit["sandbox"], "read-only")
        self.assertEqual(audit["provenance"]["sandbox"], "profile")
        resumed_ro = config.resolve_execution(prior={"sandbox": "read-only"},
                                              configured_sandbox="danger-full-access")
        self.assertEqual(resumed_ro["sandbox"], "read-only")
        self.assertEqual(resumed_ro["provenance"]["sandbox"], "inherited")
        resumed_full = config.resolve_execution(prior={"sandbox": "danger-full-access"},
                                                configured_sandbox="danger-full-access")
        self.assertEqual(resumed_full["sandbox"], "danger-full-access")
        self.assertEqual(resumed_full["provenance"]["sandbox"], "inherited")

    def test_invalid_options_fail_early(self):
        for key, value in (("profile", "build"), ("network", "automatic"), ("trace", "verbose"),
                           ("sandbox", "unsafe"), ("timeout", 0), ("max_subagents", -1),
                           ("max_subagents", True), ("subagent_effort", "bad value")):
            with self.subTest(key=key), self.assertRaises(runtime.WorkflowError):
                config.resolve_execution(**{key: value})


class RoutingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agy-routing-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.launcher = ["test-launcher"]
        self.ws = SimpleNamespace(root_path=self.root, state_dir=self.root)
        env = mock.patch.dict(os.environ, {"CODEX_HOME": temp.name, "AGY_CODEX_STATE_DIR": temp.name,
                                           "AGY_CODEX_CONFIG": str(self.root / "global.json")})
        env.start()
        self.addCleanup(env.stop)
        self.clock = mock.patch("routing.time.time", return_value=1000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.rates = {
            "ordinaryUsageAllowed": True, "accountId": "do-not-persist",
            "rateLimits": {"limitId": "codex", "planType": "prolite",
                           "primary": {"usedPercent": 85, "windowDurationMins": 10080, "resetsAt": 1798941680},
                           "secondary": {"usedPercent": 60, "windowDurationMins": 300, "resetsAt": 1798400000}},
            "rateLimitsByLimitId": {"other": {"limitId": "other", "primary": {"usedPercent": 20}}},
        }
        self.rpc = mock.Mock()
        replies = {"config/read": {"config": {"model": "worker"}},
                   "modelProvider/list": {"defaultProviderId": "openai", "data": ["openai"]},
                   "model/list": {"data": [{"id": "worker", "modelContextWindow": 512000}]},
                   "account/rateLimits/read": self.rates}
        self.rpc.call.side_effect = lambda method, params, timeout: replies[method]

    def probe(self, **kwargs):
        with mock.patch("backends.rpc.Client") as client:
            client.return_value.__enter__.return_value = self.rpc
            return routing.probe(self.ws, codex_cmd=self.launcher, **kwargs)

    def refresh(self):
        return routing.refresh_quota(self.rpc, self.root, self.launcher, {})

    def notify(self, bucket, **extra):
        return routing.update_quota({"rateLimits": bucket, **extra}, self.root, self.launcher, {})

    def test_catalog_and_quota_are_independent_in_both_directions(self):
        catalog = self.probe(include_rates=False)
        path = self.root / "model-catalog-cache.json"
        original = path.read_bytes()
        self.assertNotIn("rate_limits", json.loads(original)["data"])
        self.assertFalse((self.root / "quota-cache.json").exists())
        self.assertEqual(self.refresh()["level"], "warning")
        self.rpc.call.assert_called_with("account/rateLimits/read", {}, timeout=5)
        self.notify({"primary": {"usedPercent": 92}})
        self.assertEqual(path.read_bytes(), original)
        quota = (self.root / "quota-cache.json").read_bytes()
        self.assertNotIn(b"do-not-persist", quota)
        self.assertNotIn(b'"models"', quota)
        self.rpc.call.reset_mock()
        combined = self.probe()
        self.assertTrue(combined["from_cache"])
        self.rpc.call.assert_not_called()
        self.assertEqual(catalog["models"], combined["models"])
        self.assertEqual(combined["quota_status"]["primary_used_percent"], 92)
        self.probe(include_rates=False, refresh=True)
        self.assertEqual(quota, (self.root / "quota-cache.json").read_bytes())

    def test_meter_failure_preserves_last_good_observation_and_timestamp(self):
        first = self.refresh()
        cache = self.root / "quota-cache.json"
        saved = cache.read_bytes()
        self.now.return_value += 90
        for result in (None, {}, {"rateLimits": "malformed"}, TimeoutError("offline")):
            self.rpc.call.side_effect = [result]
            self.assertIsNone(self.refresh())
            self.assertEqual(cache.read_bytes(), saved)
        self.assertEqual(routing.cached_quota_warning(self.root, launcher=self.launcher)["observed_at"],
                         first["observed_at"])

    def test_expired_quota_requeries_only_rates(self):
        self.probe()
        self.now.return_value += 120
        self.assertIsNone(routing.cached_quota_warning(self.root))
        self.rpc.call.reset_mock()
        refreshed = self.probe()
        self.rpc.call.assert_called_once_with("account/rateLimits/read", {}, timeout=10)
        self.assertFalse(refreshed["from_cache"])
        self.assertEqual(refreshed["quota_status"]["observed_at"], 1120)
        self.assertIsNone(routing.cached_quota_warning(self.root, launcher=["different"]))
        (self.root / "config.toml").write_text('model = "new"', encoding="utf-8")
        self.assertIsNone(routing.cached_quota_warning(self.root))
        self.assertIsNone(routing.cached_catalog(self.root))

    def test_sparse_explicit_nulls_preserve_account_windows_and_timestamps(self):
        self.rates["ordinaryUsageAllowed"] = False
        self.refresh()
        self.now.return_value += 60
        status = self.notify({"limitId": None, "planType": None, "secondary": None,
                              "primary": {"usedPercent": 86, "windowDurationMins": None, "resetsAt": None}},
                             ordinaryUsageAllowed=None, rateLimitsByLimitId=None)
        self.assertEqual(status["limit_id"], "codex")
        self.assertEqual(status["plan_type"], "prolite")
        self.assertEqual(status["level"], "critical")
        self.assertIs(status["ordinary_usage_allowed"], False)
        self.assertEqual((status["last_read_at"], status["observed_at"]), (1000, 1060))
        self.assertEqual((status["primary_observed_at"], status["secondary_observed_at"]), (1060, 1000))
        self.assertEqual((status["primary_used_percent"], status["secondary_used_percent"]), (86, 60))
        self.assertEqual((status["primary_window_duration_mins"], status["primary_resets_at"]), (10080, 1798941680))
        self.assertEqual((status["secondary_window_duration_mins"], status["secondary_resets_at"]), (300, 1798400000))
        self.now.return_value += 10
        unchanged = self.notify({"primary": None, "secondary": None, "planType": None})
        self.assertEqual(unchanged, status)
        self.rates["ordinaryUsageAllowed"] = None
        self.assertIsNone(self.refresh()["ordinary_usage_allowed"])

    def test_unrelated_bucket_does_not_extend_default_ttl_or_change_trend(self):
        initial = self.refresh()
        self.now.return_value += 80
        other = self.notify({"limitId": "other", "primary": {"usedPercent": 100}, "planType": "other"})
        self.assertEqual(initial, other)
        rates = self.probe()["rate_limits"]
        self.assertEqual(rates["rateLimitsByLimitId"]["other"]["primary"]["usedPercent"], 100)
        self.assertEqual(rates["rateLimitsByLimitId"]["codex"], rates["rateLimits"])
        self.now.return_value += 41
        self.assertIsNone(routing.cached_quota_warning(self.root))

    def test_metadata_only_first_notification_survives_without_full_snapshot(self):
        first = self.notify({"limitId": "codex", "planType": "prolite", "secondary": None})
        self.assertEqual(first["level"], "unknown")
        self.now.return_value += 30
        next_status = self.notify({"planType": None, "primary": {"usedPercent": 89}})
        self.assertEqual(next_status["plan_type"], "prolite")
        self.assertEqual(next_status["primary_observed_at"], 1030)
        self.assertIsNone(next_status.get("last_read_at"))
        self.assertEqual(next_status["trend"]["samples"], 1)

    def test_warning_scope_is_account_specific(self):
        self.refresh()
        self.assertFalse((self.root / "model-catalog-cache.json").exists())
        requested = {"model": "gateway/worker"}
        self.assertIsNone(routing.cached_quota_warning(self.root, requested))
        warning = routing.cached_quota_warning(self.root, requested, resuming_account_thread=True)
        self.assertIn("compaction", warning["message"])
        self.assertTrue(warning["quota_applies"])

    def test_keyed_sparse_update_and_reset_without_percentage(self):
        self.refresh()
        self.now.return_value += 10
        update = self.notify(None, rateLimitsByLimitId={"codex": {"primary": {"usedPercent": 91}},
                                                       "other": {"primary": {"usedPercent": 12}}})
        self.assertEqual(update["primary_used_percent"], 91)
        self.assertEqual(update["primary_observed_at"], 1010)
        new_window = self.notify({"primary": {"resetsAt": 1799941680}})
        self.assertIsNone(new_window["primary_used_percent"])
        self.assertEqual(new_window["primary_resets_at"], 1799941680)
        self.assertEqual(new_window["trend"]["samples"], 0)

    def test_no_estimate_beyond_reset_or_when_ordinary_usage_is_blocked(self):
        for percent in (10, 11, 12):
            self.now.return_value += 60
            result = self.notify({"primary": {"usedPercent": percent, "resetsAt": 1400}})
        self.assertEqual(result["trend"]["burn_percent_per_min"], 1)
        self.assertIsNone(result["trend"]["estimated_runway_mins"])
        for percent in (80, 81, 82):
            self.now.return_value += 60
            result = self.notify({"primary": {"usedPercent": percent, "resetsAt": 9000}},
                                 ordinaryUsageAllowed=False)
        self.assertIsNone(result["trend"]["estimated_runway_mins"])

    def test_trend_uses_several_points_and_resets_on_new_window(self):
        trend = self.refresh()["trend"]
        self.assertIsNone(trend["estimated_runway_mins"])
        self.assertEqual(trend["confidence"], "low")
        for percent in (86, 87, 88, 89, 90):
            self.now.return_value += 60
            trend = self.notify({"primary": {"usedPercent": percent}})["trend"]
            if percent == 87:
                self.assertEqual(trend["confidence"], "medium")
        self.assertEqual(trend["burn_percent_per_min"], 1)
        self.assertEqual(trend["estimated_runway_mins"], 10)
        self.assertEqual(trend["confidence"], "high")
        self.now.return_value += 60
        reset = self.notify({"primary": {"usedPercent": 91, "resetsAt": 1799941680}})
        self.assertEqual(reset["trend"]["samples"], 1)
        self.assertIsNone(reset["trend"]["estimated_runway_mins"])
        self.assertEqual(reset["primary_resets_at"], 1799941680)

    def test_no_projection_for_flat_or_decreasing_usage(self):
        for percent in (10, 10, 10, 11, 1):
            self.now.return_value += 60
            trend = self.notify({"primary": {"usedPercent": percent}})["trend"]
            self.assertIsNone(trend["estimated_runway_mins"])
        self.assertEqual(trend["samples"], 1)

    def test_single_flat_interval_does_not_erase_a_multi_point_trend(self):
        for percent in (80, 82, 84, 84):
            self.now.return_value += 60
            status = self.notify({"primary": {"usedPercent": percent}})
        self.assertEqual(status["trend"]["burn_percent_per_min"], 1.4)
        self.assertEqual(status["trend"]["estimated_runway_mins"], 10)
        blocked = self.notify({"secondary": {"usedPercent": 100}})
        self.assertEqual(blocked["level"], "critical")
        self.assertIsNone(blocked["trend"]["estimated_runway_mins"])

    def test_thread_window_overrides_catalog_and_survives_sparse_update(self):
        models = self.probe(include_rates=False)["models"]
        native = routing.resolve_context_window({"modelContextWindow": 475000}, "worker", models)
        self.assertEqual(native, {"model_context_window": 475000, "context_window_source": "thread/tokenUsage/updated"})
        self.assertEqual(routing.resolve_context_window({"modelContextWindow": None}, "worker", models,
                                                       previous=native), native)
        fallback = routing.resolve_context_window({}, "worker", models)
        self.assertEqual(fallback, {"model_context_window": 512000, "context_window_source": "model/list"})
        self.assertIsNone(routing.resolve_context_window({}, "worker", models, provider="other")["model_context_window"])
        self.assertEqual(routing.cached_catalog(self.root)["models"][0]["context_window"], 512000)


if __name__ == "__main__":
    unittest.main()
