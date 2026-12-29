"""Model price catalog: a curated whitelist plus last-known CNY list prices.

The JSON file is the single source of truth: ``models[vendor][model_id]`` is
the whitelist, and the refresher fills in prices for those keys only. Prices
are pulled from Bailian's public model-center catalog (already in CNY) and
from models.dev / LiteLLM (USD per 1M tokens, converted with the daily
USD/CNY rate). Lookup never performs network IO so saving a provider stays
fast and deterministic.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from loguru import logger

from app.core.config import settings

BAILIAN_API = "zeldaHttp.dashscopeModel./zelda/api/v1/modelCenter/listFoundationModels"
BAILIAN_URL = (
    "https://bailian-cs.console.aliyun.com/cli/api.json"
    "?action=BroadScopeAspnGateway&product=sfm_bailian&api="
)
MODELSDEV_URL = "https://models.dev/api.json"
LITELLM_URL = "https://cdn.jsdelivr.net/gh/BerriAI/litellm@main/model_prices_and_context_window.json"
FX_URLS: tuple[str, ...] = (
    "https://open.er-api.com/v6/latest/USD",
    "https://api.exchangerate-api.com/v4/latest/USD",
)

# Order matters: longer/more specific prefixes first.
VENDOR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("https://api.openai.com", "openai"),
    ("https://dashscope.aliyuncs.com", "dashscope"),
    ("https://token-plan.", "dashscope"),
    ("https://coding.dashscope.aliyuncs.com", "dashscope"),
    ("https://api.deepseek.com", "deepseek"),
    ("https://ark.cn-beijing.volces.com", "ark"),
)

DEFAULT_CATALOG = Path(__file__).resolve().parent.parent / "data" / "model_prices.json"

# Prepaid subscription endpoints: no per-token list price, so they are costed at 0
# instead of borrowing the pay-as-you-go price of the same model.
SUBSCRIPTION_PLANS: tuple[tuple[str, str], ...] = (
    ("https://token-plan.", "token_plan"),
    ("https://coding.dashscope.aliyuncs.com", "coding_plan"),
)

_catalog: dict[str, Any] | None = None
_catalog_mtime: float = 0.0
_refresh_task: asyncio.Task[None] | None = None
_initial_task: asyncio.Task[None] | None = None


def catalog_path() -> Path:
    override = (settings.model_price_file or "").strip()
    return Path(override) if override else DEFAULT_CATALOG


def vendor_for_base_url(base_url: str) -> str:
    url = (base_url or "").strip()
    for prefix, vendor in VENDOR_PREFIXES:
        if url.startswith(prefix):
            return vendor
    return "custom"


def subscription_plan_for_base_url(base_url: str) -> str:
    """Return the prepaid plan id (``token_plan``/``coding_plan``) or ""."""
    url = (base_url or "").strip()
    for prefix, plan in SUBSCRIPTION_PLANS:
        if url.startswith(prefix):
            return plan
    return ""


def is_subscription_base_url(base_url: str) -> bool:
    return bool(subscription_plan_for_base_url(base_url))


def load(force: bool = False) -> dict[str, Any]:
    global _catalog, _catalog_mtime
    path = catalog_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _catalog or {"models": {}, "fx": {}}
    if not force and _catalog is not None and mtime == _catalog_mtime:
        return _catalog
    try:
        _catalog = json.loads(path.read_text(encoding="utf-8"))
        _catalog_mtime = mtime
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[price] catalog load failed: {}", str(exc)[:160])
    return _catalog or {"models": {}, "fx": {}}


def lookup(vendor: str, model_name: str) -> dict[str, Any] | None:
    name = (model_name or "").strip()
    if not name:
        return None
    data = load()
    entry = (data.get("models") or {}).get(vendor, {}).get(name)
    if not isinstance(entry, dict) or entry.get("input") is None:
        return None
    fx = data.get("fx") or {}
    return {
        "vendor": vendor,
        "model_name": name,
        "input_price": float(entry.get("input") or 0),
        "output_price": float(entry.get("output") or 0),
        "currency": str(entry.get("currency") or "CNY"),
        "source": str(entry.get("source") or ""),
        "updated_at": str(entry.get("updated_at") or ""),
        "stale": bool(entry.get("stale")),
        "fx_rate": float(fx.get("usd_cny") or 0),
        "context_window": _int_value(entry.get("context_window")),
    }


def status() -> dict[str, Any]:
    data = load()
    models = data.get("models") or {}
    return {
        "updated_at": str(data.get("updated_at") or ""),
        "fx": data.get("fx") or {},
        "models": sum(len(entries) for entries in models.values()),
        "vendors": sorted(models),
    }


async def refresh() -> dict[str, Any]:
    data = load(force=True)
    models: dict[str, dict[str, Any]] = data.setdefault("models", {})
    sources_cfg: dict[str, dict[str, Any]] = data.get("sources") or {}

    needed = {cfg.get("source") for cfg in sources_cfg.values()}
    needed |= {cfg.get("fallback") for cfg in sources_cfg.values() if cfg.get("fallback")}
    payloads: dict[str, Any] = {}
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=True
    ) as client:
        fx = await _fetch_fx(client, data.get("fx") or {})
        fetchers = {
            "bailian": _fetch_bailian,
            "modelsdev": _fetch_modelsdev,
            "litellm": _fetch_litellm,
        }
        names = [name for name in fetchers if name in needed]
        results = await asyncio.gather(
            *(fetchers[name](client) for name in names), return_exceptions=True
        )
    for name, result in zip(names, results, strict=True):
        if isinstance(result, Exception):
            logger.warning("[price] source {} failed: {}", name, str(result)[:160])
            payloads[name] = None
        else:
            payloads[name] = result

    rate = float(fx.get("usd_cny") or 0)
    now = _now_iso()
    updated = 0
    missing = 0
    for vendor, entries in models.items():
        cfg = sources_cfg.get(vendor) or {}
        for model_id, entry in entries.items():
            hit = _resolve_price(cfg, model_id, entry, payloads, rate)
            if hit is None:
                entry["stale"] = True
                missing += 1
                continue
            entry.update(
                {
                    "input": round(hit["input"], 4),
                    "output": round(hit["output"], 4),
                    "currency": hit["currency"],
                    "source": hit["source"],
                    "updated_at": now,
                }
            )
            if hit["context_window"]:
                entry["context_window"] = hit["context_window"]
            entry.pop("stale", None)
            updated += 1

    data["updated_at"] = now
    data["fx"] = fx
    _write(data)
    load(force=True)
    logger.info("[price] catalog refreshed: updated={} missing={} fx={}", updated, missing, rate)
    return {"ok": True, "updated": updated, "missing": missing, "fx": fx, "updated_at": now}


def _resolve_price(
    cfg: dict[str, Any],
    model_id: str,
    entry: dict[str, Any],
    payloads: dict[str, Any],
    rate: float,
) -> dict[str, Any] | None:
    # ``source_model`` lets a whitelist key point at a differently named id
    # upstream (e.g. a snapshot alias) without renaming the provider model.
    source_id = str(entry.get("source_model") or model_id)
    kind = cfg.get("source")
    if kind == "bailian":
        hit = (payloads.get("bailian") or {}).get(source_id)
        if hit is not None:
            return {
                "input": float(hit.get("input") or 0),
                "output": float(hit.get("output") or 0),
                "context_window": _int_value(hit.get("context_window")),
                "currency": "CNY",
                "source": "bailian",
            }
    elif kind == "modelsdev":
        provider = str(cfg.get("provider") or "")
        cost = ((payloads.get("modelsdev") or {}).get(provider) or {}).get(source_id)
        if cost and rate > 0:
            return {
                "input": float(cost["input"]) * rate,
                "output": float(cost["output"]) * rate,
                "context_window": _int_value(cost.get("context_window")),
                "currency": "CNY",
                "source": f"models.dev/{provider}@{rate:g}",
            }

    if cfg.get("fallback") == "litellm":
        litellm = payloads.get("litellm") or {}
        prefix = str(cfg.get("litellm_prefix") or "")
        for key in (f"{prefix}{source_id}", source_id):
            cost = litellm.get(key)
            if cost and rate > 0:
                return {
                    "input": float(cost["input"]) * 1_000_000 * rate,
                    "output": float(cost["output"]) * 1_000_000 * rate,
                    "context_window": _int_value(cost.get("context_window")),
                    "currency": "CNY",
                    "source": f"litellm@{rate:g}",
                }
    return None


async def _fetch_fx(client: httpx.AsyncClient, previous: dict[str, Any]) -> dict[str, Any]:
    for url in FX_URLS:
        try:
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
            rate = float(((payload.get("rates") or {}).get("CNY")) or 0)
            if rate > 0:
                return {"usd_cny": round(rate, 6), "source": url.split("/")[2], "updated_at": _now_iso()}
        except Exception as exc:  # noqa: BLE001 - try the next provider
            logger.warning("[price] fx {} failed: {}", url, str(exc)[:120])
    if previous.get("usd_cny"):
        logger.warning("[price] fx unavailable, keeping previous rate {}", previous.get("usd_cny"))
        return previous
    return {"usd_cny": 0, "source": "", "updated_at": ""}


async def _fetch_bailian(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    """Bailian model-center catalog; prices are already CNY per 1M tokens."""
    out: dict[str, dict[str, Any]] = {}
    url = BAILIAN_URL + quote(BAILIAN_API, safe="")
    page = 1
    while True:
        request = {
            "Api": BAILIAN_API,
            "V": "1.0",
            "Data": {
                "input": {
                    "pageNo": page,
                    "pageSize": 50,
                    "name": "",
                    "providers": [],
                    "inferenceProviders": [],
                    "features": [],
                    "group": True,
                    "capabilities": [],
                    "contextWindows": [],
                    "queryPrice": True,
                },
                "cornerstoneParam": {
                    "protocol": "V2",
                    "console": "ONE_CONSOLE",
                    "productCode": "p_efm",
                    "switchUserType": 3,
                    "consoleSite": "BAILIAN_ALIYUN",
                },
            },
        }
        body = urlencode(
            {"params": json.dumps(request, separators=(",", ":")), "region": "cn-beijing"}
        )
        response = await client.post(
            url, content=body, headers={"Content-Type": "application/x-www-form-urlencoded"}
        )
        response.raise_for_status()
        page_data = response.json()["data"]["DataV2"]["data"]["data"]
        groups = page_data.get("list") or []
        for group in groups:
            items = group.get("items") or [group]
            entry = _pick_entry(items)
            if entry is None:
                continue
            names = {group.get("model")}
            for item in items:
                names.add(item.get("model"))
                names.add(item.get("modelAlias"))
            for name in names:
                if not name:
                    continue
                out[name.removeprefix("group-")] = entry
        total = int(page_data.get("total") or 0)
        if not groups or page * 50 >= total:
            break
        page += 1
    logger.info("[price] bailian catalog: {} models", len(out))
    return out


def _pick_entry(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    for item in items:
        picked = _pick_from_price_list(item.get("prices"))
        if picked is None:
            # Length-tiered models expose the base tier under multiPrices.
            tiers = item.get("multiPrices")
            if isinstance(tiers, list):
                for tier in tiers:
                    if not isinstance(tier, dict):
                        continue
                    picked = _pick_from_price_list(tier.get("prices"))
                    if picked is not None:
                        break
        if picked is not None:
            return {
                "input": picked[0],
                "output": picked[1],
                "context_window": _int_value(item.get("contextWindow")),
            }
    return None


def _pick_prices(items: list[dict[str, Any]]) -> tuple[float, float] | None:
    entry = _pick_entry(items)
    return (entry["input"], entry["output"]) if entry else None


def _pick_from_price_list(prices: Any) -> tuple[float, float] | None:
    if not isinstance(prices, list) or not prices:
        return None
    band_rank = {"standard": 0, "peak": 1, "offpeak": 2}
    ordered = sorted(prices, key=lambda row: band_rank.get(row.get("timeBand"), 3))
    input_row = next((row for row in ordered if row.get("type") == "input_token"), None)
    output_row = next((row for row in ordered if row.get("type") == "output_token"), None)
    if input_row is None or output_row is None:
        return None
    try:
        return float(input_row["price"]), float(output_row["price"])
    except (KeyError, TypeError, ValueError):
        return None


async def _fetch_modelsdev(
    client: httpx.AsyncClient,
) -> dict[str, dict[str, dict[str, Any]]]:
    response = await client.get(MODELSDEV_URL)
    response.raise_for_status()
    payload = response.json()
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for provider, provider_data in payload.items():
        models: dict[str, dict[str, Any]] = {}
        for model_id, model_data in (provider_data.get("models") or {}).items():
            cost = model_data.get("cost") or {}
            if cost.get("input") is None or cost.get("output") is None:
                continue
            limit = model_data.get("limit")
            models[model_id] = {
                "input": float(cost["input"]),
                "output": float(cost["output"]),
                "context_window": _int_value(
                    limit.get("context") if isinstance(limit, dict) else 0
                ),
            }
        if models:
            out[provider] = models
    logger.info("[price] models.dev: {} providers", len(out))
    return out


async def _fetch_litellm(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    response = await client.get(LITELLM_URL)
    response.raise_for_status()
    payload = response.json()
    out: dict[str, dict[str, Any]] = {}
    for key, row in payload.items():
        input_cost = row.get("input_cost_per_token")
        output_cost = row.get("output_cost_per_token")
        if input_cost is None or output_cost is None:
            continue
        out[key] = {
            "input": float(input_cost),
            "output": float(output_cost),
            "context_window": _int_value(
                row.get("max_input_tokens") or row.get("max_tokens")
            ),
        }
    logger.info("[price] litellm: {} models", len(out))
    return out


def _write(data: dict[str, Any]) -> None:
    path = catalog_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".model_prices.", suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _int_value(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _is_stale(updated_at: str, hours: int) -> bool:
    if not updated_at:
        return True
    try:
        stamp = datetime.fromisoformat(updated_at)
    except ValueError:
        return True
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return (datetime.now(UTC) - stamp).total_seconds() >= hours * 3600


async def ensure_fresh() -> None:
    hours = int(settings.model_price_refresh_hours)
    if hours <= 0:
        return
    if _is_stale(str(load(force=True).get("updated_at") or ""), hours):
        try:
            await refresh()
        except Exception as exc:  # noqa: BLE001 - keep serving the bundled snapshot
            logger.warning("[price] initial refresh failed: {}", str(exc)[:200])


async def _refresh_loop() -> None:
    while True:
        await asyncio.sleep(max(1, int(settings.model_price_refresh_hours)) * 3600)
        try:
            await refresh()
        except Exception as exc:  # noqa: BLE001 - the TTL loop retries next cycle
            logger.warning("[price] scheduled refresh failed: {}", str(exc)[:200])


def start_refresh_loop() -> None:
    global _refresh_task, _initial_task
    if int(settings.model_price_refresh_hours) <= 0:
        return
    if _initial_task is None or _initial_task.done():
        _initial_task = asyncio.create_task(ensure_fresh())
    if _refresh_task is None or _refresh_task.done():
        _refresh_task = asyncio.create_task(_refresh_loop())


async def stop_refresh_loop() -> None:
    global _refresh_task, _initial_task
    tasks = [_refresh_task, _initial_task]
    _refresh_task = None
    _initial_task = None
    for task in tasks:
        if task is None or task.done():
            continue
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def reset_state_for_tests() -> None:
    global _catalog, _catalog_mtime, _refresh_task, _initial_task
    _catalog = None
    _catalog_mtime = 0.0
    _refresh_task = None
    _initial_task = None