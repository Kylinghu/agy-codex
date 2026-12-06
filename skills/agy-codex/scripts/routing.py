"""Configured tier mapping, provider restrictions and read-only capability discovery."""
from config import load


def policy(root):
    from runtime import WorkflowError, codex_settings
    value = load(root)["routing"]
    if set(value) - {"strategy", "tiers", "default_tier", "allow_upgrade", "allowed_providers"}:
        raise WorkflowError("Unknown routing configuration field.")
    strategy = value.get("strategy", "auto")
    if strategy not in ("auto", "economy", "quality", "manual"):
        raise WorkflowError("Unknown routing strategy.")
    tiers = value.get("tiers", {})
    if not isinstance(tiers, dict):
        raise WorkflowError("routing.tiers must be an object.")
    tiers = {name: codex_settings(settings) for name, settings in tiers.items()}
    if any(not entry.get("model") for entry in tiers.values()):
        raise WorkflowError("Each tier needs an exact model ID.")
    allowed = value.get("allowed_providers", [])
    if not isinstance(allowed, list) or not all(isinstance(x, str) and x for x in allowed):
        raise WorkflowError("allowed_providers must be a list of provider IDs.")
    if "default_tier" in value:
        default = value["default_tier"]
        if not isinstance(default, str) or default not in tiers:
            raise WorkflowError(f"Unknown configured default_tier: {default}")
    else:
        implicit = {"economy": "economy", "quality": "heavy"}.get(strategy, "standard")
        default = implicit if implicit in tiers else None
    upgrade = value.get("allow_upgrade", True)
    if type(upgrade) is not bool:
        raise WorkflowError("allow_upgrade must be boolean.")
    return {"strategy": strategy, "tiers": tiers, "default_tier": default,
            "allow_upgrade": upgrade, "allowed_providers": allowed}


def select(root, tier=None):
    from runtime import WorkflowError
    p = policy(root)
    if tier is None:
        if p["strategy"] == "manual" or p["default_tier"] is None:
            return {}
        tier = p["default_tier"]
    if not isinstance(tier, str) or tier not in p["tiers"]:
        raise WorkflowError(f"Unknown configured Codex tier: {tier}")
    return dict(p["tiers"][tier])


def verify_provider(root, provider):
    from runtime import WorkflowError
    allowed = policy(root)["allowed_providers"]
    if allowed and provider not in allowed:
        raise WorkflowError("Codex provider is outside the configured allowlist.")


def validate_catalog(requested, models):
    from runtime import WorkflowError
    model = requested.get("model")
    if not model:
        return
    entry = next((m for m in models if model in (m.get("id"), m.get("model"))), None)
    if entry is None:
        raise WorkflowError(f"Requested Codex model is not in the selected catalog: {model}")
    effort = requested.get("reasoning_effort")
    choices = entry.get("supportedReasoningEfforts") or []
    supported = {x.get("reasoningEffort") if isinstance(x, dict) else x for x in choices}
    if effort and supported and effort not in supported:
        raise WorkflowError(f"Requested effort {effort} is not in the model catalog.")


def route_scope(provider, model):
    """Gateway model IDs can share the native OpenAI provider ID."""
    prefix, slash, _ = (model or "").partition("/")
    if (provider and provider.lower() != "openai") or (slash and prefix.lower() not in ("openai", "codex")):
        return "external"
    return "account"


