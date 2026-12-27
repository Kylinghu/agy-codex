"""Configured routing, model discovery, and observed account quota."""
import hashlib
from pathlib import Path
import tempfile
import time

from common import Interrupted, WorkflowError, atomic_json, encode, read_json
from config import codex_settings, load
from platform_windows import current_codex_home, resolve_codex, worktree_lock


CATALOG_TTL_SECONDS = 600
RATES_TTL_SECONDS = 120
CATALOG_CACHE = "model-catalog-cache.json"
QUOTA_CACHE = "quota-cache.json"


def policy(root):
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
    p = policy(root)
    if tier is None:
        if p["strategy"] == "manual" or p["default_tier"] is None:
            return {}
        tier = p["default_tier"]
    if not isinstance(tier, str) or tier not in p["tiers"]:
        raise WorkflowError(f"Unknown configured Codex tier: {tier}")
    return dict(p["tiers"][tier])


def verify_provider(root, provider):
    allowed = policy(root)["allowed_providers"]
    if allowed and provider not in allowed:
        raise WorkflowError("Codex provider is outside the configured allowlist.")


def route_scope(provider, model):
    """Gateway model IDs can share the native OpenAI provider ID."""
    prefix, slash, _ = (model or "").partition("/")
    if (provider and provider.lower() != "openai") or (slash and prefix.lower() not in ("openai", "codex")):
        return "external"
    return "account"


def _window_size(entry):
    for key in ("modelContextWindow", "model_context_window", "contextWindow", "context_window"):
        value = entry.get(key)
        if type(value) is int and value > 0:
            return value
    return None


def resolve_context_window(token_usage, model=None, models=(), *, provider=None, previous=None):
    """Prefer this thread's native observation, including a prior one if the latest is null."""
    usage = token_usage or {}
    usage = usage.get("tokenUsage") or usage
    size = _window_size(usage)
    previous = previous or {}
    if size:
        source = usage.get("context_window_source") or "thread/tokenUsage/updated"
    elif (_window_size(previous)
          and previous.get("context_window_source", "thread/tokenUsage/updated") == "thread/tokenUsage/updated"):
        size, source = _window_size(previous), "thread/tokenUsage/updated"
    else:
        entry = next((m for m in models if model and model in (m.get("id"), m.get("model"))
                      and (not provider or m.get("provider") in (None, provider))), {})
        size = _window_size(entry)
        source = entry.get("context_window_source", "model/list") if size else "unknown"
    return {"model_context_window": size, "context_window_source": source}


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
        "limit_id": windows.get("limitId"),
        "ordinary_usage_allowed": ordinary,
        "primary_used_percent": p_pct,
        "secondary_used_percent": s_pct,
        "primary_window_duration_mins": primary.get("windowDurationMins"),
        "primary_resets_at": primary.get("resetsAt"),
        "secondary_window_duration_mins": secondary.get("windowDurationMins"),
        "secondary_resets_at": secondary.get("resetsAt"),
        "plan_type": windows.get("planType"),
        "message": msg,
        "recommended_external_cli_args": external_args,
    }


def _cache_key(state_dir, requested, include_rates, launcher):
    home = Path(current_codex_home())
    stamps = {}
    for filename in ("config.toml", "auth.json") if include_rates else ("config.toml",):
        try:
            stat = (home / filename).stat()
            stamps[filename] = [stat.st_mtime_ns, stat.st_size]
        except OSError:
            stamps[filename] = None
    identity = {"format": 3, "home": str(home), "files": stamps, "launcher": list(launcher),
                "requested": requested, "routing": policy(state_dir)}
    return hashlib.sha256(encode(identity).encode("utf-8")).hexdigest()[:24]


def _read_cache(state_dir, filename, launcher, ttl):
    try:
        record = read_json(Path(state_dir) / filename)
        if not isinstance(record, dict) or not isinstance(record.get("data"), dict):
            return None
        if filename == QUOTA_CACHE and not all(
                isinstance(record["data"].get(k), dict) for k in ("rate_limits", "timestamps", "trend")):
            return None
        command = record.get("launcher") if launcher is None else launcher
        if not command or not 0 <= time.time() - record["cached_at"] < ttl:
            return None
        key = _cache_key(state_dir, load(state_dir)["codex"], filename == QUOTA_CACHE, command)
        return record if record.get("key") == key else None
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def _write_cache(state_dir, filename, launcher, data, observed):
    try:
        key = _cache_key(state_dir, load(state_dir)["codex"], filename == QUOTA_CACHE, launcher)
        atomic_json(Path(state_dir) / filename, {"key": key, "launcher": list(launcher),
                                                "cached_at": observed, "data": data})
    except (OSError, RuntimeError):
        # The observation is still useful to this run if publication fails.
        return


