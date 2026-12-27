"""Resolve per-run execution settings without editing native Codex settings."""
import json
import os
from pathlib import Path
import re

from common import WorkflowError, read_json


PROFILES = {
    "audit": {"sandbox": "read-only", "timeout_seconds": 1800, "trace": "normal",
              "max_subagents": None, "subagent_effort": None},
    "quick-fix": {"sandbox": "workspace-write", "timeout_seconds": 1200, "trace": "normal",
                  "max_subagents": 2, "subagent_effort": "medium"},
    "deep-build": {"sandbox": "workspace-write", "timeout_seconds": 7200, "trace": "normal",
                   "max_subagents": 4, "subagent_effort": "high"},
}
SANDBOX_MODES = ("read-only", "workspace-write", "danger-full-access")
NETWORK_MODES = ("restricted", "inherit", "enabled")
TRACE_MODES = ("normal", "full", "minimal")
EFFORT_TIMEOUTS = {"low": 900, "medium": 1200, "high": 1800, "xhigh": 2400,
                   "max": 3600, "ultra": 5400, "persistent": 7200}
TIER_TIMEOUTS = {"economy": 900, "standard": 1800, "heavy": 2400}


def codex_settings(*layers):
    """Merge explicit worker settings, without modifying Codex's own configuration."""
    result = {}
    for layer in layers:
        if layer is None:
            continue
        if not isinstance(layer, dict) or set(layer) - {"model", "reasoning_effort", "model_provider"}:
            raise WorkflowError("codex must contain only model, reasoning_effort and/or model_provider.")
        for key, value in layer.items():
            pattern = r"[A-Za-z0-9][A-Za-z0-9._:/+\-]*" if key in ("model", "model_provider") else r"[a-z][a-z0-9_\-]*"
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise WorkflowError(f"Invalid codex {key}: expected a nonempty identifier.")
            result[key] = value
    return result


def codex_exec_flags(settings):
    settings = codex_settings(settings)
    flags = []
    if "model" in settings:
        flags += ["-m", settings["model"]]
    if "reasoning_effort" in settings:
        flags += ["-c", "model_reasoning_effort=" + json.dumps(settings["reasoning_effort"])]
    if "model_provider" in settings:
        flags += ["-c", "model_provider=" + json.dumps(settings["model_provider"])]
    return flags


def validate_sandbox(mode):
    if mode not in SANDBOX_MODES:
        raise WorkflowError(f"sandbox must be one of {', '.join(SANDBOX_MODES)}.")
    return mode


def default_timeout_for(requested=None, tier=None):
    """Budget for a resolved effort, then a named tier, then the native default."""
    effort = (requested or {}).get("reasoning_effort")
    return EFFORT_TIMEOUTS.get(effort, TIER_TIMEOUTS.get(tier, 900))


def _prior_settings(prior):
    # Thread defaults can be lower than an accepted turn override. A reported
    # turn effort is authoritative when the server actually supplied it.
    saved = prior.get("codex_requested") or {}
    values = {
        "model": prior.get("reported_turn_model") or prior.get("backend_model") or saved.get("model"),
        "model_provider": prior.get("model_provider") or saved.get("model_provider"),
        "reasoning_effort": (prior.get("reported_turn_effort") or prior.get("requested_effort")
                             or saved.get("reasoning_effort") or prior.get("thread_default_effort")
                             or prior.get("backend_effort")),
    }
    return {key: value for key, value in values.items() if value is not None}