def quota_status(rate_limits, *, models=(), warn_threshold=85, resuming_account_thread=False):
    """Evaluate cached or live Codex rate limits into a concise actionable status."""
    if not isinstance(rate_limits, dict):
        return None
    ordinary = rate_limits.get("ordinaryUsageAllowed")
    windows = rate_limits.get("rateLimits") if isinstance(rate_limits.get("rateLimits"), dict) else {}
    primary = windows.get("primary") if isinstance(windows.get("primary"), dict) else {}
    secondary = windows.get("secondary") if isinstance(windows.get("secondary"), dict) else {}
    p_pct = primary.get("usedPercent")
    s_pct = secondary.get("usedPercent")

    level = "ok" if ordinary is not None or isinstance(p_pct, (int, float)) or isinstance(s_pct, (int, float)) else "unknown"
    reasons = []
    if ordinary is False:
        level = "critical"
        reasons.append("ordinaryUsageAllowed=false")
    if isinstance(p_pct, (int, float)) and p_pct >= warn_threshold:
        level = "critical" if p_pct >= 100 else ("critical" if level == "critical" else "warning")
        reasons.append(f"primary={p_pct}%")
    if isinstance(s_pct, (int, float)) and s_pct >= 90:
        level = "critical" if s_pct >= 100 else ("critical" if level == "critical" else "warning")
        reasons.append(f"secondary={s_pct}%")

    msg = None
    external_args = None
    if level in ("warning", "critical"):
        detail = ", ".join(reasons)
        external = next((m for m in models if m.get("configured_tiers") and m.get("allowed_by_policy") and m.get("cli_args")
                         and route_scope(m.get("provider"), m.get("model") or m.get("id")) == "external"), None)
        option = "an external route"
        if external:
            external_args = external["cli_args"]
            option += " such as " + (external.get("model") or external.get("id") or external["provider"])
        msg = (f"Last observed Codex account quota usage is high ({detail}). Remaining quota may not sustain a long run. "
               f"Switch to {option} or split the task into shorter runs.")
        if resuming_account_thread:
            msg += " Resuming this account-routed Thread can still hit 429 during compaction."
        msg += " Use --handoff-from RUN_ID for a fresh Thread on another route."
    return {
        "level": level,
        "ordinary_usage_allowed": ordinary,
        "primary_used_percent": p_pct,
        "secondary_used_percent": s_pct,
        "plan_type": windows.get("planType"),
        "message": msg,
        "recommended_external_cli_args": external_args,
    }


def cached_catalog(state_dir):
    from pathlib import Path
    from runtime import read_json
    cache_path = Path(state_dir) / "model-catalog-cache.json"
    if not cache_path.is_file():
        return None
    try:
        cached = read_json(cache_path)
        data = cached.get("data") if isinstance(cached, dict) else None
        if isinstance(data, dict):
            return {**data, "cached_at": cached.get("cached_at")}
    except (OSError, ValueError):
        return None
    return None


def cached_quota_warning(state_dir, requested=None, *, warn_threshold=85, resuming_account_thread=False, launcher=None, include_ok=False):
    """Zero-RPC pre-flight check using the most recently observed account quota."""
    import time
    from pathlib import Path
    from runtime import read_json
    try:
        record = read_json(Path(state_dir) / "model-catalog-cache.json")
        observed = record.get("quota_observed_at", record.get("cached_at"))
        cached_launcher = launcher if launcher is not None else record.get("launcher")
        if not isinstance(cached_launcher, list) or not cached_launcher:
            return None
        key = _cache_key(state_dir, load(state_dir)["codex"], True, cached_launcher)
        if (record.get("key") != key or not isinstance(observed, (int, float))
                or not 0 <= time.time() - observed < RATES_TTL_SECONDS):
            return None
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None
    cached = cached_catalog(state_dir)
    if not cached:
        return None
    requested = requested or {}
    provider = requested.get("model_provider") or cached.get("default_provider")
    model = requested.get("model") or cached.get("default_model")
    if route_scope(provider, model) == "external" and not resuming_account_thread:
        return None
    status = quota_status(cached.get("rate_limits"), models=cached.get("models") or (),
                          warn_threshold=warn_threshold, resuming_account_thread=resuming_account_thread)
    if status and (include_ok or status["level"] in ("warning", "critical")):
        status["cached_at"] = cached["cached_at"]
        return status
    return None


def refresh_quota(rpc, state_dir, launcher, requested, *, resuming_account_thread=False):
    """Refresh quota on an already connected server without making a run depend on it."""
    import time
    from pathlib import Path
    from runtime import atomic_json, read_json
    from backends.codex_app_server import RpcError
    try:
        rates = rpc.call("account/rateLimits/read", {}, timeout=5)
        path = Path(state_dir) / "model-catalog-cache.json"
        try:
            record = read_json(path)
        except (OSError, ValueError):
            record = {}
        key = _cache_key(state_dir, load(state_dir)["codex"], True, launcher)
        if record.get("key") != key:
            record = {"key": key, "data": {}}
        record["launcher"] = list(launcher)
        data = record.setdefault("data", {})
        limits = rates.get("rateLimits") or {}
        rates = {"ordinaryUsageAllowed": rates.get("ordinaryUsageAllowed"),
                 "rateLimits": {k: limits.get(k) for k in ("primary", "secondary", "planType")}}
        data["rate_limits"] = rates
        now = time.time()
        record.update(cached_at=record.get("cached_at", now), quota_observed_at=now)
        atomic_json(path, record)
        return quota_status(rates, models=data.get("models") or (), resuming_account_thread=resuming_account_thread)
    except (RpcError, OSError, ValueError, RuntimeError):
        return None


