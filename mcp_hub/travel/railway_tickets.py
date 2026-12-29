"""Built-in 12306 railway tools (ticket search / interline / route / stations).

Ported from ``12306-mcp`` 0.3.10 (stdio TypeScript server) so the harness can
call it in-process. Defects fixed relative to the upstream package:

- station list is loaded lazily from the stable ``kyfw`` JS endpoint (the index
  page path currently redirects to an error page), cached on disk, and never
  blocks server startup;
- all requests have timeouts and follow redirects; failures return ``isError``
  with stable codes instead of plain text that looks successful;
- station / date / filter validation happens before the request and failures
  carry suggestions, so the model can correct itself;
- interline pagination has a progress guard (the upstream loop can spin forever
  when ``result_index`` stops advancing);
- rendered text drops telecodes and duplicated noise; full data stays in
  ``structuredContent``.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import date as date_cls
from datetime import datetime, timedelta
from difflib import get_close_matches
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from loguru import logger

from app.core.config import settings
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolDefinition

API_BASE = "https://kyfw.12306.cn"
SEARCH_API_BASE = "https://search.12306.cn"
STATION_JS_URL = f"{API_BASE}/otn/resources/js/framework/station_name.js"
STATION_INDEX_URL = "https://www.12306.cn/index/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
REFERER = f"{API_BASE}/otn/leftTicket/init"
ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9"

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_OUTPUT_CHARS = 12000

TICKET_KEYS = (
    "secret_str",
    "button_text_info",
    "train_no",
    "station_train_code",
    "start_station_telecode",
    "end_station_telecode",
    "from_station_telecode",
    "to_station_telecode",
    "start_time",
    "arrive_time",
    "lishi",
    "can_web_buy",
    "yp_info",
    "start_train_date",
    "train_seat_feature",
    "location_code",
    "from_station_no",
    "to_station_no",
    "is_support_card",
    "controlled_train_flag",
    "gg_num",
    "gr_num",
    "qt_num",
    "rw_num",
    "rz_num",
    "tz_num",
    "wz_num",
    "yb_num",
    "yw_num",
    "yz_num",
    "ze_num",
    "zy_num",
    "swz_num",
    "srrb_num",
    "yp_ex",
    "seat_types",
    "exchange_train_flag",
    "houbu_train_flag",
    "houbu_seat_limit",
    "yp_info_new",
    "f40",
    "f41",
    "f42",
    "f43",
    "f44",
    "f45",
    "dw_flag",
    "f47",
    "stopcheck_time",
    "country_flag",
    "local_arrive_time",
    "local_start_time",
    "f52",
    "bed_level_info",
    "seat_discount_info",
    "sale_time",
    "f56",
)

SEAT_TYPES = {
    "9": ("商务座", "swz"),
    "P": ("特等座", "tz"),
    "M": ("一等座", "zy"),
    "D": ("优选一等座", "zy"),
    "O": ("二等座", "ze"),
    "S": ("二等包座", "ze"),
    "6": ("高级软卧", "gr"),
    "A": ("高级动卧", "gr"),
    "4": ("软卧", "rw"),
    "I": ("一等卧", "rw"),
    "F": ("动卧", "rw"),
    "3": ("硬卧", "yw"),
    "J": ("二等卧", "yw"),
    "2": ("软座", "rz"),
    "1": ("硬座", "yz"),
    "W": ("无座", "wz"),
    "WZ": ("无座", "wz"),
    "H": ("其他", "qt"),
}

DW_FLAGS = (
    "智能动车组",
    "复兴号",
    "静音车厢",
    "温馨动卧",
    "动感号",
    "支持选铺",
    "老年优惠",
)

_STATION_PAGE_RE = re.compile(r"(/script/core/common/station_name[^\"']*?\.js)")
_TICKET_PATH_RE = re.compile(r"var CLeftTicketUrl = '(.+?)'")
_LC_PATH_RE = re.compile(r"var lc_search_url = '(.+?)'")
_TRAIN_TYPES_RE = re.compile(r"^[GDZTKOFS]*$")


class RailwayError(RuntimeError):
    """Machine-readable failure raised by the railway tools."""

    def __init__(
        self,
        code: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.extra = dict(extra or {})
        super().__init__(message)


def _error(exc: RailwayError) -> dict[str, Any]:
    payload = {"ok": False, "code": exc.code, **exc.extra}
    return tool_error(exc.message, payload)


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + "\n…（结果较长，已截断）", True


def _clamp_int(value: Any, *, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "是", "on"}


def _today() -> date_cls:
    return datetime.now(ZoneInfo(settings.usage_timezone)).date()


def _parse_date(value: Any) -> date_cls:
    text = str(value or "").strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as exc:
        raise RailwayError(
            "DATE_INVALID",
            f"日期格式不正确：{text or '空'}。请使用 YYYY-MM-DD，例如 {_today().isoformat()}。",
        ) from exc
    if parsed < _today():
        raise RailwayError(
            "DATE_PAST",
            f"查询日期 {parsed.isoformat()} 早于今天（{_today().isoformat()}），12306 只能查当天及以后的余票。",
        )
    return parsed


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=settings.railway_timeout_seconds,
        trust_env=settings.railway_trust_env,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept-Language": ACCEPT_LANGUAGE},
    )


async def _fetch_text(url: str, *, headers: dict[str, str] | None = None) -> tuple[str, dict[str, str]]:
    try:
        async with _client() as client:
            response = await client.get(url, headers=headers or {})
    except httpx.TimeoutException as exc:
        raise RailwayError("TIMEOUT", "12306 请求超时，请稍后重试。") from exc
    except httpx.HTTPError as exc:
        logger.warning("[railway] network error url={} type={}", url, type(exc).__name__)
        raise RailwayError("NETWORK_ERROR", "无法连接 12306，请检查网络后重试。") from exc
    if response.status_code == 429:
        raise RailwayError("RATE_LIMITED", "12306 访问过于频繁，请稍后重试。")
    if response.status_code >= 400:
        raise RailwayError(
            "HTTP_ERROR",
            f"12306 返回 HTTP {response.status_code}，请稍后重试。",
            {"status": response.status_code},
        )
    cookies = {key: value for key, value in response.cookies.items()}
    return response.text, cookies


async def _request_json(
    url: str,
    params: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    try:
        async with _client() as client:
            response = await client.get(url, params=params or {}, headers=headers or {})
    except httpx.TimeoutException as exc:
        raise RailwayError("TIMEOUT", "12306 请求超时，请稍后重试。") from exc
    except httpx.HTTPError as exc:
        logger.warning("[railway] network error url={} type={}", url, type(exc).__name__)
        raise RailwayError("NETWORK_ERROR", "无法连接 12306，请检查网络后重试。") from exc
    if response.status_code == 429:
        raise RailwayError("RATE_LIMITED", "12306 访问过于频繁，请稍后重试。")
    if response.status_code >= 400:
        raise RailwayError(
            "HTTP_ERROR",
            f"12306 返回 HTTP {response.status_code}，请稍后重试。",
            {"status": response.status_code},
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise RailwayError("BAD_RESPONSE", "12306 返回了非 JSON 响应，请稍后重试。") from exc
    if not isinstance(data, dict):
        raise RailwayError("BAD_RESPONSE", "12306 返回格式异常，请稍后重试。")
    return data


# ---------------------------------------------------------------------------
# station index
# ---------------------------------------------------------------------------


def _clean_station_text(value: Any) -> str:
    text = str(value or "").replace("\u3000", " ").strip()
    text = re.sub(r"\s+", "", text)
    return text


def _normalize_station_key(value: Any) -> str:
    text = _clean_station_text(value)
    for suffix in ("火车站", "车站", "站"):
        if len(text) > len(suffix) and text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    if len(text) > 1 and text.endswith("市"):
        text = text[:-1]
    return text


def build_station_index(rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_code: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    by_city: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        code = _clean_station_text(row.get("code")).upper()
        name = _clean_station_text(row.get("name"))
        if not code or not name:
            continue
        item = {
            "code": code,
            "name": name,
            "pinyin": _clean_station_text(row.get("pinyin")),
            "city": _clean_station_text(row.get("city")),
        }
        by_code[code] = item
        by_name[name] = item
        if item["city"]:
            by_city.setdefault(item["city"], []).append(item)
    for stations in by_city.values():
        stations.sort(
            key=lambda item: (
                0 if item["name"] == item["city"] else 1 if item["name"].startswith(item["city"]) else 2,
                item["name"],
            )
        )
    return {"by_code": by_code, "by_name": by_name, "by_city": by_city, "fetched_at": time.time()}


def parse_station_js(text: str) -> dict[str, Any]:
    if "station_names" not in text or "='" not in text:
        raise RailwayError("BAD_RESPONSE", "12306 车站数据格式异常。")
    body = text.split("='", 1)[1].rsplit("';", 1)[0]
    fields = body.split("|")
    rows: list[dict[str, Any]] = []
    for offset in range(0, len(fields) - 9, 10):
        group = fields[offset : offset + 10]
        rows.append({"name": group[1], "code": group[2], "pinyin": group[3], "city": group[7]})
    if len(rows) < 500:
        raise RailwayError("BAD_RESPONSE", "12306 车站数据不完整，请稍后重试。")
    return build_station_index(rows)


def _read_station_cache() -> dict[str, Any] | None:
    path = Path(settings.railway_station_cache_path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rows = payload.get("stations") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    return build_station_index([row for row in rows if isinstance(row, dict)])


def _write_station_cache(index: dict[str, Any]) -> None:
    path = Path(settings.railway_station_cache_path)
    rows = [
        {"name": item["name"], "code": item["code"], "pinyin": item["pinyin"], "city": item["city"]}
        for item in index["by_code"].values()
    ]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"stations": rows}, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        logger.warning("[railway] station cache write failed: {}", type(exc).__name__)


_stations: dict[str, Any] | None = None
_stations_lock = asyncio.Lock()


def _station_index_fresh(index: dict[str, Any] | None) -> bool:
    if index is None:
        return False
    ttl = max(300, int(settings.railway_station_cache_seconds))
    return time.time() - float(index.get("fetched_at") or 0) < ttl


def reset_state_for_tests() -> None:
    global _stations, _ticket_state
    _stations = None
    _ticket_state = None


async def _ensure_stations() -> dict[str, Any]:
    global _stations
    if _station_index_fresh(_stations):
        return _stations  # type: ignore[return-value]
    async with _stations_lock:
        if _station_index_fresh(_stations):
            return _stations  # type: ignore[return-value]
        index: dict[str, Any] | None = None
        try:
            text, _ = await _fetch_text(STATION_JS_URL, headers={"Referer": STATION_INDEX_URL})
            index = parse_station_js(text)
        except RailwayError as exc:
            logger.warning("[railway] station js unavailable: {}", exc.code)
            try:
                page, _ = await _fetch_text(STATION_INDEX_URL)
                match = _STATION_PAGE_RE.search(page)
                if match:
                    script_url = (
                            match.group(1)
                            if match.group(1).startswith("http")
                            else STATION_INDEX_URL.rstrip("/") + match.group(1)
                        )
                    script, _ = await _fetch_text(
                        script_url,
                        headers={"Referer": STATION_INDEX_URL},
                    )
                    index = parse_station_js(script)
            except RailwayError as fallback_exc:
                logger.warning("[railway] station index fallback failed: {}", fallback_exc.code)
        if index is None:
            index = _read_station_cache()
        if index is None:
            raise RailwayError(
                "STATION_DATA_UNAVAILABLE",
                "暂时无法获取 12306 车站编码表（上游不可用且本地无缓存），请稍后重试，"
                "或直接传 3 位车站编码（如 BJP 北京、SHH 上海）。",
            )
        _write_station_cache(index)
        _stations = index
        return index


def _resolve_station(value: Any, index: dict[str, Any]) -> dict[str, Any]:
    raw = str(value or "").strip()
    if not raw:
        raise RailwayError("STATION_NOT_FOUND", "出发站或到达站不能为空。")
    upper = raw.upper()
    by_code: dict[str, dict[str, Any]] = index["by_code"]
    by_name: dict[str, dict[str, Any]] = index["by_name"]
    by_city: dict[str, list[dict[str, Any]]] = index["by_city"]
    if re.fullmatch(r"[A-Z]{3}", upper) and upper in by_code:
        return by_code[upper]
    key = _normalize_station_key(raw)
    if key in by_name:
        return by_name[key]
    if key in by_city:
        stations = by_city[key]
        for station in stations:
            if station["name"] == key:
                return station
        return stations[0]
    suggestions = get_close_matches(key, list(by_name), n=5, cutoff=0.45)
    suggestions += [city for city in get_close_matches(key, list(by_city), n=3, cutoff=0.6) if city not in suggestions]
    hint = f"，你是不是想查：{'、'.join(suggestions)}" if suggestions else ""
    raise RailwayError(
        "STATION_NOT_FOUND",
        f"未找到车站或城市「{raw}」{hint}。可先用 railway_station_lookup 查车站编码。",
        {"suggestions": suggestions},
    )


# ---------------------------------------------------------------------------
# 12306 request state (cookie + dynamic query paths)
# ---------------------------------------------------------------------------

_ticket_state: dict[str, Any] | None = None
_ticket_lock = asyncio.Lock()


def _ticket_state_fresh() -> bool:
    if _ticket_state is None:
        return False
    return time.monotonic() - float(_ticket_state.get("at") or 0) < 300


async def _ticket_bootstrap(force: bool = False) -> dict[str, Any]:
    global _ticket_state
    if not force and _ticket_state_fresh():
        return _ticket_state  # type: ignore[return-value]
    async with _ticket_lock:
        if not force and _ticket_state_fresh():
            return _ticket_state  # type: ignore[return-value]
        text, cookies = await _fetch_text(
            f"{API_BASE}/otn/leftTicket/init", headers={"Referer": REFERER}
        )
        match = _TICKET_PATH_RE.search(text)
        path = match.group(1) if match else "leftTicket/query"
        _ticket_state = {
            "cookies": cookies,
            "path": path.lstrip("/").removeprefix("otn/"),
            "at": time.monotonic(),
        }
        return _ticket_state


def _cookie_header(state: dict[str, Any]) -> str:
    return "; ".join(f"{key}={value}" for key, value in state["cookies"].items())


async def _query_left_tickets(date: str, from_code: str, to_code: str) -> dict[str, Any]:
    last_error: RailwayError | None = None
    for attempt in (0, 1):
        state = await _ticket_bootstrap(force=attempt == 1)
        params = {
            "leftTicketDTO.train_date": date,
            "leftTicketDTO.from_station": from_code,
            "leftTicketDTO.to_station": to_code,
            "purpose_codes": "ADULT",
        }
        data = await _request_json(
            f"{API_BASE}/otn/{state['path']}",
            params,
            headers={"Referer": REFERER, "Cookie": _cookie_header(state)},
        )
        payload = data.get("data")
        if isinstance(payload, dict) and isinstance(payload.get("result"), list):
            return payload
        message = str(data.get("messages") or data.get("message") or "").strip()
        last_error = RailwayError(
            "UPSTREAM_BLOCKED",
            "12306 拒绝了余票查询" + (f"：{message}" if message else "，请稍后重试。"),
        )
        logger.warning("[railway] ticket query rejected attempt={} message={}", attempt, message[:120])
    raise last_error or RailwayError("UPSTREAM_BLOCKED", "12306 余票查询失败，请稍后重试。")


async def _lc_path(force: bool = False) -> str:
    state = _ticket_state or {}
    cached = state.get("lc_path")
    if not force and cached and _ticket_state_fresh():
        return str(cached)
    text, _ = await _fetch_text(
        f"{API_BASE}/otn/lcQuery/init",
        headers={"Referer": REFERER, "Accept-Language": ACCEPT_LANGUAGE},
    )
    match = _LC_PATH_RE.search(text)
    path = match.group(1) if match else "/lcquery/queryG"
    if _ticket_state is not None:
        _ticket_state["lc_path"] = path
    return path


async def _query_interline(
    *,
    date: str,
    from_code: str,
    to_code: str,
    middle_code: str,
    show_no_seat: bool,
    target: int,
) -> list[dict[str, Any]]:
    state = await _ticket_bootstrap()
    path = await _lc_path()
    url = path if path.startswith("http") else f"{API_BASE}{path if path.startswith('/') else '/' + path}"
    params = {
        "train_date": date,
        "from_station_telecode": from_code,
        "to_station_telecode": to_code,
        "middle_station": middle_code,
        "result_index": "0",
        "can_query": "Y",
        "isShowWZ": "Y" if show_no_seat else "N",
        "purpose_codes": "00",
        "channel": "E",
    }
    collected: list[dict[str, Any]] = []
    for page in range(5):
        data = await _request_json(url, params, headers={"Referer": REFERER, "Cookie": _cookie_header(state)})
        payload = data.get("data")
        if isinstance(payload, str):
            message = str(data.get("errorMsg") or payload).strip()
            if page == 0:
                raise RailwayError("NO_INTERLINE", f"未查到相关中转方案：{message}")
            break
        if not isinstance(payload, dict):
            raise RailwayError("UPSTREAM_BLOCKED", "12306 中转查询返回格式异常，请稍后重试。")
        rows = payload.get("middleList")
        before = len(collected)
        if isinstance(rows, list):
            collected.extend(item for item in rows if isinstance(item, dict))
        if len(collected) >= target or payload.get("can_query") == "N":
            break
        next_index = str(payload.get("result_index") or "")
        if not rows or next_index == params["result_index"]:
            logger.warning("[railway] interline pagination stuck at index={}", next_index)
            break
        params["result_index"] = next_index
        if len(collected) == before:
            break
    return collected


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------


def _split_row(row: str) -> dict[str, str]:
    values = row.split("|")
    return {
        key: values[index] if index < len(values) else ""
        for index, key in enumerate(TICKET_KEYS)
    }


def _seat_status(raw: Any) -> tuple[str, int | None, bool]:
    text = str(raw if raw is not None else "").strip()
    if text.isdigit():
        count = int(text)
        return (f"{count}张" if count else "无票"), count, count > 0
    if text in {"有", "充足"}:
        return "有票", None, True
    if text in {"无", "--", "", "None"}:
        return "无票", 0, False
    if text == "候补":
        return "候补", 0, False
    if text == "*":
        return "未起售", None, False
    return f"{text}票", None, True


def _extract_seats(row: dict[str, str], *, yp_info_key: str = "yp_info_new") -> list[dict[str, Any]]:
    yp_info = row.get(yp_info_key) or ""
    if not yp_info.strip():
        yp_info = row.get("yp_info") or ""
    discount_info = row.get("seat_discount_info") or ""
    discounts: dict[str, int] = {}
    for offset in range(0, max(0, len(discount_info) - 4), 5):
        chunk = discount_info[offset : offset + 5]
        if len(chunk) == 5 and chunk[1:].isdigit():
            discounts[chunk[0]] = int(chunk[1:])
    seats: list[dict[str, Any]] = []
    for offset in range(0, max(0, len(yp_info) - 9), 10):
        chunk = yp_info[offset : offset + 10]
        if len(chunk) < 10 or not chunk[1:6].isdigit():
            continue
        price_tenth = int(chunk[6:10]) if chunk[6:10].isdigit() else 0
        if price_tenth >= 3000:
            code = "W"
        elif chunk[0] not in SEAT_TYPES:
            code = "H"
        else:
            code = chunk[0]
        name, short = SEAT_TYPES[code]
        status, remaining, available = _seat_status(row.get(f"{short}_num"))
        seats.append(
            {
                "name": name,
                "price": int(chunk[1:6]) / 10,
                "status": status,
                "remaining": remaining,
                "available": available,
                "discount": discounts.get(code),
            }
        )
    return seats


def _extract_features(raw: str) -> list[str]:
    parts = str(raw or "").split("#")
    features: list[str] = []
    if parts and parts[0] == "5":
        features.append(DW_FLAGS[0])
    if len(parts) > 1 and parts[1] == "1":
        features.append(DW_FLAGS[1])
    if len(parts) > 2:
        if parts[2].startswith("Q"):
            features.append(DW_FLAGS[2])
        elif parts[2].startswith("R"):
            features.append(DW_FLAGS[3])
    if len(parts) > 5 and parts[5] == "D":
        features.append(DW_FLAGS[4])
    if len(parts) > 6 and parts[6] != "z":
        features.append(DW_FLAGS[5])
    if len(parts) > 7 and parts[7] != "z":
        features.append(DW_FLAGS[6])
    return features


def _duration_minutes(lishi: str) -> int:
    try:
        hours, minutes = str(lishi).split(":")[:2]
        return int(hours) * 60 + int(minutes)
    except (TypeError, ValueError):
        return 0


def _parse_ticket(row_text: str, station_map: dict[str, str]) -> dict[str, Any] | None:
    row = _split_row(row_text)
    code = row.get("station_train_code", "")
    if not code:
        return None
    start_train_date = row.get("start_train_date") or ""
    start_time = row.get("start_time") or ""
    minutes = _duration_minutes(row.get("lishi"))
    arrive_date = ""
    try:
        start_dt = datetime.strptime(f"{start_train_date} {start_time}", "%Y%m%d %H:%M")
        arrive_date = (start_dt + timedelta(minutes=minutes)).strftime("%Y-%m-%d")
    except ValueError:
        pass
    from_code = row.get("from_station_telecode", "")
    to_code = row.get("to_station_telecode", "")
    can_buy = row.get("can_web_buy", "")
    sale_raw = row.get("sale_time", "")
    sale_time = ""
    if len(sale_raw) == 12 and sale_raw.isdigit():
        sale_time = (
            f"{sale_raw[:4]}-{sale_raw[4:6]}-{sale_raw[6:8]} "
            f"{sale_raw[8:10]}:{sale_raw[10:12]}"
        )
    return {
        "train_code": code,
        "train_no": row.get("train_no", ""),
        "from_station": station_map.get(from_code, from_code),
        "to_station": station_map.get(to_code, to_code),
        "from_code": from_code,
        "to_code": to_code,
        "start_date": (
            f"{start_train_date[:4]}-{start_train_date[4:6]}-{start_train_date[6:8]}"
            if len(start_train_date) == 8
            else start_train_date
        ),
        "start_time": start_time,
        "arrive_date": arrive_date,
        "arrive_time": row.get("arrive_time", ""),
        "duration": row.get("lishi", ""),
        "duration_minutes": minutes,
        "features": _extract_features(row.get("dw_flag", "")),
        "bookable": can_buy == "Y",
        "sale_status": (
            "not_yet" if can_buy == "IS_TIME_NOT_BUY"
            else "onsale" if can_buy == "Y"
            else "suspended"
        ),
        "sale_time": sale_time,
        "seats": [seat for seat in _extract_seats(row) if seat["price"] > 0],
    }


def _train_type_match(ticket: dict[str, Any], flags: str) -> bool:
    if not flags:
        return True
    code = str(ticket.get("train_code") or "")
    for flag in flags:
        if flag == "G" and (code.startswith("G") or code.startswith("C")):
            return True
        if flag in {"D", "Z", "T", "K"} and code.startswith(flag):
            return True
        if flag == "O" and code[:1] not in {"G", "C", "D", "Z", "T", "K"}:
            return True
        if flag == "F" and "复兴号" in ticket.get("features", []):
            return True
        if flag == "S" and "智能动车组" in ticket.get("features", []):
            return True
    return False


def _filter_tickets(
    tickets: list[dict[str, Any]],
    *,
    train_types: str,
    earliest_hour: int,
    latest_hour: int,
    sort: str,
    reverse: bool,
) -> list[dict[str, Any]]:
    result = [ticket for ticket in tickets if _train_type_match(ticket, train_types)]
    result = [
        ticket
        for ticket in result
        if earliest_hour <= int(str(ticket["start_time"]).split(":")[0] or 0) < latest_hour
    ]
    if sort == "start":
        result.sort(key=lambda item: item["start_time"])
    elif sort == "arrive":
        result.sort(key=lambda item: (item.get("arrive_date", ""), item["arrive_time"]))
    elif sort == "duration":
        result.sort(key=lambda item: item["duration_minutes"])
    if reverse:
        result.reverse()
    return result


def _money(value: Any) -> str:
    number = float(value or 0)
    return f"{number:g}"


def _hours_minutes(minutes: int) -> str:
    if minutes <= 0:
        return "未知"
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours}小时{rest}分"
    if hours:
        return f"{hours}小时"
    return f"{rest}分"


def _render_tickets(tickets: list[dict[str, Any]], total: int, date_text: str, from_name: str, to_name: str) -> str:
    if not tickets:
        return f"{date_text} {from_name} → {to_name} 没有查到符合条件的车次。"
    lines = [f"{date_text} {from_name} → {to_name}：共 {total} 趟，显示 {len(tickets)} 趟"]
    for index, ticket in enumerate(tickets, start=1):
        arrive_suffix = ""
        if ticket["arrive_date"] and ticket["arrive_date"] != ticket["start_date"]:
            arrive_suffix = f"（{ticket['arrive_date']} 到达）"
        status_suffix = ""
        if ticket.get("sale_status") == "not_yet":
            status_suffix = (
                f"（未起售，{ticket['sale_time']} 开售）"
                if ticket.get("sale_time")
                else "（未起售）"
            )
        elif ticket.get("sale_status") == "suspended":
            status_suffix = "（暂停发售）"
        lines.append(
            f"{index}. {ticket['train_code']} {ticket['from_station']} {ticket['start_time']} → "
            f"{ticket['to_station']} {ticket['arrive_time']}{arrive_suffix}，"
            f"{_hours_minutes(ticket['duration_minutes'])}{status_suffix}"
        )
        if ticket["seats"]:
            seat_text = "｜".join(
                f"{seat['name']} ¥{_money(seat['price'])}（{seat['status']}）" for seat in ticket["seats"]
            )
            lines.append(f"   {seat_text}")
        if ticket["features"]:
            lines.append(f"   {'｜'.join(ticket['features'])}")
    return _truncate("\n".join(lines))[0]


def _parse_interline_leg(raw: dict[str, Any]) -> dict[str, Any]:
    row = {
        key: str(raw.get(key) or "")
        for key in TICKET_KEYS
    }
    for key in ("train_no", "station_train_code", "start_time", "arrive_time", "lishi"):
        row[key] = str(raw.get(key) or row.get(key) or "")
    row["start_train_date"] = str(raw.get("start_train_date") or "")
    row["seat_discount_info"] = str(raw.get("seat_discount_info") or "")
    row["dw_flag"] = str(raw.get("dw_flag") or "")
    seats = [seat for seat in _extract_seats(row, yp_info_key="yp_info") if seat["price"] > 0]
    minutes = _duration_minutes(row.get("lishi"))
    arrive_date = ""
    try:
        start_dt = datetime.strptime(f"{row['start_train_date']} {row['start_time']}", "%Y%m%d %H:%M")
        arrive_date = (start_dt + timedelta(minutes=minutes)).strftime("%Y-%m-%d")
    except ValueError:
        pass
    return {
        "train_code": row["station_train_code"],
        "from_station": str(raw.get("from_station_name") or ""),
        "to_station": str(raw.get("to_station_name") or ""),
        "start_date": row["start_train_date"],
        "start_time": row["start_time"],
        "arrive_date": arrive_date,
        "arrive_time": row["arrive_time"],
        "duration": row["lishi"],
        "duration_minutes": minutes,
        "features": _extract_features(row["dw_flag"]),
        "seats": seats,
    }


def _parse_interline_plan(raw: dict[str, Any]) -> dict[str, Any] | None:
    legs_raw = raw.get("fullList")
    if not isinstance(legs_raw, list) or not legs_raw:
        return None
    legs = [_parse_interline_leg(item) for item in legs_raw if isinstance(item, dict)]
    if not legs:
        return None
    total_text = str(raw.get("all_lishi") or "")
    total_minutes = 0
    match = re.search(r"(?:(\d+)小时)?(?:(\d+)分钟)?", total_text)
    if match and (match.group(1) or match.group(2)):
        total_minutes = int(match.group(1) or 0) * 60 + int(match.group(2) or 0)
    if not total_minutes:
        total_minutes = sum(leg["duration_minutes"] for leg in legs)
    same_train = str(raw.get("same_train") or "") == "Y"
    same_station = str(raw.get("same_station") or "") == "0"
    return {
        "start_date": str(raw.get("train_date") or ""),
        "start_time": str(raw.get("start_time") or ""),
        "arrive_date": str(raw.get("arrive_date") or ""),
        "arrive_time": str(raw.get("arrive_time") or ""),
        "from_station": str(raw.get("from_station_name") or ""),
        "middle_station": str(raw.get("middle_station_name") or ""),
        "to_station": str(raw.get("end_station_name") or ""),
        "wait_time": str(raw.get("wait_time") or ""),
        "duration": _hours_minutes(total_minutes),
        "duration_minutes": total_minutes,
        "transfer": "同车换乘" if same_train else ("同站换乘" if same_station else "换站换乘"),
        "legs": legs,
    }


def _render_interline(plans: list[dict[str, Any]], date_text: str, from_name: str, to_name: str) -> str:
    if not plans:
        return f"{date_text} {from_name} → {to_name} 没有查到中转方案，可以尝试调整出发时间或中转站。"
    lines = [f"{date_text} {from_name} → {to_name}：共 {len(plans)} 个中转方案"]
    for index, plan in enumerate(plans, start=1):
        lines.append(
            f"{index}. {plan['start_date']} {plan['start_time']} → {plan['arrive_date']} {plan['arrive_time']}，"
            f"{plan['duration']}，{plan['transfer']}，中转等待 {plan['wait_time'] or '未知'}"
        )
        lines.append(f"   {plan['from_station']} → {plan['middle_station']} → {plan['to_station']}")
        for leg in plan["legs"]:
            line = (
                f"   - {leg['train_code']} {leg['from_station']} {leg['start_time']} → "
                f"{leg['to_station']} {leg['arrive_time']}（{_hours_minutes(leg['duration_minutes'])}）"
            )
            if leg["seats"]:
                line += "：" + "｜".join(
                    f"{seat['name']} ¥{_money(seat['price'])}（{seat['status']}）" for seat in leg["seats"]
                )
            lines.append(line)
    return _truncate("\n".join(lines))[0]


async def _query_route(train_code: str, depart_date: str) -> list[dict[str, Any]]:
    data = await _request_json(
        f"{SEARCH_API_BASE}/search/v1/train/search",
        {"keyword": train_code, "date": depart_date.replace("-", "")},
    )
    rows = data.get("data")
    if not isinstance(rows, list):
        message = str(data.get("errorMsg") or data.get("messages") or "").strip()
        raise RailwayError(
            "UPSTREAM_ERROR",
            "12306 车次搜索失败" + (f"：{message}" if message else "，请稍后重试。"),
        )
    if not rows:
        raise RailwayError("TRAIN_NOT_FOUND", f"未查询到车次 {train_code}（{depart_date}）。")
    target = next(
        (row for row in rows if str(row.get("station_train_code", "")).upper() == train_code.upper()),
        rows[0],
    )
    train_no = str(target.get("train_no") or "")
    if not train_no:
        raise RailwayError("TRAIN_NOT_FOUND", f"未查询到车次 {train_code} 的运行图信息。")
    state = await _ticket_bootstrap()
    data = await _request_json(
        f"{API_BASE}/otn/queryTrainInfo/query",
        {
            "leftTicketDTO.train_no": train_no,
            "leftTicketDTO.train_date": depart_date,
            "rand_code": "",
        },
        headers={"Referer": REFERER, "Cookie": _cookie_header(state)},
    )
    payload = data.get("data")
    stations = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(stations, list) or not stations:
        raise RailwayError("TRAIN_NOT_FOUND", f"未查询到车次 {train_code} 的经停站信息。")
    return [item for item in stations if isinstance(item, dict)]


def _render_route(train_code: str, rows: list[dict[str, Any]], depart_date: str) -> str:
    first = rows[0]
    train_class = str(first.get("train_class_name") or "").strip()
    service_type = str(first.get("service_type") or "")
    title = f"{train_code}（{depart_date}）"
    if train_class:
        title += f"，{train_class}"
    if service_type:
        title += "，有空调" if service_type != "0" else "，无空调"
    lines = [title]
    for index, row in enumerate(rows, start=1):
        arrive = str(row.get("arrive_time") or "")
        start = str(row.get("start_time") or "")
        day = str(row.get("arrive_day_str") or "")
        running = str(row.get("running_time") or "")
        stop = ""
        if index not in (1, len(rows)) and ":" in arrive and ":" in start:
            try:
                arrive_dt = datetime.strptime(arrive, "%H:%M")
                start_dt = datetime.strptime(start, "%H:%M")
                if start_dt < arrive_dt:
                    start_dt += timedelta(days=1)
                minutes = int((start_dt - arrive_dt).total_seconds() // 60)
                stop = f"，停 {minutes} 分"
            except ValueError:
                pass
        lines.append(
            f"{index}. {row.get('station_name', '')} 到 {arrive or '--'} / 发 {start or '--'}"
            f"{stop}（{day}累计 {running}）".replace("累计 ", "")
        )
    return _truncate("\n".join(lines))[0]


# ---------------------------------------------------------------------------
# handlers
# ---------------------------------------------------------------------------


async def handle_station_lookup(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    city = str(args.get("city") or "").strip()
    names = str(args.get("station_names") or "").strip()
    if not city and not names:
        return tool_error(
            "请至少提供 city（城市名，返回该城市所有车站）或 station_names（车站名，多个用 | 分隔）。",
            {"ok": False, "code": "ARGUMENT_MISSING"},
        )
    try:
        index = await _ensure_stations()
        if city:
            key = _normalize_station_key(city)
            stations = index["by_city"].get(key)
            if not stations:
                suggestions = get_close_matches(key, list(index["by_city"]), n=5, cutoff=0.5)
                hint = f"，你是不是想查：{'、'.join(suggestions)}" if suggestions else ""
                return tool_error(
                    f"未找到城市「{city}」的车站{hint}。",
                    {"ok": False, "code": "CITY_NOT_FOUND", "suggestions": suggestions},
                )
            limit = _clamp_int(args.get("limit"), default=40, low=1, high=200)
            shown = stations[:limit]
            heading = f"{key} 共 {len(stations)} 个车站"
            if len(shown) < len(stations):
                heading += f"，显示前 {len(shown)} 个"
            text = heading + "：" + "、".join(f"{item['name']}({item['code']})" for item in shown)
            return tool_ok(
                text,
                {
                    "ok": True,
                    "city": key,
                    "count": len(shown),
                    "total": len(stations),
                    "stations": shown,
                    "truncated": len(shown) < len(stations),
                },
                usable=bool(shown),
            )

        found: list[dict[str, Any]] = []
        missing: list[str] = []
        for name in [part.strip() for part in names.split("|") if part.strip()]:
            station = index["by_name"].get(_normalize_station_key(name))
            if station is None:
                missing.append(name)
            else:
                found.append(station)
        if not found:
            suggestions: list[str] = []
            for name in missing:
                suggestions.extend(get_close_matches(name, list(index["by_name"]), n=3, cutoff=0.45))
            hint = f"，你是不是想查：{'、'.join(dict.fromkeys(suggestions))}" if suggestions else ""
            return tool_error(
                f"未找到车站：{'、'.join(missing)}{hint}。",
                {"ok": False, "code": "STATION_NOT_FOUND", "missing": missing, "suggestions": suggestions},
            )
        text = "；".join(f"{item['name']}：{item['code']}" for item in found)
        if missing:
            text += f"；未找到：{'、'.join(missing)}"
        return tool_ok(
            text,
            {"ok": True, "stations": found, "missing": missing},
            usable=True,
        )
    except RailwayError as exc:
        return _error(exc)


async def handle_search_tickets(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    try:
        query_date = _parse_date(args.get("date"))
        index = await _ensure_stations()
        from_station = _resolve_station(args.get("from_station"), index)
        to_station = _resolve_station(args.get("to_station"), index)
        train_types = str(args.get("train_types") or "").strip().upper()
        if not _TRAIN_TYPES_RE.fullmatch(train_types):
            return tool_error(
                f"train_types 只能由 G/D/Z/T/K/O/F/S 组合，收到「{train_types}」。",
                {"ok": False, "code": "TRAIN_TYPES_INVALID"},
            )
        earliest = _clamp_int(args.get("earliest_hour"), default=0, low=0, high=24)
        latest = _clamp_int(args.get("latest_hour"), default=24, low=0, high=24)
        if latest <= earliest:
            return tool_error(
                "latest_hour 必须大于 earliest_hour。",
                {"ok": False, "code": "TIME_WINDOW_INVALID"},
            )
        sort = str(args.get("sort") or "").strip()
        if sort not in {"", "start", "arrive", "duration"}:
            return tool_error(
                "sort 仅支持 start / arrive / duration。",
                {"ok": False, "code": "SORT_INVALID"},
            )
        limit = _clamp_int(args.get("limit"), default=DEFAULT_LIMIT, low=1, high=MAX_LIMIT)

        payload = await _query_left_tickets(query_date.isoformat(), from_station["code"], to_station["code"])
        station_map = {
            str(key): str(value)
            for key, value in (payload.get("map") or {}).items()
        }
        for item in index["by_code"].values():
            station_map.setdefault(item["code"], item["name"])
        tickets = [
            parsed
            for parsed in (
                _parse_ticket(row, station_map)
                for row in payload.get("result") or []
                if isinstance(row, str)
            )
            if parsed is not None
        ]
        filtered = _filter_tickets(
            tickets,
            train_types=train_types,
            earliest_hour=earliest,
            latest_hour=latest,
            sort=sort,
            reverse=_as_bool(args.get("sort_reverse")),
        )
        items = filtered[:limit]
        text = _render_tickets(
            items,
            len(filtered),
            query_date.isoformat(),
            from_station["name"],
            to_station["name"],
        )
        structured = {
            "ok": True,
            "date": query_date.isoformat(),
            "from_station": from_station,
            "to_station": to_station,
            "train_types": train_types,
            "count": len(items),
            "total": len(filtered),
            "items": items,
            "truncated": len(filtered) > len(items),
        }
        return tool_ok(text, structured, usable=bool(items))
    except RailwayError as exc:
        return _error(exc)


async def handle_interline_tickets(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    try:
        query_date = _parse_date(args.get("date"))
        index = await _ensure_stations()
        from_station = _resolve_station(args.get("from_station"), index)
        to_station = _resolve_station(args.get("to_station"), index)
        middle_raw = str(args.get("middle_station") or "").strip()
        middle_station = _resolve_station(middle_raw, index) if middle_raw else None
        train_types = str(args.get("train_types") or "").strip().upper()
        if not _TRAIN_TYPES_RE.fullmatch(train_types):
            return tool_error(
                f"train_types 只能由 G/D/Z/T/K/O/F/S 组合，收到「{train_types}」。",
                {"ok": False, "code": "TRAIN_TYPES_INVALID"},
            )
        earliest = _clamp_int(args.get("earliest_hour"), default=0, low=0, high=24)
        latest = _clamp_int(args.get("latest_hour"), default=24, low=0, high=24)
        if latest <= earliest:
            return tool_error(
                "latest_hour 必须大于 earliest_hour。",
                {"ok": False, "code": "TIME_WINDOW_INVALID"},
            )
        limit = _clamp_int(args.get("limit"), default=10, low=1, high=20)
        rows = await _query_interline(
            date=query_date.isoformat(),
            from_code=from_station["code"],
            to_code=to_station["code"],
            middle_code=middle_station["code"] if middle_station else "",
            show_no_seat=_as_bool(args.get("include_no_seat")),
            target=limit,
        )
        plans = [plan for plan in (_parse_interline_plan(row) for row in rows) if plan is not None]
        if train_types:
            plans = [
                plan
                for plan in plans
                if any(_train_type_match(leg, train_types) for leg in plan["legs"])
            ]
        plans = [
            plan
            for plan in plans
            if earliest <= int(str(plan["start_time"]).split(":")[0] or 0) < latest
        ]
        sort = str(args.get("sort") or "").strip()
        if sort == "duration":
            plans.sort(key=lambda item: item["duration_minutes"])
        elif sort == "start":
            plans.sort(key=lambda item: item["start_time"])
        if _as_bool(args.get("sort_reverse")):
            plans.reverse()
        plans = plans[:limit]
        text = _render_interline(
            plans, query_date.isoformat(), from_station["name"], to_station["name"]
        )
        structured = {
            "ok": True,
            "date": query_date.isoformat(),
            "from_station": from_station,
            "to_station": to_station,
            "middle_station": middle_station,
            "count": len(plans),
            "items": plans,
        }
        return tool_ok(text, structured, usable=bool(plans))
    except RailwayError as exc:
        if exc.code == "NO_INTERLINE":
            return tool_ok(exc.message, {"ok": True, "count": 0, "items": []}, usable=False)
        return _error(exc)


async def handle_train_route(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    train_code = str(args.get("train_code") or "").strip().upper()
    if not train_code:
        return tool_error("train_code 必填，例如 G1。", {"ok": False, "code": "ARGUMENT_MISSING"})
    try:
        query_date = _parse_date(args.get("date"))
        rows = await _query_route(train_code, query_date.isoformat())
        text = _render_route(train_code, rows, query_date.isoformat())
        stations = [
            {
                "station_name": str(row.get("station_name") or ""),
                "arrive_time": str(row.get("arrive_time") or ""),
                "start_time": str(row.get("start_time") or ""),
                "arrive_day_str": str(row.get("arrive_day_str") or ""),
                "running_time": str(row.get("running_time") or ""),
                "station_no": str(row.get("station_no") or ""),
            }
            for row in rows
        ]
        structured = {
            "ok": True,
            "train_code": train_code,
            "date": query_date.isoformat(),
            "count": len(stations),
            "stations": stations,
        }
        return tool_ok(text, structured, usable=True)
    except RailwayError as exc:
        if exc.code == "TRAIN_NOT_FOUND":
            return tool_ok(exc.message, {"ok": True, "count": 0, "stations": []}, usable=False)
        return _error(exc)


# ---------------------------------------------------------------------------
# tool definitions
# ---------------------------------------------------------------------------

_DATE_DESC = "查询日期，格式 YYYY-MM-DD；相对日期需先换算成具体日期。"

RAILWAY_STATION_LOOKUP = McpToolDefinition(
    id="railway_station_lookup",
    title="12306 车站查询",
    description=(
        "查询 12306 车站编码：传 city 返回该城市所有车站，传 station_names 返回具体车站的编码"
        "（多个车站用 | 分隔）。用户只说了城市名、或车票查询报“车站不存在”时先用它确认车站。"
    ),
    remark="内置 12306 车站表：优先拉取 kyfw 车站 JS，失败时回退索引页与本地快照。",
    input_schema={
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "城市名，例如 北京、上海。"},
            "station_names": {
                "type": "string",
                "description": "车站名，多个用 | 分隔，例如 北京南|上海虹桥。",
            },
            "limit": {
                "type": "integer",
                "description": "按城市查询时最多返回多少个车站（1-200），默认 40。",
                "default": 40,
            },
        },
    },
    output_schema={"type": "object"},
    handler=handle_station_lookup,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)

RAILWAY_SEARCH_TICKETS = McpToolDefinition(
    id="railway_search_tickets",
    title="12306 火车票查询",
    description=(
        "查询 12306 余票：按日期、出发站/城市、到达站/城市返回车次、时刻、历时、座位与票价。"
        "支持车次类型、出发时段、排序和条数限制。适合“明天北京到上海的高铁”“最便宜/最快的一班”等问题。"
    ),
    remark="内置 12306 余票查询：解析 leftTicket 接口，去除 telecode；失败统一返回错误码。",
    input_schema={
        "type": "object",
        "properties": {
            "date": {"type": "string", "description": _DATE_DESC},
            "from_station": {
                "type": "string",
                "description": "出发城市或车站名，例如 北京、北京南；也可传 3 位车站编码。",
            },
            "to_station": {
                "type": "string",
                "description": "到达城市或车站名，例如 上海、上海虹桥；也可传 3 位车站编码。",
            },
            "train_types": {
                "type": "string",
                "description": (
                "车次类型组合：G 高铁/城际、D 动车、Z 直达、T 特快、K 快速、O 其他、"
                "F 复兴号、S 智能动车；留空不筛选。"
            ),
            },
            "earliest_hour": {
                "type": "integer",
                "description": "最早出发小时（0-24），默认 0。",
                "default": 0,
            },
            "latest_hour": {
                "type": "integer",
                "description": "最迟出发小时（0-24，不含），默认 24。",
                "default": 24,
            },
            "sort": {
                "type": "string",
                "enum": ["", "start", "arrive", "duration"],
                "description": "排序：start 出发时间、arrive 到达时间、duration 历时；留空按 12306 原顺序。",
                "default": "",
            },
            "sort_reverse": {"type": "boolean", "description": "是否倒序，默认 false。", "default": False},
            "limit": {
                "type": "integer",
                "description": f"最多返回多少趟（1-{MAX_LIMIT}），默认 {DEFAULT_LIMIT}。",
                "default": DEFAULT_LIMIT,
            },
        },
        "required": ["date", "from_station", "to_station"],
    },
    output_schema={"type": "object"},
    handler=handle_search_tickets,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)

RAILWAY_INTERLINE_TICKETS = McpToolDefinition(
    id="railway_interline_tickets",
    title="12306 中转方案查询",
    description=(
        "查询 12306 中转（接续换乘）方案：当两地没有直达车或用户想换乘时使用，"
        "返回中转站、换乘方式、等待时间、总历时和每段车次的座位票价。"
    ),
    remark="内置 12306 lcQuery 中转查询；分页带进度保护，避免上游 result_index 不前进时死循环。",
    input_schema={
        "type": "object",
        "properties": {
            "date": {"type": "string", "description": _DATE_DESC},
            "from_station": {"type": "string", "description": "出发城市或车站名。"},
            "to_station": {"type": "string", "description": "到达城市或车站名。"},
            "middle_station": {"type": "string", "description": "指定中转城市或车站，可选。"},
            "include_no_seat": {"type": "boolean", "description": "是否包含无座方案，默认 false。", "default": False},
            "train_types": {
                "type": "string",
                "description": "车次类型组合（G/D/Z/T/K/O/F/S），留空不筛选。",
            },
            "earliest_hour": {"type": "integer", "description": "最早出发小时（0-24），默认 0。", "default": 0},
            "latest_hour": {"type": "integer", "description": "最迟出发小时（0-24，不含），默认 24。", "default": 24},
            "sort": {
                "type": "string",
                "enum": ["", "start", "duration"],
                "description": "排序：start 出发时间、duration 总历时；留空不排序。",
                "default": "",
            },
            "sort_reverse": {"type": "boolean", "description": "是否倒序，默认 false。", "default": False},
            "limit": {"type": "integer", "description": "最多返回多少个方案（1-20），默认 10。", "default": 10},
        },
        "required": ["date", "from_station", "to_station"],
    },
    output_schema={"type": "object"},
    handler=handle_interline_tickets,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)

RAILWAY_TRAIN_ROUTE = McpToolDefinition(
    id="railway_train_route",
    title="12306 车次经停站",
    description=(
        "查询某趟列车在指定日期的完整经停站：站序、到达/出发时间、停站时长和累计运行时间。"
        "适合“G1 都停哪些站”“这趟车几点到南京南”等问题。"
    ),
    remark="内置 12306 车次经停查询：search 接口定位 train_no，再取 queryTrainInfo。",
    input_schema={
        "type": "object",
        "properties": {
            "train_code": {"type": "string", "description": "车次，例如 G1、D2281。"},
            "date": {"type": "string", "description": _DATE_DESC},
        },
        "required": ["train_code", "date"],
    },
    output_schema={"type": "object"},
    handler=handle_train_route,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)

RAILWAY_TOOLS: tuple[McpToolDefinition, ...] = (
    RAILWAY_STATION_LOOKUP,
    RAILWAY_SEARCH_TICKETS,
    RAILWAY_INTERLINE_TICKETS,
    RAILWAY_TRAIN_ROUTE,
)