def cached_catalog(state_dir, *, launcher=None):
    record = _read_cache(state_dir, CATALOG_CACHE, launcher, CATALOG_TTL_SECONDS)
    if record and isinstance(record["data"].get("models"), list):
        return {**record["data"], "cached_at": record["cached_at"]}
    return None


def _bucket(raw):
    """Keep only metering fields. Never store credits, account IDs or banners."""
    if not isinstance(raw, dict):
        return {}
    result = {k: raw[k] for k in ("limitId", "planType") if raw.get(k) is not None}
    for key in ("primary", "secondary"):
        window = raw.get(key)
        if isinstance(window, dict):
            fields = {k: window[k] for k in ("usedPercent", "windowDurationMins", "resetsAt")
                      if type(window.get(k)) in (int, float)}
            if fields:
                result[key] = fields
    return result


def _merge_bucket(previous, incoming):
    merged = {**previous, **incoming}
    for key in ("primary", "secondary"):
        if key in incoming:
            old, new = previous.get(key, {}), incoming[key]
            merged[key] = {**old, **new}
            if ("resetsAt" in new and old.get("resetsAt") not in (None, new["resetsAt"])
                    and "usedPercent" not in new):
                merged[key].pop("usedPercent", None)
    return merged


def _rates(params, previous=None):
    """A read replaces the snapshot. Sparse notifications preserve missing/null fields."""
    previous = previous or {}
    ordinary = params.get("ordinaryUsageAllowed")
    if ordinary is None:
        ordinary = previous.get("ordinaryUsageAllowed")
    old = previous.get("rateLimits") or {}
    update = _bucket(params.get("rateLimits"))
    buckets = dict(previous.get("rateLimitsByLimitId") or {})
    for name, raw in (params.get("rateLimitsByLimitId") or {}).items():
        fields = {**_bucket(raw), "limitId": name}
        buckets[name] = _merge_bucket(buckets.get(name, {}), fields)
    # Never relabel an observed default window when another limit reports.
    default_id = old.get("limitId") if old else update.get("limitId")
    if not default_id and "codex" in buckets:
        default_id = "codex"
    target = update.get("limitId", default_id)
    if target:
        buckets[target] = _merge_bucket(buckets.get(target, {}), update)
    if default_id:
        default = _merge_bucket(old, buckets.get(default_id, {}))
        buckets[default_id] = default
    else:
        default = old if target else _merge_bucket(old, update)
    return {"ordinaryUsageAllowed": ordinary, "rateLimits": default,
            "rateLimitsByLimitId": buckets}


def _history(previous, rates, update, now):
    bucket = rates["rateLimits"]
    old = previous.get("rate_limits", {}).get("rateLimits", {})
    window = bucket.get("primary", {})
    prior_window = old.get("primary", {})
    points = previous.get("history", [])
    used = window.get("usedPercent")
    if (used is None or bucket.get("limitId") != old.get("limitId")
            or bucket.get("planType") != old.get("planType")
            or any(window.get(k) != prior_window.get(k) for k in ("resetsAt", "windowDurationMins"))
            or (points and used < points[-1][1])):
        points = []
    if "usedPercent" not in update.get("primary", {}):
        return points
    # Keep a bounded rolling series. Bursty notifications in the same
    # interval should not outweigh observations covering several minutes.
    points = [point for point in points if 0 <= now - point[0] < 3600]
    if points and now // 15 == points[-1][0] // 15:
        points[-1] = [now, used]
    else:
        points.append([now, used])
    return points[-60:]