def discover(rpc, state_dir, cwd, provider=None, *, include_rates=True):
    from runtime import WorkflowError
    from backends.codex_app_server import RpcError
    config = rpc.call("config/read", {"cwd": str(cwd), "includeLayers": False}, timeout=20).get("config", {})
    warnings = []
    discovery = {"providers": "ok", "models": "ok", "rate_limits": "ok" if include_rates else "skipped"}
    try:
        provider_response = rpc.call("modelProvider/list", {}, timeout=20)
    except RpcError as exc:
        message = exc.message.lower()
        if not (exc.code == -32601 or (exc.code == -32600 and "modelprovider/list" in message
                and ("unknown variant" in message or "unknown method" in message))):
            raise
        provider_response = {"defaultProviderId": "openai", "data": []}
        discovery["providers"] = "unsupported"
        warnings.append("modelProvider/list is unsupported; using configured or default provider.")
    provider = provider or config.get("model_provider") or provider_response.get("defaultProviderId")
    providers = provider_response.get("data", [])
    if discovery["providers"] == "unsupported":
        providers = [provider] if provider else []
    catalog, seen = [], set()
    cursor = None
    while True:
        params = {"modelProvider": provider} if provider else {}
        if cursor:
            params["cursor"] = cursor
        page = rpc.call("model/list", params, timeout=20)
        catalog.extend(page.get("data", []))
        cursor = page.get("nextCursor")
        if not cursor:
            break
        if cursor in seen or len(seen) >= 20:
            raise WorkflowError("Model catalog pagination did not terminate.")
        seen.add(cursor)
    rates = None
    if include_rates:
        from runtime import Interrupted
        try:
            rates = rpc.call("account/rateLimits/read", {}, timeout=10)
        except (RpcError, Interrupted) as exc:
            if rpc.cancel.is_set():
                raise
            discovery["rate_limits"] = "unavailable"
            warnings.append(f"Rate limits unavailable: {exc}")
    pol = policy(state_dir)
    allowed = pol.get("allowed_providers") or []
    local_models = []
    catalog_file = config.get("model_catalog_json")
    if isinstance(catalog_file, str) and catalog_file:
        from pathlib import Path
        from runtime import current_codex_home, read_json
        try:
            home = Path(current_codex_home()).resolve()
            catalog_path = Path(catalog_file).expanduser()
            catalog_path = (catalog_path if catalog_path.is_absolute() else home / catalog_path).resolve()
            if catalog_path.is_relative_to(home):
                local = read_json(catalog_path)
                local_models = local.get("models", []) if isinstance(local, dict) else []
        except (OSError, ValueError, TypeError):
            pass
    rate_limits_out = None if rates is None else {
        "ordinaryUsageAllowed": rates.get("ordinaryUsageAllowed"),
        "rateLimits": {k: (rates.get("rateLimits") or {}).get(k)
                       for k in ("primary", "secondary", "planType")},
    }
    models_out = []
    for m in catalog:
        if not isinstance(m, dict):
            continue
        entry = {k: m.get(k) for k in ("id", "model", "displayName",
                 "defaultReasoningEffort", "supportedReasoningEfforts", "isDefault", "description", "inputModalities")}
        mid = entry.get("model") or entry.get("id")
        model_provider = m.get("modelProvider") or m.get("provider") or provider
        cli_args = []
        if model_provider:
            cli_args += ["--provider", model_provider]
        if mid:
            cli_args += ["--model", mid]
        entry["provider"] = model_provider
        entry["configured_tiers"] = [name for name, settings in pol["tiers"].items()
                                     if settings.get("model") in (entry.get("id"), entry.get("model"))
                                     and (not settings.get("model_provider") or settings["model_provider"] == model_provider)]
        for key in ("contextWindow", "context_window", "modelContextWindow"):
            if m.get(key) is not None:
                entry["context_window"] = m[key]
                entry["context_window_source"] = "model/list"
                break
        if "context_window" not in entry:
            local = next((x for x in local_models if isinstance(x, dict) and
                          (x.get("id") == mid or x.get("slug") == mid)), {})
            for key in ("contextWindow", "context_window", "modelContextWindow"):
                if local.get(key) is not None:
                    entry["context_window"] = local[key]
                    entry["context_window_source"] = "model_catalog_json"
                    break
        entry["route_scope"] = route_scope(model_provider, mid)
        entry["quota_applies"] = entry["route_scope"] == "account"
        entry["allowed_by_policy"] = not allowed or model_provider in allowed
        entry["cli_args"] = cli_args
        models_out.append(entry)
    # Only expose noncredential fields, never native config layers or provider URLs.
    return {"default_model": config.get("model"), "default_provider": provider,
            "default_effort": config.get("model_reasoning_effort"),
            "providers": [x.get("id") if isinstance(x, dict) else x for x in providers],
            "models": models_out,
            "rate_limits": rate_limits_out,
            "quota_status": quota_status(rate_limits_out, models=models_out),
            "catalog_is_not_entitlement": True, "routing": pol,
            "discovery": discovery, "warnings": warnings}


