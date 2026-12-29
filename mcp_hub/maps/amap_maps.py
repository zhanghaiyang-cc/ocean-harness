"""Built-in AMap tools (geocode / POI search / route / weather / distance).

Ported from ``@amap/amap-maps-mcp-server`` 0.0.8. The upstream package exposes
12 tools over stdio; here the four direction tools are merged into one
``amap_route_plan`` (``mode`` selects walking / driving / bicycling / transit),
so the model faces fewer near-duplicate choices.

Defects fixed relative to the upstream package:

- ``maps_geo`` accepted ``city`` but never forwarded it, so ambiguous names
  could resolve to another city; ``maps_text_search`` accepted ``types`` but
  dropped it (and hid ``citylimit``). Both are now sent.
- reverse geocoding returned ``provice`` (typo) and ``city: []`` for
  municipalities, and dropped the formatted address; now normalized.
- empty upstream payloads (weather without forecasts, POI detail without
  ``pois``) crashed the handler; they now return an empty, usable=false result.
- transit segments without ``entrance`` / ``exit`` / ``railway`` produced empty
  objects; they are skipped safely.
- every request now has a timeout and HTTP/JSON guards; API failures map to
  stable error codes instead of raw ``undefined`` messages.
"""

from __future__ import annotations

import ipaddress
from typing import Any

import httpx
from loguru import logger

from app.core.config import settings
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolDefinition
from mcp_hub.credentials import get_config

CONFIG_KEY = "amap_maps"
MAX_OUTPUT_CHARS = 10000
MAX_STEPS = 20

AMAP_CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "api_key": {
            "type": "string",
            "title": "高德 Web 服务 Key",
            "description": "高德开放平台「Web 服务」类型的 Key，仅在服务端加密保存。",
            "secret": True,
        }
    },
    "required": ["api_key"],
}

_INFO_ERRORS = {
    "INVALID_USER_KEY": ("AUTH_FAILED", "高德 Key 无效：请在管理端「MCP 工具」中检查 amap_maps 的配置。"),
    "INVALID_USER_SCODE": ("AUTH_FAILED", "高德 Key 校验失败，请检查 Key 是否绑定正确的服务类型。"),
    "USERKEY_PLAT_NOMATCH": ("AUTH_FAILED", "高德 Key 与当前平台不匹配，请确认使用的是 Web 服务 Key。"),
    "INSUFFICIENT_PRIVILEGES": ("AUTH_FAILED", "高德 Key 没有调用该接口的权限，请在控制台开通。"),
    "DAILY_QUERY_OVER_LIMIT": ("QUOTA_EXCEEDED", "高德接口今日调用量已达上限，请明天再试或提升配额。"),
    "ACCESS_TOO_FREQUENT": ("RATE_LIMITED", "高德接口调用过于频繁，请稍后重试。"),
    "INVALID_PARAMS": ("BAD_ARGUMENT", "高德接口参数不合法，请检查地址、坐标或城市参数。"),
}

_WEEK_LABELS = {
    "1": "周一",
    "2": "周二",
    "3": "周三",
    "4": "周四",
    "5": "周五",
    "6": "周六",
    "7": "周日",
}

_DISTANCE_LABELS = {"0": "直线距离", "1": "驾车距离", "3": "步行距离"}