def _trend(points, rates):
    """Fit percentage points/minute to the current primary window only."""
    trend = {"samples": len(points), "burn_percent_per_min": None,
             "estimated_runway_mins": None, "confidence": "low"}
    if len(points) < 3 or points[-1][0] - points[0][0] < 60:
        return trend
    minutes = [(at - points[0][0]) / 60 for at, _ in points]
    mean = sum(minutes) / len(points)
    offsets = [t - mean for t in minutes]
    slope = sum(dt * (p[1] - points[0][1]) for dt, p in zip(offsets, points)) / sum(dt * dt for dt in offsets)
    trend["burn_percent_per_min"] = round(slope, 4)
    if (slope <= 0 or rates["ordinaryUsageAllowed"] is False
            or rates["rateLimits"].get("secondary", {}).get("usedPercent", 0) >= 100):
        return trend
    # Percentages are quantized. Avoid projecting a single step across a
    # whole weekly allowance, or implying sub-minute precision.
    growth = points[-1][1] - points[0][1]
    if growth < 2:
        return trend
    remaining = max(0, 100 - points[-1][1]) / slope
    reset = rates["rateLimits"]["primary"].get("resetsAt")
    if reset is not None and points[-1][0] + 60 * remaining >= reset:
        return trend
    trend["confidence"] = "high" if len(points) >= 6 and minutes[-1] >= 5 and growth >= 5 else "medium"
    trend["estimated_runway_mins"] = round(remaining / 5) * 5 if remaining >= 5 else round(remaining)
    return trend


def _status(data, catalog, requested, resuming, warn_threshold=85):
    requested = requested or {}
    provider = requested.get("model_provider") or catalog.get("default_provider")
    model = requested.get("model") or catalog.get("default_model")
    status = quota_status(data["rate_limits"], models=catalog.get("models", ()),
                          warn_threshold=warn_threshold, resuming_account_thread=resuming)
    status.update(**data["timestamps"], trend=data["trend"],
                  quota_applies=resuming or route_scope(provider, model) == "account")
    return status


def cached_quota_warning(state_dir, requested=None, *, warn_threshold=85, resuming_account_thread=False,
                         launcher=None, include_ok=False):
    """Read fresh quota without RPC. Model discovery is optional."""
    record = _read_cache(state_dir, QUOTA_CACHE, launcher, RATES_TTL_SECONDS)
    if not record:
        return None
    catalog = cached_catalog(state_dir, launcher=launcher or record["launcher"]) or {}
    status = _status(record["data"], catalog, requested, resuming_account_thread, warn_threshold)
    if status["quota_applies"] and (include_ok or status["level"] in ("warning", "critical")):
        return {**status, "cached_at": record["cached_at"]}
    return None


def _observe(params, state_dir, launcher, *, sparse):
    # Parallel read-only runs can receive complementary updates for one account.
    try:
        with worktree_lock(Path(state_dir) / "quota-cache.lock", wait_seconds=0.5):
            return _record_observation(params, state_dir, launcher, sparse)
    except (WorkflowError, OSError):
        # A read-only cache should not make live observations unavailable.
        return _record_observation(params, state_dir, launcher, sparse, publish=False)


def _record_observation(params, state_dir, launcher, sparse, publish=True):
    now = time.time()
    record = _read_cache(state_dir, QUOTA_CACHE, launcher, 3600)
    previous = record["data"] if record else {}
    rates = _rates(params, previous.get("rate_limits") if sparse else None)
    key = rates["rateLimits"].get("limitId")
    update = _bucket(params.get("rateLimits"))
    if update.get("limitId") not in (None, key):
        update = {}
    keyed = (params.get("rateLimitsByLimitId") or {}).get(key)
    update = _merge_bucket(_bucket(keyed), update)
    history = _history(previous, rates, update, now)
    times = dict(previous.get("timestamps", {})) if sparse else {"last_read_at": now}
    if not sparse or params.get("ordinaryUsageAllowed") is not None or (not previous and update):
        times["observed_at"] = now
    for window in ("primary", "secondary"):
        if "usedPercent" in update.get(window, {}):
            times[window + "_observed_at"] = times["observed_at"] = now
        elif "usedPercent" not in rates["rateLimits"].get(window, {}):
            times.pop(window + "_observed_at", None)
    data = {"rate_limits": rates, "timestamps": times, "history": history, "trend": _trend(history, rates)}
    if publish and data != previous and times.get("observed_at") is not None:
        _write_cache(state_dir, QUOTA_CACHE, launcher, data, times["observed_at"])
    return data