CATALOG_TTL_SECONDS = 600
RATES_TTL_SECONDS = 120


def _cache_key(state_dir, requested, include_rates, launcher):
    import hashlib
    from pathlib import Path
    from runtime import current_codex_home, encode
    codex_home = current_codex_home()
    cfg_toml = Path(codex_home) / "config.toml"
    cfg_stat = None
    try:
        st = cfg_toml.stat()
        cfg_stat = [st.st_mtime_ns, st.st_size]
    except OSError:
        cfg_stat = None
    raw = encode({
        "catalog_format": 2,
        "codex_home": codex_home,
        "codex_config_stat": cfg_stat,
        "launcher": list(launcher),
        "requested": requested,
        "routing": policy(state_dir),
        "include_rates": bool(include_rates),
    })
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def probe(target, *, codex_cmd=None, refresh=False, include_rates=True):
    """Discover models and rate limits for either a Workspace or a Strict Controller.

    Uses a lightweight TTL cache (invalidated on config/provider/CODEX_HOME change
    or explicit refresh=True). Cache is never treated as entitlement proof.
    """
    import tempfile
    import time
    from pathlib import Path
    from runtime import Workspace, atomic_json, read_json, resolve_codex
    from backends.codex_app_server import Client

    if isinstance(target, Workspace):
        cwd, state_dir, launcher = target.root_path, target.state_dir, codex_cmd or resolve_codex()
    else:
        cwd, state_dir, launcher = target.repo, target.root, codex_cmd or target.codex_cmd or resolve_codex()

    requested = load(state_dir)["codex"]
    cache_path = Path(state_dir) / "model-catalog-cache.json"
    key = _cache_key(state_dir, requested, include_rates, launcher)
    ttl = RATES_TTL_SECONDS if include_rates else CATALOG_TTL_SECONDS
    if not refresh and cache_path.is_file():
        try:
            cached = read_json(cache_path)
            if (cached.get("key") == key
                    and isinstance(cached.get("cached_at"), (int, float))
                    and (time.time() - cached["cached_at"]) < ttl
                    and isinstance(cached.get("data"), dict)):
                out = dict(cached["data"])
                out["from_cache"] = True
                return out
        except (OSError, ValueError):
            pass

    with tempfile.TemporaryDirectory(prefix="agy-model-catalog-") as directory:
        with Client(cwd, launcher, directory, requested=requested, timeout=60) as rpc:
            data = discover(rpc, state_dir, cwd, requested.get("model_provider"), include_rates=include_rates)
    try:
        now = time.time()
        atomic_json(cache_path, {"key": key, "launcher": list(launcher), "cached_at": now, "catalog_observed_at": now,
                                 "quota_observed_at": now if data.get("rate_limits") is not None else None,
                                 "data": data})
    except OSError:
        pass
    data["from_cache"] = False
    return data