def resolve_execution(*, codex=None, prior=None, profile=None, tier=None, tier_settings=None,
                      configured=None, configured_sandbox=None, configured_network=None,
                      sandbox=None, network=None, timeout=None, trace=None,
                      max_subagents=None, subagent_effort=None, default_tier=None):
    """Resolve run settings. tier is explicit, default_tier names an implicit budget only."""
    if profile is not None and profile not in PROFILES:
        raise WorkflowError(f"Unknown execution profile: {profile}")
    if configured_sandbox is not None:
        validate_sandbox(configured_sandbox)
    if configured_network is not None and configured_network not in NETWORK_MODES:
        raise WorkflowError(f"Unknown network policy: {configured_network}")
    defaults = PROFILES.get(profile, {})
    inherited = _prior_settings(prior) if prior else {}
    # Configured plugin defaults are inherited. A named tier overrides those
    # defaults, while an implicit tier only fills fields the config omitted.
    layers = [(tier_settings, "tier"), (configured, "inherited")]
    if tier is not None:
        layers.reverse()
    layers.extend(((inherited, "inherited"), (codex, "explicit")))
    requested = codex_settings(*(layer for layer, _ in layers))
    sources = {key: source for layer, source in layers for key in layer or {}}
    provenance = {"model": sources.get("model", "native"),
                  "effort": sources.get("reasoning_effort", "native")}

    if sandbox is not None:
        provenance["sandbox"] = "explicit"
    elif prior is not None:
        sandbox = prior.get("sandbox")
        if sandbox is None or (sandbox == "danger-full-access" and configured_sandbox != "danger-full-access"):
            sandbox, provenance["sandbox"] = "read-only", "native"
        elif profile == "audit" and sandbox != "read-only":
            sandbox, provenance["sandbox"] = "read-only", "profile"
        else:
            provenance["sandbox"] = "inherited"
    elif profile == "audit":
        sandbox, provenance["sandbox"] = "read-only", "profile"
    elif configured_sandbox is not None:
        sandbox, provenance["sandbox"] = configured_sandbox, "configured"
    else:
        sandbox = defaults.get("sandbox", "workspace-write")
        provenance["sandbox"] = "profile" if profile else "native"
    validate_sandbox(sandbox)

    if network is not None:
        provenance["network"] = "explicit"
    elif prior and prior.get("network") is not None:
        network, provenance["network"] = prior["network"], "inherited"
    elif configured_network is not None:
        network, provenance["network"] = configured_network, "configured"
    else:
        network, provenance["network"] = "restricted", "native"
    if network not in NETWORK_MODES:
        raise WorkflowError(f"Unknown network policy: {network}")

    effort = requested.get("reasoning_effort")
    budget_tier = tier or (default_tier if tier_settings else None)
    if timeout is not None:
        if type(timeout) is not int or timeout <= 0:
            raise WorkflowError("--timeout must be a positive number of seconds.")
        timeout_source = provenance["timeout"] = "explicit"
    elif effort in EFFORT_TIMEOUTS and provenance["effort"] != "tier":
        timeout, timeout_source = EFFORT_TIMEOUTS[effort], "effort"
        provenance["timeout"] = provenance["effort"]
    elif profile:
        timeout, timeout_source = defaults["timeout_seconds"], "profile"
        provenance["timeout"] = "profile"
    elif effort in EFFORT_TIMEOUTS or budget_tier in TIER_TIMEOUTS:
        timeout, timeout_source = default_timeout_for(requested, budget_tier), "tier"
        provenance["timeout"] = "tier"
    else:
        timeout, timeout_source = default_timeout_for(), "default"
        provenance["timeout"] = "native"

    if trace is None:
        trace = defaults.get("trace", "normal")
    if trace not in TRACE_MODES:
        raise WorkflowError(f"Unknown trace mode: {trace}")
    for key, value in (("max_subagents", max_subagents), ("subagent_effort", subagent_effort)):
        provenance[key] = "explicit" if value is not None else "profile" if defaults.get(key) is not None else "native"
    if max_subagents is None:
        max_subagents = defaults.get("max_subagents")
    elif type(max_subagents) is not int or max_subagents < 1:
        raise WorkflowError("--max-subagents must be a positive integer.")
    if subagent_effort is None:
        subagent_effort = defaults.get("subagent_effort")
    else:
        codex_settings({"reasoning_effort": subagent_effort})
    return {"codex_requested": requested, "sandbox": sandbox, "network": network,
            "timeout_seconds": timeout, "timeout_source": timeout_source, "provenance": provenance,
            "trace": trace, "profile": profile, "max_subagents": max_subagents,
            "subagent_effort": subagent_effort}


def load(root):
    global_path = Path(os.environ.get("AGY_CODEX_CONFIG", str(
        Path.home() / ".gemini" / "config" / "agy-codex" / "config.json"))).expanduser()
    result = {"codex": {}, "routing": {}}
    for path in (global_path, Path(root) / "config.json"):
        try:
            value = read_json(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            raise WorkflowError(f"Cannot read AGY Codex configuration {path}: {exc}") from exc
        if not isinstance(value, dict):
            raise WorkflowError(f"Configuration must be a JSON object: {path}")
        result["codex"] = codex_settings(result["codex"], value.get("codex"))
        if "backend" in value:
            if value["backend"] not in ("auto", "app-server", "exec"):
                raise WorkflowError("backend must be auto, app-server, or exec.")
            result["backend"] = value["backend"]
        if "sandbox" in value:
            result["sandbox"] = validate_sandbox(value["sandbox"])
        if "network" in value:
            if value["network"] not in NETWORK_MODES:
                raise WorkflowError(f"Unknown network policy: {value['network']}")
            result["network"] = value["network"]
        if "routing" in value:
            if not isinstance(value["routing"], dict):
                raise WorkflowError("routing must be an object.")
            routing = value["routing"]
            if "tiers" in routing and isinstance(routing["tiers"], dict):
                tiers = dict(result["routing"].get("tiers", {}))
                tiers.update(routing["tiers"])
                result["routing"].update({k: v for k, v in routing.items() if k != "tiers"})
                result["routing"]["tiers"] = tiers
            else:
                result["routing"].update(routing)
    return result