class AmapError(RuntimeError):
    def __init__(self, code: str, message: str, extra: dict[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.extra = dict(extra or {})
        super().__init__(message)


def _error(exc: AmapError) -> dict[str, Any]:
    return tool_error(exc.message, {"ok": False, "code": exc.code, **exc.extra})


def _text(value: Any, limit: int = 0) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        # AMap returns [] instead of "" for empty string fields.
        return "" if not value else _text(value[0], limit)
    if isinstance(value, dict):
        return ""
    text = str(value).strip()
    if limit > 0 and len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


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


def _as_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "是"}


def _coords(value: Any, *, field: str) -> str:
    text = str(value or "").replace("，", ",").replace(" ", "")
    parts = text.split(",")
    if len(parts) != 2:
        raise AmapError("BAD_LOCATION", f"{field} 必须是「经度,纬度」，例如 116.481,39.990。")
    try:
        lng, lat = float(parts[0]), float(parts[1])
    except ValueError as exc:
        raise AmapError("BAD_LOCATION", f"{field} 坐标不是数字：{text}。") from exc
    if not (-180 <= lng <= 180 and -90 <= lat <= 90):
        raise AmapError("BAD_LOCATION", f"{field} 坐标超出范围：{text}。")

    def _trim(number: float) -> str:
        return f"{number:.6f}".rstrip("0").rstrip(".")

    return f"{_trim(lng)},{_trim(lat)}"


def _poi_urls(raw: Any) -> list[str]:
    urls: list[str] = []
    for photo in raw if isinstance(raw, list) else []:
        if isinstance(photo, dict):
            url = _text(photo.get("url"))
            if url:
                urls.append(url)
        elif isinstance(photo, str) and photo.strip():
            urls.append(photo.strip())
    return urls


def _meters(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _area_text(*parts: Any) -> str:
    seen: list[str] = []
    for raw in parts:
        text = _text(raw)
        if text and text not in seen:
            seen.append(text)
    return "".join(seen)


def _pretty_type(value: Any) -> str:
    text = _text(value)
    return "；".join(dict.fromkeys(part for part in text.split(";") if part))


def _fmt_distance(value: Any) -> str:
    meters = _meters(value)
    if meters is None:
        return "距离未知"
    if meters >= 1000:
        return f"{meters / 1000:.1f} 公里"
    return f"{meters:.0f} 米"


def _fmt_duration(value: Any) -> str:
    seconds_value = _meters(value)
    if seconds_value is None or seconds_value <= 0:
        return "耗时未知"
    seconds = int(seconds_value)
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours and minutes:
        return f"{hours} 小时 {minutes} 分"
    if hours:
        return f"{hours} 小时"
    return f"{max(1, minutes)} 分钟"


def _normalize_poi(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = _text(raw.get("name"))
    if not name:
        return None
    return {
        "id": _text(raw.get("id")),
        "name": name,
        "type": _text(raw.get("type")),
        "typecode": _text(raw.get("typecode")),
        "address": _text(raw.get("address")),
        "location": _text(raw.get("location")),
        "city": _text(raw.get("cityname")),
        "district": _text(raw.get("adname")),
        "business_area": _text(raw.get("business_area")),
        "distance": _text(raw.get("distance")),
        "tel": _text(raw.get("tel")),
        "photos": _poi_urls(raw.get("photos")),
    }


async def _api_key() -> str:
    values = await get_config(CONFIG_KEY)
    key = str(values.get("api_key") or settings.amap_maps_api_key).strip()
    if not key:
        raise AmapError(
            "CONFIG_MISSING",
            "高德地图尚未配置 Key：请在管理端「MCP 工具」中找到 amap_* 工具，点击「配置」填写后重试。",
        )
    return key


async def _request(path: str, params: dict[str, Any], *, version: int = 3) -> dict[str, Any]:
    key = await _api_key()
    query = {name: value for name, value in params.items() if value not in (None, "")}
    query.update({"key": key, "source": "ocean_harness"})
    url = f"{settings.amap_base_url.rstrip('/')}{path}"
    try:
        async with httpx.AsyncClient(
            timeout=settings.amap_timeout_seconds, trust_env=settings.amap_trust_env
        ) as client:
            response = await client.get(url, params=query)
    except httpx.TimeoutException as exc:
        logger.warning("[amap] request timed out path={}", path)
        raise AmapError("TIMEOUT", "高德接口请求超时，请稍后重试。") from exc
    except httpx.HTTPError as exc:
        logger.warning("[amap] request failed path={} type={}", path, type(exc).__name__)
        raise AmapError("NETWORK_ERROR", "无法连接高德接口，请检查网络后重试。") from exc
    if response.status_code == 429:
        raise AmapError("RATE_LIMITED", "高德接口触发限流，请稍后重试。")
    if response.status_code >= 400:
        raise AmapError(
            "HTTP_ERROR",
            f"高德接口返回 HTTP {response.status_code}，请稍后重试。",
            {"status": response.status_code},
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise AmapError("BAD_RESPONSE", "高德接口返回了非 JSON 响应，请稍后重试。") from exc
    if not isinstance(data, dict):
        raise AmapError("BAD_RESPONSE", "高德接口返回格式异常，请稍后重试。")

    if version == 4:
        try:
            errcode = int(data.get("errcode") or 0)
        except (TypeError, ValueError):
            errcode = 1
        if errcode != 0:
            info = _text(data.get("errmsg")) or _text(data.get("info")) or "未知错误"
            code, message = _INFO_ERRORS.get(info, ("UPSTREAM_ERROR", f"高德接口调用失败：{info}"))
            raise AmapError(code, message, {"upstream": info})
        return data
    if str(data.get("status")) != "1":
        info = _text(data.get("info")) or _text(data.get("infocode")) or "未知错误"
        mapped = _INFO_ERRORS.get(info)
        if mapped is None:
            mapped = ("UPSTREAM_ERROR", f"高德接口调用失败：{info}（infocode {_text(data.get('infocode'))}）")
        raise AmapError(mapped[0], mapped[1], {"upstream": info, "infocode": _text(data.get("infocode"))})
    return data


# ---------------------------------------------------------------------------
# handlers
# ---------------------------------------------------------------------------


async def handle_geocode(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    address = _text(args.get("address"), 200)
    if not address:
        return tool_error("address 必填：请提供要解析的地址。", {"ok": False, "code": "ARGUMENT_MISSING"})
    city = _text(args.get("city"), 60)
    try:
        data = await _request("/v3/geocode/geo", {"address": address, "city": city})
        items = []
        for raw in data.get("geocodes") or []:
            if not isinstance(raw, dict):
                continue
            items.append(
                {
                    "formatted_address": _text(raw.get("formatted_address")),
                    "country": _text(raw.get("country")),
                    "province": _text(raw.get("province")),
                    "city": _text(raw.get("city")),
                    "district": _text(raw.get("district")),
                    "adcode": _text(raw.get("adcode")),
                    "location": _text(raw.get("location")),
                    "level": _text(raw.get("level")),
                }
            )
        if not items:
            hint = "，可以补充 city 参数或换一个更具体的地址" if not city else ""
            return tool_ok(
                f"没有匹配到地址「{address}」的坐标{hint}。",
                {"ok": True, "found": False, "address": address, "city": city, "items": []},
                usable=False,
            )
        lines = [f"地址「{address}」匹配到 {len(items)} 个坐标："]
        for index, item in enumerate(items, start=1):
            area = _area_text(item["province"], item["city"], item["district"])
            lines.append(
                f"{index}. {area or item['formatted_address'] or address}，坐标 {item['location']}"
                f"（{item['formatted_address'] or item['level'] or '精确度未知'}）"
            )
        text, truncated = _truncate("\n".join(lines))
        return tool_ok(
            text,
            {
                "ok": True,
                "found": True,
                "address": address,
                "city": city,
                "count": len(items),
                "items": items,
                "truncated": truncated,
            },
            usable=True,
        )
    except AmapError as exc:
        return _error(exc)


async def handle_regeocode(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    try:
        location = _coords(args.get("location"), field="location")
        data = await _request("/v3/geocode/regeo", {"location": location, "extensions": "base"})
    except AmapError as exc:
        return _error(exc)
    regeo = data.get("regeocode") if isinstance(data.get("regeocode"), dict) else {}
    component = regeo.get("addressComponent") if isinstance(regeo.get("addressComponent"), dict) else {}
    province = _text(component.get("province"))
    city = _text(component.get("city")) or province
    district = _text(component.get("district"))
    township = _text(component.get("township"))
    street = _text(component.get("street"))
    number = _text(component.get("number"))
    formatted = _text(regeo.get("formatted_address"))
    item = {
        "location": location,
        "formatted_address": formatted,
        "province": province,
        "city": city,
        "district": district,
        "township": township,
        "street": street,
        "number": number,
        "adcode": _text(component.get("adcode")),
    }
    if not any((province, city, district, formatted)):
        return tool_ok(
            f"坐标 {location} 没有解析出行政区划，可能位于境外或坐标无效。",
            {"ok": True, "found": False, **item},
            usable=False,
        )
    area = _area_text(province, city, district)
    detail = "".join(part for part in (street, number) if part)
    lines = [f"坐标 {location} 位于：{area}"]
    if formatted:
        lines.append(f"详细地址：{formatted}")
    if detail and detail not in formatted:
        lines.append(f"街道门牌：{detail}")
    return tool_ok("\n".join(lines), {"ok": True, "found": True, **item}, usable=True)


async def handle_ip_location(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    raw_ip = _text(args.get("ip"), 64)
    if not raw_ip:
        return tool_error("ip 必填：请提供要定位的 IP 地址。", {"ok": False, "code": "ARGUMENT_MISSING"})
    try:
        parsed_ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return tool_error(f"IP 格式不正确：{raw_ip}。", {"ok": False, "code": "BAD_IP"})
    if parsed_ip.is_private or parsed_ip.is_loopback or parsed_ip.is_link_local:
        return tool_error(
            f"{raw_ip} 是内网/回环地址，高德无法定位公网归属。",
            {"ok": False, "code": "PRIVATE_IP"},
        )
    try:
        data = await _request("/v3/ip", {"ip": raw_ip})
    except AmapError as exc:
        return _error(exc)
    province = _text(data.get("province"))
    city = _text(data.get("city")) or province
    if not province and not city:
        return tool_ok(
            f"没有查到 IP {raw_ip} 的归属地。",
            {"ok": True, "found": False, "ip": raw_ip},
            usable=False,
        )
    text = f"IP {raw_ip} 归属：{province}" + (f" {city}" if city and city != province else "")
    return tool_ok(
        text,
        {
            "ok": True,
            "found": True,
            "ip": raw_ip,
            "province": province,
            "city": city,
            "adcode": _text(data.get("adcode")),
            "rectangle": _text(data.get("rectangle")),
        },
        usable=True,
    )


async def handle_weather(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    city = _text(args.get("city"), 60)
    if not city:
        return tool_error("city 必填：城市名或 adcode，例如 北京 / 110000。", {"ok": False, "code": "ARGUMENT_MISSING"})
    days = _clamp_int(args.get("days"), default=4, low=1, high=4)
    try:
        data = await _request("/v3/weather/weatherInfo", {"city": city, "extensions": "all"})
    except AmapError as exc:
        return _error(exc)
    forecasts = data.get("forecasts") if isinstance(data.get("forecasts"), list) else []
    forecast = forecasts[0] if forecasts and isinstance(forecasts[0], dict) else {}
    casts = forecast.get("casts") if isinstance(forecast.get("casts"), list) else []
    if not casts:
        return tool_ok(
            f"没有查到「{city}」的天气预报，请确认城市名或 adcode 是否正确。",
            {"ok": True, "found": False, "city": city},
            usable=False,
        )
    city_name = _text(forecast.get("city")) or city
    report_time = _text(forecast.get("reporttime"))
    items = []
    lines = [f"{city_name} 天气预报" + (f"（{report_time} 发布）" if report_time else "")]
    for cast in casts[:days]:
        if not isinstance(cast, dict):
            continue
        date = _text(cast.get("date"))
        week = _WEEK_LABELS.get(_text(cast.get("week")), "")
        item = {
            "date": date,
            "week": week,
            "day_weather": _text(cast.get("dayweather")),
            "night_weather": _text(cast.get("nightweather")),
            "day_temp": _text(cast.get("daytemp")),
            "night_temp": _text(cast.get("nighttemp")),
            "day_wind": _text(cast.get("daywind")),
            "day_power": _text(cast.get("daypower")),
        }
        items.append(item)
        lines.append(
            f"{date} {week}：{item['day_weather']}，{item['day_temp']}/{item['night_temp']}℃，"
            f"{item['day_wind']} {item['day_power']} 级（夜间 {item['night_weather']}）"
        )
    text, truncated = _truncate("\n".join(lines))
    return tool_ok(
        text,
        {
            "ok": True,
            "found": True,
            "city": city_name,
            "report_time": report_time,
            "count": len(items),
            "items": items,
            "truncated": truncated,
        },
        usable=True,
    )


def _render_pois(
    pois: list[dict[str, Any]],
    *,
    heading: str,
    quest: str,
) -> str:
    if not pois:
        suffix = f"\n{quest}" if quest else ""
        return heading + "\n没有找到匹配地点，可尝试更换关键词、放宽类型或扩大半径。" + suffix
    lines = [heading]
    for index, poi in enumerate(pois, start=1):
        line = f"{index}. {poi['name']}"
        if poi["address"]:
            line += f"（{poi['address']}）"
        lines.append(line)
        meta = "｜".join(
            part
            for part in (
                f"类型：{_pretty_type(poi['type'])}" if poi["type"] else "",
                f"坐标 {poi['location']}" if poi["location"] else "",
                f"距离 {_fmt_distance(poi['distance'])}" if poi["distance"] else "",
                f"id {poi['id']}" if poi["id"] else "",
            )
            if part
        )
        if meta:
            lines.append(f"   {meta}")
    if quest:
        lines.append(quest)
    return _truncate("\n".join(lines))[0]


async def handle_text_search(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    keywords = _text(args.get("keywords"), 100)
    if not keywords:
        return tool_error("keywords 必填：请提供搜索关键词。", {"ok": False, "code": "ARGUMENT_MISSING"})
    city = _text(args.get("city"), 60)
    types = _text(args.get("types"), 60)
    citylimit = _as_bool(args.get("citylimit"), default=False)
    page = _clamp_int(args.get("page"), default=1, low=1, high=100)
    page_size = _clamp_int(args.get("page_size"), default=20, low=1, high=25)
    try:
        data = await _request(
            "/v3/place/text",
            {
                "keywords": keywords,
                "city": city,
                "types": types,
                "citylimit": "true" if citylimit else "false",
                "page": page,
                "offset": page_size,
                "extensions": "base",
            },
        )
    except AmapError as exc:
        return _error(exc)
    pois = [poi for poi in (_normalize_poi(raw) for raw in data.get("pois") or []) if poi]
    suggestion = data.get("suggestion") if isinstance(data.get("suggestion"), dict) else {}
    hints = [
        str(item)
        for item in suggestion.get("keywords") or []
        if str(item).strip() and str(item).strip() != keywords
    ]
    cities = [_text(item.get("name")) for item in suggestion.get("ciytes") or [] if isinstance(item, dict)]
    quest_parts = []
    if hints:
        quest_parts.append(f"相关搜索词：{'、'.join(hints[:5])}")
    if cities:
        quest_parts.append(f"相关城市：{'、'.join([city for city in cities if city][:5])}")
    heading = f"关键词「{keywords}」" + (f"在「{city}」" if city else "") + f"找到 {len(pois)} 个地点（第 {page} 页）："
    text = _render_pois(pois, heading=heading, quest="；".join(quest_parts))
    return tool_ok(
        text,
        {
            "ok": True,
            "keywords": keywords,
            "city": city,
            "types": types,
            "page": page,
            "page_size": page_size,
            "count": len(pois),
            "items": pois,
        },
        usable=bool(pois),
    )


async def handle_around_search(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    try:
        location = _coords(args.get("location"), field="location")
    except AmapError as exc:
        return _error(exc)
    radius = _clamp_int(args.get("radius"), default=1000, low=1, high=50000)
    keywords = _text(args.get("keywords"), 100)
    types = _text(args.get("types"), 60)
    page = _clamp_int(args.get("page"), default=1, low=1, high=100)
    page_size = _clamp_int(args.get("page_size"), default=20, low=1, high=25)
    try:
        data = await _request(
            "/v3/place/around",
            {
                "location": location,
                "radius": radius,
                "keywords": keywords,
                "types": types,
                "page": page,
                "offset": page_size,
                "extensions": "base",
            },
        )
    except AmapError as exc:
        return _error(exc)
    pois = [poi for poi in (_normalize_poi(raw) for raw in data.get("pois") or []) if poi]
    heading = (
        f"坐标 {location} 周边 {radius} 米"
        + (f"的关键词「{keywords}」" if keywords else "")
        + f"找到 {len(pois)} 个地点："
    )
    text = _render_pois(pois, heading=heading, quest="")
    return tool_ok(
        text,
        {
            "ok": True,
            "location": location,
            "radius": radius,
            "keywords": keywords,
            "types": types,
            "page": page,
            "page_size": page_size,
            "count": len(pois),
            "items": pois,
        },
        usable=bool(pois),
    )


async def handle_place_detail(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    poi_id = _text(args.get("id"), 100)
    if not poi_id:
        return tool_error("id 必填：请传关键词搜或周边搜返回的地点 id。", {"ok": False, "code": "ARGUMENT_MISSING"})
    try:
        data = await _request("/v3/place/detail", {"id": poi_id, "extensions": "all"})
    except AmapError as exc:
        return _error(exc)
    pois = data.get("pois") if isinstance(data.get("pois"), list) else []
    if not pois or not isinstance(pois[0], dict):
        return tool_ok(
            f"没有查到地点 {poi_id} 的详情，id 可能已失效。",
            {"ok": True, "found": False, "id": poi_id},
            usable=False,
        )
    poi = pois[0]
    biz = poi.get("biz_ext") if isinstance(poi.get("biz_ext"), dict) else {}
    photos = _poi_urls(poi.get("photos"))
    item = {
        "id": _text(poi.get("id")) or poi_id,
        "name": _text(poi.get("name")),
        "type": _text(poi.get("type")),
        "typecode": _text(poi.get("typecode")),
        "address": _text(poi.get("address")),
        "location": _text(poi.get("location")),
        "city": _text(poi.get("cityname")),
        "district": _text(poi.get("adname")),
        "business_area": _text(poi.get("business_area")),
        "tel": _text(poi.get("tel")),
        "rating": _text(biz.get("rating")),
        "cost": _text(biz.get("cost")),
        "open_time": _text(biz.get("opentime")),
        "photos": photos,
    }
    lines = [item["name"], f"地址：{item['address']}" if item["address"] else "地址：未知"]
    try:
        has_cost = float(item["cost"]) > 0
    except (TypeError, ValueError):
        has_cost = False
    meta = "｜".join(
        part
        for part in (
            f"类型：{_pretty_type(item['type'])}" if item["type"] else "",
            f"坐标 {item['location']}" if item["location"] else "",
            f"评分 {item['rating']}" if item["rating"] else "",
            f"人均 ¥{item['cost']}" if has_cost else "",
            f"营业时间 {item['open_time']}" if item["open_time"] else "",
            f"电话 {item['tel']}" if item["tel"] else "",
            f"商圈 {item['business_area']}" if item["business_area"] else "",
        )
        if part
    )
    if meta:
        lines.append(meta)
    if photos:
        lines.append(f"图片：{' '.join(photos[:5])}")
    text, truncated = _truncate("\n".join(lines))
    return tool_ok(
        text,
        {"ok": True, "found": True, "poi": item, "truncated": truncated},
        usable=True,
    )


def _path_steps(path: dict[str, Any], limit: int = MAX_STEPS) -> tuple[list[dict[str, Any]], int]:
    steps = path.get("steps") if isinstance(path.get("steps"), list) else []
    items: list[dict[str, Any]] = []
    for step in steps[:limit]:
        if not isinstance(step, dict):
            continue
        items.append(
            {
                "instruction": _text(step.get("instruction")),
                "road": _text(step.get("road")),
                "distance": _fmt_distance(step.get("distance")),
                "duration": _fmt_duration(step.get("duration")),
            }
        )
    return items, max(0, len(steps) - len(items))


def _safe_name(raw: Any) -> str:
    if isinstance(raw, dict):
        return _text(raw.get("name"))
    if isinstance(raw, str):
        return _text(raw)
    return ""


def _render_transit_segment(segment: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    walking = segment.get("walking") if isinstance(segment.get("walking"), dict) else {}
    if walking:
        origin = _text(walking.get("origin"))
        destination = _text(walking.get("destination"))
        line = f"步行 {_fmt_distance(walking.get('distance'))}，{_fmt_duration(walking.get('duration'))}"
        if origin or destination:
            line += f"（{origin} → {destination}）"
        lines.append(f"  - {line}")
    bus = segment.get("bus") if isinstance(segment.get("bus"), dict) else {}
    for busline in bus.get("buslines") or []:
        if not isinstance(busline, dict):
            continue
        departure = _safe_name(busline.get("departure_stop"))
        arrival = _safe_name(busline.get("arrival_stop"))
        via = busline.get("via_stops") if isinstance(busline.get("via_stops"), list) else []
        line = f"  - {_text(busline.get('name')) or '公交'}：{departure or '起点'} → {arrival or '终点'}"
        line += f"（{_fmt_distance(busline.get('distance'))}，{_fmt_duration(busline.get('duration'))}"
        line += f"，经 {len(via)} 站）" if via else "）"
        lines.append(line)
    railway = segment.get("railway")
    if isinstance(railway, dict) and _text(railway.get("name")):
        line = f"  - 铁路：{_text(railway.get('name'))}"
        if _text(railway.get("trip")):
            line += f"（{_text(railway.get('trip'))}）"
        lines.append(line)
    entrance = _safe_name(segment.get("entrance"))
    if entrance:
        lines.append(f"  - 进站口：{entrance}")
    exit_name = _safe_name(segment.get("exit"))
    if exit_name:
        lines.append(f"  - 出站口：{exit_name}")
    return lines


async def handle_route_plan(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    mode = str(args.get("mode") or "walking").strip().lower()
    if mode not in {"walking", "driving", "bicycling", "transit"}:
        return tool_error(
            "mode 仅支持 walking / driving / bicycling / transit。",
            {"ok": False, "code": "BAD_MODE"},
        )
    try:
        origin = _coords(args.get("origin"), field="origin")
        destination = _coords(args.get("destination"), field="destination")
    except AmapError as exc:
        return _error(exc)
    max_paths = _clamp_int(args.get("max_paths"), default=3, low=1, high=5)

    if mode == "transit":
        city = _text(args.get("city"), 60)
        cityd = _text(args.get("cityd"), 60) or city
        if not city or not cityd:
            return tool_error(
                "公交/地铁路线必须提供起点城市 city 和终点城市 cityd。",
                {"ok": False, "code": "ARGUMENT_MISSING"},
            )
        try:
            data = await _request(
                "/v3/direction/transit/integrated",
                {"origin": origin, "destination": destination, "city": city, "cityd": cityd},
            )
        except AmapError as exc:
            return _error(exc)
        route = data.get("route") if isinstance(data.get("route"), dict) else {}
        transits = route.get("transits") if isinstance(route.get("transits"), list) else []
        if not transits:
            return tool_ok(
                "没有查到可用的公交/地铁方案，可以尝试调整起终点或改用驾车/步行。",
                {"ok": True, "mode": mode, "found": False, "count": 0, "plans": []},
                usable=False,
            )
        plans: list[dict[str, Any]] = []
        lines = [f"公交/地铁路线：{origin} → {destination}（{city} → {cityd}）"]
        for index, transit in enumerate(transits[:max_paths], start=1):
            if not isinstance(transit, dict):
                continue
            segments = transit.get("segments") if isinstance(transit.get("segments"), list) else []
            lines.append(
                f"方案 {index}：约 {_fmt_duration(transit.get('duration'))}，"
                f"步行 {_fmt_distance(transit.get('walking_distance'))}"
            )
            for segment in segments:
                if isinstance(segment, dict):
                    lines.extend(_render_transit_segment(segment))
            plans.append(
                {
                    "duration": _fmt_duration(transit.get("duration")),
                    "walking_distance": _fmt_distance(transit.get("walking_distance")),
                    "segments": [
                        {
                            "walking": segment.get("walking"),
                            "bus": segment.get("bus"),
                            "railway": segment.get("railway"),
                            "entrance": _safe_name(segment.get("entrance")),
                            "exit": _safe_name(segment.get("exit")),
                        }
                        for segment in segments
                        if isinstance(segment, dict)
                    ],
                }
            )
        text, truncated = _truncate("\n".join(lines))
        return tool_ok(
            text,
            {
                "ok": True,
                "mode": mode,
                "found": bool(plans),
                "count": len(plans),
                "plans": plans,
                "route_distance": _fmt_distance(route.get("distance")),
                "truncated": truncated,
            },
            usable=bool(plans),
        )

    endpoints = {
        "walking": ("/v3/direction/walking", 3),
        "driving": ("/v3/direction/driving", 3),
        "bicycling": ("/v4/direction/bicycling", 4),
    }
    path_url, version = endpoints[mode]
    try:
        data = await _request(path_url, {"origin": origin, "destination": destination}, version=version)
    except AmapError as exc:
        return _error(exc)
    if version == 4:
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        route = payload
    else:
        route = data.get("route") if isinstance(data.get("route"), dict) else {}
    paths = route.get("paths") if isinstance(route.get("paths"), list) else []
    if not paths:
        return tool_ok(
            f"没有查到{mode}路线，可以尝试调整起终点。",
            {"ok": True, "mode": mode, "found": False, "count": 0, "paths": []},
            usable=False,
        )
    mode_label = {"walking": "步行", "driving": "驾车", "bicycling": "骑行"}[mode]
    lines = [f"{mode_label}路线：{origin} → {destination}"]
    items: list[dict[str, Any]] = []
    for index, path in enumerate(paths[:max_paths], start=1):
        if not isinstance(path, dict):
            continue
        steps, omitted = _path_steps(path)
        lines.append(
            f"方案 {index}：{_fmt_distance(path.get('distance'))}，约 {_fmt_duration(path.get('duration'))}"
        )
        for step_index, step in enumerate(steps, start=1):
            detail = "（" + "，".join(
                part for part in (step["road"], step["distance"], step["duration"]) if part
            ) + "）"
            lines.append(f"  {step_index}. {step['instruction'] or '继续前行'}{detail}")
        if omitted:
            lines.append(f"  …其余 {omitted} 步已省略")
        items.append(
            {
                "distance": _fmt_distance(path.get("distance")),
                "duration": _fmt_duration(path.get("duration")),
                "steps": steps,
                "omitted_steps": omitted,
            }
        )
    text, truncated = _truncate("\n".join(lines))
    return tool_ok(
        text,
        {
            "ok": True,
            "mode": mode,
            "found": bool(items),
            "count": len(items),
            "paths": items,
            "truncated": truncated,
        },
        usable=bool(items),
    )


async def handle_distance(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    raw_origins = str(args.get("origins") or "").split("|")
    try:
        origins = [_coords(item, field="origins") for item in raw_origins if str(item).strip()]
        destination = _coords(args.get("destination"), field="destination")
    except AmapError as exc:
        return _error(exc)
    if not origins:
        return tool_error("origins 必填：起点坐标，多个用 | 分隔。", {"ok": False, "code": "ARGUMENT_MISSING"})
    measure_type = str(args.get("type") or "1").strip()
    if measure_type not in _DISTANCE_LABELS:
        return tool_error(
            "type 仅支持 0（直线）、1（驾车）、3（步行）。",
            {"ok": False, "code": "BAD_DISTANCE_TYPE"},
        )
    try:
        data = await _request(
            "/v3/distance",
            {"origins": "|".join(origins), "destination": destination, "type": measure_type},
        )
    except AmapError as exc:
        return _error(exc)
    results = []
    for raw in data.get("results") or []:
        if not isinstance(raw, dict):
            continue
        results.append(
            {
                "origin_id": _text(raw.get("origin_id")),
                "dest_id": _text(raw.get("dest_id")),
                "distance": _text(raw.get("distance")),
                "duration": _text(raw.get("duration")),
            }
        )
    if not results:
        return tool_ok(
            "没有测量出距离，请检查起点和终点坐标。",
            {"ok": True, "found": False, "results": []},
            usable=False,
        )
    lines = [f"距离测量（{_DISTANCE_LABELS[measure_type]}）：终点 {destination}"]
    for index, result in enumerate(results, start=1):
        origin_label = origins[index - 1] if index <= len(origins) else result["origin_id"]
        line = f"{index}. 起点 {origin_label}：{_fmt_distance(result['distance'])}"
        if measure_type != "0" and result["duration"] not in {"", "0"}:
            line += f"，约 {_fmt_duration(result['duration'])}"
        lines.append(line)
    text, truncated = _truncate("\n".join(lines))
    return tool_ok(
        text,
        {
            "ok": True,
            "found": True,
            "type": measure_type,
            "type_label": _DISTANCE_LABELS[measure_type],
            "results": results,
            "truncated": truncated,
        },
        usable=True,
    )


# ---------------------------------------------------------------------------
# tool definitions
# ---------------------------------------------------------------------------

_COMMON_SCHEMA = AMAP_CONFIG_SCHEMA


def _amap_tool(
    *,
    tool_id: str,
    title: str,
    description: str,
    remark: str,
    input_schema: dict[str, Any],
    handler: Any,
) -> McpToolDefinition:
    return McpToolDefinition(
        id=tool_id,
        title=title,
        description=description,
        remark=remark,
        input_schema=input_schema,
        output_schema={"type": "object"},
        handler=handler,
        config_schema=_COMMON_SCHEMA,
        config_key=CONFIG_KEY,
        result_mode="reference",
        read_only=True,
        parallel_safe=True,
    )


AMAP_GEOCODE = _amap_tool(
    tool_id="amap_geocode",
    title="高德地址转坐标",
    description=(
        "把结构化地址、地标或景区名转成经纬度坐标，可传 city 限定城市。"
        "用于“西湖在哪里”“某地址的经纬度是多少”，坐标可继续用于周边搜或路线规划。"
    ),
    remark="高德 v3 geocode/geo；city 会透传，避免同名地点跨城误匹配。",
    input_schema={
        "type": "object",
        "properties": {
            "address": {"type": "string", "description": "待解析的地址、地标或景区名。"},
            "city": {"type": "string", "description": "限定城市，例如 北京、杭州；跨城同名地点建议填写。"},
        },
        "required": ["address"],
    },
    handler=handle_geocode,
)

AMAP_REGEOCODE = _amap_tool(
    tool_id="amap_regeocode",
    title="高德坐标转地址",
    description=(
        "把经纬度坐标反查成行政区划和详细地址。用于“这个坐标在哪个区”“当前定位的详细地址”。"
    ),
    remark="高德 v3 geocode/regeo；直辖市 city 为空时回退到 province，并补回 formatted_address。",
    input_schema={
        "type": "object",
        "properties": {
            "location": {"type": "string", "description": "经纬度，格式「经度,纬度」，例如 116.481,39.990。"},
        },
        "required": ["location"],
    },
    handler=handle_regeocode,
)

AMAP_IP_LOCATION = _amap_tool(
    tool_id="amap_ip_location",
    title="高德 IP 归属地",
    description="查询公网 IP 的归属省市和 adcode；内网/回环地址会直接返回错误。",
    remark="高德 v3 ip；先做 ipaddress 校验，避免把内网地址发给上游。",
    input_schema={
        "type": "object",
        "properties": {"ip": {"type": "string", "description": "公网 IP 地址，例如 114.247.50.2。"}},
        "required": ["ip"],
    },
    handler=handle_ip_location,
)

AMAP_WEATHER = _amap_tool(
    tool_id="amap_weather",
    title="高德天气预报",
    description=(
        "按城市名或 adcode 查询当天及未来几天天气：白天/夜间天气、最高/最低温、风向风力。"
        "用于出行、穿衣和活动安排。"
    ),
    remark="高德 v3 weather/weatherInfo（extensions=all）；forecasts 为空时返回空结果而不是崩溃。",
    input_schema={
        "type": "object",
        "properties": {
            "city": {"type": "string", "description": "城市名或 adcode，例如 北京 / 110000。"},
            "days": {"type": "integer", "description": "返回天数（1-4），默认 4。", "default": 4},
        },
        "required": ["city"],
    },
    handler=handle_weather,
)

AMAP_TEXT_SEARCH = _amap_tool(
    tool_id="amap_text_search",
    title="高德地点搜索",
    description=(
        "按关键词搜索 POI（加油站、咖啡厅、医院、景点等），可限定城市和 POI 类型，"
        "返回地点 id、地址、坐标。拿到 id 后可用 amap_place_detail 看详情。"
    ),
    remark="高德 v3 place/text；types 与 citylimit 均会透传（上游包声明了 types 却未发送）。",
    input_schema={
        "type": "object",
        "properties": {
            "keywords": {"type": "string", "description": "搜索关键词，例如 加油站、咖啡、故宫。"},
            "city": {"type": "string", "description": "城市名、adcode 或 citycode，例如 北京。"},
            "types": {"type": "string", "description": "POI 类型编码或中文类型，例如 010100、加油站。"},
            "citylimit": {
                "type": "boolean",
                "description": "是否只返回指定城市内的结果，默认 false。",
                "default": False,
            },
            "page": {"type": "integer", "description": "页码，默认 1。", "default": 1},
            "page_size": {"type": "integer", "description": "每页数量（1-25），默认 20。", "default": 20},
        },
        "required": ["keywords"],
    },
    handler=handle_text_search,
)

AMAP_AROUND_SEARCH = _amap_tool(
    tool_id="amap_around_search",
    title="高德周边搜索",
    description=(
        "以某个经纬度为中心搜索 radius 米范围内的 POI，可按关键词和类型过滤，结果带距离。"
        "适合“附近有什么”“找最近的咖啡馆”。"
    ),
    remark="高德 v3 place/around；半径限制 1-50000 米。",
    input_schema={
        "type": "object",
        "properties": {
            "location": {"type": "string", "description": "中心点坐标「经度,纬度」。"},
            "radius": {"type": "integer", "description": "搜索半径（1-50000 米），默认 1000。", "default": 1000},
            "keywords": {"type": "string", "description": "搜索关键词，可选。"},
            "types": {"type": "string", "description": "POI 类型编码或中文类型，可选。"},
            "page": {"type": "integer", "description": "页码，默认 1。", "default": 1},
            "page_size": {"type": "integer", "description": "每页数量（1-25），默认 20。", "default": 20},
        },
        "required": ["location"],
    },
    handler=handle_around_search,
)

AMAP_PLACE_DETAIL = _amap_tool(
    tool_id="amap_place_detail",
    title="高德地点详情",
    description=(
        "按地点 id 查询详情：地址、类型、坐标、电话、评分、人均消费、营业时间和图片。"
        "id 来自 amap_text_search 或 amap_around_search。"
    ),
    remark="高德 v3 place/detail（extensions=all）；pois 为空时返回空结果而不是崩溃。",
    input_schema={
        "type": "object",
        "properties": {"id": {"type": "string", "description": "地点 id，例如 B000A83M61。"}},
        "required": ["id"],
    },
    handler=handle_place_detail,
)

AMAP_ROUTE_PLAN = _amap_tool(
    tool_id="amap_route_plan",
    title="高德路线规划",
    description=(
        "按起终点经纬度规划路线：步行、驾车、骑行或公交/地铁。返回距离、耗时和分段步骤；"
        "公交/地铁需同时提供起点城市 city 与终点城市 cityd。"
    ),
    remark="合并上游 walking/driving/bicycling/transit 四个工具；对空 entrance/exit/railway 做安全处理。",
    input_schema={
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "enum": ["walking", "driving", "bicycling", "transit"],
                "description": "出行方式：walking 步行、driving 驾车、bicycling 骑行、transit 公交/地铁。",
            },
            "origin": {"type": "string", "description": "起点坐标「经度,纬度」。"},
            "destination": {"type": "string", "description": "终点坐标「经度,纬度」。"},
            "city": {"type": "string", "description": "公交规划起点城市，transit 必填。"},
            "cityd": {"type": "string", "description": "公交规划终点城市，transit 必填（跨城时与 city 不同）。"},
            "max_paths": {"type": "integer", "description": "最多返回几个方案（1-5），默认 3。", "default": 3},
        },
        "required": ["mode", "origin", "destination"],
    },
    handler=handle_route_plan,
)

AMAP_DISTANCE = _amap_tool(
    tool_id="amap_distance",
    title="高德距离测量",
    description=(
        "测量多个起点到同一终点的距离：支持直线距离、驾车距离和步行距离。"
        "适合“两地相距多远”“顺路先送哪一个”。"
    ),
    remark="高德 v3 distance；origins 支持 | 分隔的多个坐标。",
    input_schema={
        "type": "object",
        "properties": {
            "origins": {
                "type": "string",
                "description": "起点坐标，多个用 | 分隔，例如 116.48,39.99|116.43,39.90。",
            },
            "destination": {"type": "string", "description": "终点坐标「经度,纬度」。"},
            "type": {
                "type": "string",
                "enum": ["0", "1", "3"],
                "description": "测量类型：0 直线距离、1 驾车距离、3 步行距离；默认 1。",
                "default": "1",
            },
        },
        "required": ["origins", "destination"],
    },
    handler=handle_distance,
)

AMAP_TOOLS: tuple[McpToolDefinition, ...] = (
    AMAP_GEOCODE,
    AMAP_REGEOCODE,
    AMAP_IP_LOCATION,
    AMAP_WEATHER,
    AMAP_TEXT_SEARCH,
    AMAP_AROUND_SEARCH,
    AMAP_PLACE_DETAIL,
    AMAP_ROUTE_PLAN,
    AMAP_DISTANCE,
)