def update_quota(params, state_dir, launcher, requested, *, resuming_account_thread=False):
    """Merge account/rateLimits/updated params and return a flat status plus trend.

    Times use Unix seconds. last_read_at is the last full snapshot, observed_at
    tracks the default bucket, and each measured window has its own timestamp.
    """
    data = _observe(params, state_dir, launcher, sparse=True)
    catalog = cached_catalog(state_dir, launcher=launcher) or {}
    return _status(data, catalog, requested, resuming_account_thread)


def refresh_quota(rpc, state_dir, launcher, requested, *, resuming_account_thread=False, timeout=5):
    """Refresh the account snapshot without changing or extending the model cache."""
    try:
        rates = rpc.call("account/rateLimits/read", {}, timeout=timeout)
        if not isinstance(rates, dict) or quota_status(_rates(rates))["level"] == "unknown":
            return None
        data = _observe(rates, state_dir, launcher, sparse=False)
        catalog = cached_catalog(state_dir, launcher=launcher) or {}
        return _status(data, catalog, requested, resuming_account_thread)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError):
        return None


def _read_rates(rpc, discovery, warnings):
    from backends.rpc import RpcError
    try:
        rates = rpc.call("account/rateLimits/read", {}, timeout=10)
    except (RpcError, Interrupted) as exc:
        if rpc.cancel.is_set():
            raise
        discovery["rate_limits"] = "unavailable"
        warnings.append(f"Rate limits unavailable: {exc}")
        return None
    discovery["rate_limits"] = "ok"
    return rates


def discover(rpc, state_dir, cwd, provider=None, *, include_rates=True):
    from backends.rpc import RpcError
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
    rates = _read_rates(rpc, discovery, warnings) if include_rates else None
    pol = policy(state_dir)
    allowed = pol.get("allowed_providers") or []
    local_models = []
    catalog_file = config.get("model_catalog_json")
    if isinstance(catalog_file, str) and catalog_file:
        try:
            home = Path(current_codex_home()).resolve()
            catalog_path = Path(catalog_file).expanduser()
            catalog_path = (catalog_path if catalog_path.is_absolute() else home / catalog_path).resolve()
            if catalog_path.is_relative_to(home):
                local = read_json(catalog_path)
                local_models = local.get("models", []) if isinstance(local, dict) else []
        except (OSError, ValueError, TypeError):
            pass
    rate_limits_out = _rates(rates) if rates is not None else None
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
        size = _window_size(m)
        if size:
            entry.update(context_window=size, context_window_source="model/list")
        elif mid:
            local = next((x for x in local_models if isinstance(x, dict) and
                          (x.get("id") == mid or x.get("slug") == mid)), {})
            size = _window_size(local)
            if size:
                entry.update(context_window=size, context_window_source="model_catalog_json")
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


def probe(target, *, codex_cmd=None, refresh=False, include_rates=True):
    """Probe a workspace. Expired quota alone never forces model rediscovery."""
    from backends.rpc import Client
    cwd, state_dir = target.root_path, target.state_dir
    launcher = codex_cmd or resolve_codex()
    requested = load(state_dir)["codex"]
    catalog = None if refresh else cached_catalog(state_dir, launcher=launcher)
    cached = None if refresh or not include_rates else _read_cache(
        state_dir, QUOTA_CACHE, launcher, RATES_TTL_SECONDS)
    quota = cached["data"] if cached else None
    from_cache = catalog is not None and (not include_rates or quota is not None)
    if not from_cache:
        with tempfile.TemporaryDirectory(prefix="agy-model-catalog-") as directory:
            with Client(cwd, launcher, directory, requested=requested, timeout=60) as rpc:
                if catalog is None:
                    catalog = discover(rpc, state_dir, cwd, requested.get("model_provider"), include_rates=False)
                    catalog.pop("rate_limits")
                    catalog.pop("quota_status")
                    _write_cache(state_dir, CATALOG_CACHE, launcher, catalog, time.time())
                if include_rates and quota is None:
                    params = _read_rates(rpc, catalog["discovery"], catalog["warnings"])
                    if params is not None:
                        quota = _observe(params, state_dir, launcher, sparse=False)

    catalog.pop("cached_at", None)
    if quota:
        catalog["discovery"]["rate_limits"] = "ok"
    return {**catalog, "from_cache": from_cache,
            "rate_limits": quota["rate_limits"] if quota else None,
            "quota_status": _status(quota, catalog, requested, False) if quota else None}
