"""Built-in Pinduoduo selection tools (search / detail / channel browse).

Calls the official 多多进宝 (ddk) gateway directly with the operator's own
affiliate account (client_id / client_secret / pid). Response prices are in
cents and converted to yuan here; ``final_price`` (到手价) is derived from the
group price minus the coupon. Business failures are surfaced as ``isError``
results with stable codes instead of plain text that looks successful.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

from app.core.config import settings
from app.mcp.envelope import tool_error, tool_ok
from app.mcp.models import McpToolDefinition
from mcp_hub.credentials import get_config
from mcp_hub.shopping.pdd_ddk import PDD_DDK_CONFIG_SCHEMA, PddDdkError, call_ddk
from mcp_hub.shopping.selection_proxy import clamp_int, number_or_none, truncate_text

CONFIG_KEY = "pdd_selection"

TOOL_SEARCH = "pdd_search_goods"
TOOL_DETAIL = "pdd_get_goods_detail"
TOOL_EXPLORE = "pdd_explore_deals"
TOOL_PROMOTION_URL = "pdd_generate_promotion_url"

MAX_PROMOTION_SIGNS = 10
GOODS_PAGE_URL = "https://mobile.yangkeduo.com/goods.html?goods_id={goods_id}"

SORT_MAP = {
    "综合排序": 0,
    "价格升序": 1,
    "价格降序": 2,
    "销量排序": 3,
    "优惠券面额": 9,
}

CHANNEL_TYPE_MAP = {
    "销量榜": 1,
    "热销榜": 5,
}

# Activity channels are selected with activity_tags; the gateway expects a list.
ACTIVITY_CHANNEL_MAP = {
    "秒杀": 4,
    "百亿补贴": 7,
    "品牌黑标": 31,
    "精选爆品": 10564,
    "千万补贴": 10851,
    "千万神券": 11879,
}

CHANNEL_CHOICES = tuple(CHANNEL_TYPE_MAP) + tuple(ACTIVITY_CHANNEL_MAP)


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "是"}
    return bool(value)


def _money(value: float | int | None) -> str:
    if value is None:
        return "未知"
    return f"{value:g}"


def _cents_to_yuan(value: Any) -> float | int | None:
    number = number_or_none(value)
    if number is None:
        return None
    return round(number / 100, 2)


async def _ddk_credentials(tool_id: str) -> tuple[str, str, str]:
    values = await get_config(CONFIG_KEY)
    client_id = str(values.get("client_id") or settings.pdd_ddk_client_id).strip()
    client_secret = str(values.get("client_secret") or settings.pdd_ddk_client_secret).strip()
    pid = str(values.get("pid") or settings.pdd_ddk_pid).strip()
    if not (client_id and client_secret and pid):
        raise PddDdkError(
            "CONFIG_MISSING",
            "拼多多精选尚未配置直连凭证：请在管理端「MCP 工具」中找到对应工具，"
            "点击「配置」填写 client_id / client_secret / 推广位 pid 后重试。",
        )
    return client_id, client_secret, pid


async def _call_ddk(tool_id: str, api_type: str, params: dict[str, Any]) -> dict[str, Any]:
    client_id, client_secret, pid = await _ddk_credentials(tool_id)
    return await call_ddk(
        client_id=client_id,
        client_secret=client_secret,
        api_type=api_type,
        params={**params, "pid": pid},
        timeout=settings.pdd_selection_timeout_seconds,
        gateway_url=settings.pdd_ddk_gateway_url,
    )


def _ddk_error(data: dict[str, Any], action: str) -> tuple[str, str] | None:
    err = data.get("error_response")
    if not isinstance(err, dict):
        return None
    code = err.get("error_code")
    sub = str(err.get("sub_msg") or err.get("error_msg") or "").strip() or "未知错误"
    if code == 40009 or "限制使用" in sub:
        return "UPSTREAM_RESTRICTED", (
            f"拼多多{action}被账号限流（40009）：{sub}。"
            "该多多进宝账号因大量调取但出单较少被限制，需更换账号或降低调用频率后重试；"
            "pdd_explore_deals 只能浏览泛品类榜单，无法按关键词检索，不能替代商品搜索。"
        )
    if code == 50001 and ("备案" in sub or "授权" in sub):
        return "UPSTREAM_NOT_FILED", (
            f"拼多多{action}失败：推广位 pid 未完成备案授权（50001）：{sub}。"
            "请在多多进宝控制台完成媒体备案并对该 pid 授权后重试。"
        )
    if code in (21001, 21002, 3000000) or "参数校验失败" in sub or "参数不能为空" in sub:
        return "UPSTREAM_BAD_PARAM", f"拼多多{action}参数被网关拒绝：{sub}"
    return "UPSTREAM_ERROR", f"拼多多{action}失败：{sub}（错误码 {code}）"


def _price_fields(raw: dict[str, Any]) -> dict[str, Any]:
    group_cents = number_or_none(raw.get("min_group_price"))
    coupon_cents = number_or_none(raw.get("coupon_discount")) or 0
    has_coupon = bool(raw.get("has_coupon"))
    final_cents = None
    if group_cents is not None:
        final_cents = group_cents - (coupon_cents if has_coupon else 0)
    return {
        "final_price": _cents_to_yuan(final_cents),
        "group_price": _cents_to_yuan(group_cents),
        "normal_price": _cents_to_yuan(raw.get("min_normal_price")),
        "coupon": _cents_to_yuan(raw.get("coupon_discount")),
        "has_coupon": has_coupon,
    }


def _normalize_goods(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("goods_name") or "").strip()
    if not title:
        return None
    return {
        "goods_id": raw.get("goods_id"),
        "goods_sign": str(raw.get("goods_sign") or "").strip(),
        "title": title,
        **_price_fields(raw),
        "sales": str(raw.get("sales_tip") or "").strip(),
        "mall": str(raw.get("mall_name") or "").strip(),
        "category": str(raw.get("category_name") or "").strip(),
        "image": str(
            raw.get("goods_image_url") or raw.get("goods_thumbnail_url") or ""
        ).strip(),
    }


def _goods_page_link(goods_id: Any) -> str:
    if goods_id in (None, ""):
        return ""
    return GOODS_PAGE_URL.format(goods_id=goods_id)


def _price_line(item: dict[str, Any]) -> str:
    final_price = item["final_price"]
    if final_price is not None:
        extras = []
        if item["group_price"] is not None:
            extras.append(f"拼团 ¥{_money(item['group_price'])}")
        if item["coupon"]:
            extras.append(f"券 ¥{_money(item['coupon'])}")
        suffix = f"（{'，'.join(extras)}）" if extras else ""
        return f"到手价 ¥{_money(final_price)}{suffix}"
    if item["group_price"] is not None:
        return f"拼团价 ¥{_money(item['group_price'])}"
    return "价格未知"


def _render_goods_list(items: list[dict[str, Any]], heading: str) -> tuple[str, bool]:
    if not items:
        return "暂无商品，可换一个关键词或频道试试。", False
    lines = [heading]
    for index, item in enumerate(items, start=1):
        meta = "｜".join(
            part
            for part in (
                _price_line(item),
                f"销量 {item['sales']}" if item["sales"] else "",
                item["mall"],
                item["category"],
            )
            if part
        )
        lines.append(f"{index}. {item['title']}")
        lines.append(f"   {meta}")
        if item["goods_sign"]:
            lines.append(f"   goods_sign: {item['goods_sign']}")
        if item["goods_id"]:
            lines.append(f"   goods_id: {item['goods_id']}")
        link = _goods_page_link(item["goods_id"])
        if link:
            lines.append(f"   链接: {link}")
        if item["image"]:
            lines.append(f"   图片: {item['image']}")
    return truncate_text("\n".join(lines))


def _normalize_detail(raw: Any, goods_sign: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not raw.get("goods_name"):
        return None
    sku_list = []
    for sku in raw.get("sku_list") or []:
        if not isinstance(sku, dict):
            continue
        sku_list.append(
            {
                "spec": str(sku.get("spec") or "").strip(),
                "price": _cents_to_yuan(sku.get("price")),
            }
        )
    gallery = [str(url).strip() for url in raw.get("goods_gallery_urls") or [] if str(url).strip()]
    return {
        "goods_id": raw.get("goods_id"),
        "goods_sign": str(raw.get("goods_sign") or goods_sign).strip(),
        "title": str(raw.get("goods_name") or "").strip(),
        "brand": str(raw.get("brand_name") or "").strip(),
        "mall": str(raw.get("mall_name") or "").strip(),
        "category": str(raw.get("category_name") or "").strip(),
        **_price_fields(raw),
        "coupon_min_order": _cents_to_yuan(raw.get("coupon_min_order_amount")),
        "sales": str(raw.get("sales_tip") or "").strip(),
        "image": str(raw.get("goods_image_url") or raw.get("goods_thumbnail_url") or "").strip(),
        "gallery": gallery,
        "sku_list": sku_list,
        "description": str(raw.get("goods_desc") or "").strip(),
    }


def _render_detail(item: dict[str, Any]) -> tuple[str, bool]:
    lines = [
        item["title"],
        "品牌：{} ｜ 店铺：{} ｜ 分类：{}".format(
            item["brand"] or "未知", item["mall"] or "未知", item["category"] or "未知"
        ),
        _price_line(item),
    ]
    if item["coupon"] and item["has_coupon"]:
        lines.append(f"优惠券：¥{_money(item['coupon'])}，满 ¥{_money(item['coupon_min_order'])} 可用")
    if item["sales"]:
        lines.append(f"销量：{item['sales']}")
    if item["image"]:
        lines.append(f"主图：{item['image']}")
    if len(item["gallery"]) > 1:
        lines.append(f"图库（{len(item['gallery'])} 张）：{' '.join(item['gallery'][1:5])}")
    if item["sku_list"]:
        lines.append("规格：")
        for sku in item["sku_list"][:10]:
            lines.append(f"  {sku['spec'] or '默认规格'} - ¥{_money(sku['price'])}")
    if item["description"]:
        desc = item["description"]
        if len(desc) > 400:
            desc = desc[:400].rstrip() + "…"
        lines.append(f"描述：{desc}")
    lines.append(f"goods_sign: {item['goods_sign']}")
    if item["goods_id"]:
        lines.append(f"goods_id: {item['goods_id']}")
        lines.append(f"链接: {_goods_page_link(item['goods_id'])}")
    return truncate_text("\n".join(lines))


async def handle_pdd_search_goods(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    keyword = str(args.get("keyword") or "").strip()
    if not keyword:
        return tool_error("keyword 必填：请提供要搜索的商品关键词。", {"ok": False, "code": "KEYWORD_MISSING"})
    if len(keyword) > 200:
        return tool_error("keyword 过长，请控制在 200 字符以内。", {"ok": False, "code": "KEYWORD_TOO_LONG"})

    price_min = number_or_none(args.get("price_min"))
    price_max = number_or_none(args.get("price_max"))
    if price_min is not None and price_min < 0:
        return tool_error("price_min 不能为负数。", {"ok": False, "code": "BAD_PRICE"})
    if price_max is not None and price_max < 0:
        return tool_error("price_max 不能为负数。", {"ok": False, "code": "BAD_PRICE"})
    if price_min is not None and price_max is not None and float(price_min) > float(price_max):
        return tool_error("price_min 不能大于 price_max。", {"ok": False, "code": "BAD_PRICE"})

    sort_type = str(args.get("sort_type") or "").strip()
    if sort_type and sort_type not in SORT_MAP:
        return tool_error(
            f"不支持的排序方式：{sort_type}。可选：{'、'.join(SORT_MAP)}。",
            {"ok": False, "code": "BAD_SORT"},
        )

    page = clamp_int(args.get("page"), minimum=1, maximum=1000, default=1)
    page_size = clamp_int(args.get("page_size"), minimum=10, maximum=100, default=20)
    params: dict[str, Any] = {"keyword": keyword, "page": page, "page_size": page_size}
    if sort_type:
        params["sort_type"] = SORT_MAP[sort_type]
    if args.get("has_coupon") is not None:
        params["with_coupon"] = "true" if _as_bool(args.get("has_coupon")) else "false"
    if price_min is not None:
        params["range_from"] = int(float(price_min) * 100)
    if price_max is not None:
        params["range_to"] = int(float(price_max) * 100)

    try:
        data = await _call_ddk(TOOL_SEARCH, "pdd.ddk.goods.search", params)
    except PddDdkError as exc:
        return tool_error(exc.message, {"ok": False, "code": exc.code})

    failure = _ddk_error(data, "商品搜索")
    if failure:
        code, message = failure
        return tool_error(message, {"ok": False, "code": code})

    resp = data.get("goods_search_response") or {}
    items = [item for item in (_normalize_goods(raw) for raw in resp.get("goods_list") or []) if item]
    text, truncated = _render_goods_list(
        items, f"拼多多搜索「{keyword}」返回 {len(items)} 件商品（第 {page} 页）："
    )
    structured = {
        "ok": True,
        "keyword": keyword,
        "page": page,
        "page_size": page_size,
        "count": len(items),
        "total": resp.get("total_count"),
        "items": items,
        "truncated": truncated,
    }
    return tool_ok(text, structured, usable=bool(items))


async def handle_pdd_get_goods_detail(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    goods_sign = str(args.get("goods_sign") or "").strip()
    if not goods_sign:
        return tool_error(
            "goods_sign 必填：请先从 pdd_search_goods 或 pdd_explore_deals 的结果中获取。",
            {"ok": False, "code": "GOODS_SIGN_MISSING"},
        )

    try:
        data = await _call_ddk(TOOL_DETAIL, "pdd.ddk.goods.detail", {"goods_sign": goods_sign})
    except PddDdkError as exc:
        return tool_error(exc.message, {"ok": False, "code": exc.code})

    failure = _ddk_error(data, "商品详情")
    if failure:
        code, message = failure
        return tool_error(message, {"ok": False, "code": code})

    details = (data.get("goods_detail_response") or {}).get("goods_details") or []
    item = _normalize_detail(details[0] if details else None, goods_sign)
    if item is None:
        return tool_ok("未找到该商品信息，goods_sign 可能已失效。", {"ok": True, "found": False}, usable=False)

    text, truncated = _render_detail(item)
    return tool_ok(text, {"ok": True, "found": True, "goods": item, "truncated": truncated}, usable=True)


async def handle_pdd_explore_deals(arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    channel = str(args.get("channel") or "销量榜").strip()
    limit = clamp_int(args.get("limit"), minimum=10, maximum=50, default=20)

    if channel in ACTIVITY_CHANNEL_MAP:
        params: dict[str, Any] = {"activity_tags": [ACTIVITY_CHANNEL_MAP[channel]], "limit": limit}
    elif channel in CHANNEL_TYPE_MAP:
        params = {"channel_type": CHANNEL_TYPE_MAP[channel], "limit": limit}
    else:
        return tool_error(
            f"不支持的频道：{channel}。可选：{'、'.join(CHANNEL_CHOICES)}。",
            {"ok": False, "code": "BAD_CHANNEL"},
        )

    try:
        data = await _call_ddk(TOOL_EXPLORE, "pdd.ddk.goods.recommend.get", params)
    except PddDdkError as exc:
        return tool_error(exc.message, {"ok": False, "code": exc.code})

    failure = _ddk_error(data, "频道浏览")
    if failure:
        code, message = failure
        return tool_error(message, {"ok": False, "code": code})

    resp = data.get("goods_basic_detail_response") or {}
    items = [item for item in (_normalize_goods(raw) for raw in resp.get("list") or []) if item]
    text, truncated = _render_goods_list(items, f"拼多多「{channel}」精选 {len(items)} 件好货：")
    if not items:
        text = f"拼多多「{channel}」当前暂无在售商品，可换一个频道试试。"
    structured = {
        "ok": True,
        "channel": channel,
        "count": len(items),
        "items": items,
        "truncated": truncated,
    }
    return tool_ok(text, structured, usable=bool(items))


def _normalize_promotion(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    mobile_url = str(raw.get("mobile_url") or raw.get("url") or "").strip()
    short_url = str(raw.get("mobile_short_url") or raw.get("short_url") or "").strip()
    if not (mobile_url or short_url):
        return None
    query = parse_qs(urlparse(mobile_url).query) if mobile_url else {}
    return {
        "short_url": short_url,
        "mobile_url": mobile_url,
        "schema_url": str(raw.get("schema_url") or "").strip(),
        "goods_id": str((query.get("goods_id") or [""])[0]).strip(),
    }


async def handle_pdd_generate_promotion_url(
    arguments: dict[str, Any] | None,
) -> dict[str, Any]:
    args = arguments or {}
    raw_signs = args.get("goods_sign_list")
    if isinstance(raw_signs, str):
        raw_signs = [raw_signs]
    signs: list[str] = []
    for value in raw_signs or []:
        sign = str(value or "").strip()
        if sign and sign not in signs:
            signs.append(sign)
    if not signs:
        return tool_error(
            "goods_sign_list 必填：请传入 pdd_search_goods 或 pdd_explore_deals 结果里的 goods_sign。",
            {"ok": False, "code": "GOODS_SIGN_MISSING"},
        )
    if len(signs) > MAX_PROMOTION_SIGNS:
        return tool_error(
            f"一次最多生成 {MAX_PROMOTION_SIGNS} 个推广链接（收到 {len(signs)} 个），请拆分后重试。",
            {"ok": False, "code": "TOO_MANY_GOODS_SIGNS"},
        )

    try:
        client_id, client_secret, pid = await _ddk_credentials(TOOL_PROMOTION_URL)
        data = await call_ddk(
            client_id=client_id,
            client_secret=client_secret,
            api_type="pdd.ddk.goods.promotion.url.generate",
            params={
                "goods_sign_list": signs,
                "p_id": pid,
                "generate_short_url": True,
                "generate_mobile": True,
            },
            timeout=settings.pdd_selection_timeout_seconds,
            gateway_url=settings.pdd_ddk_gateway_url,
        )
    except PddDdkError as exc:
        return tool_error(exc.message, {"ok": False, "code": exc.code})

    failure = _ddk_error(data, "推广链接生成")
    if failure:
        code, message = failure
        return tool_error(message, {"ok": False, "code": code})

    response = data.get("goods_promotion_url_generate_response") or {}
    items = [
        item
        for item in (
            _normalize_promotion(raw) for raw in response.get("goods_promotion_url_list") or []
        )
        if item
    ]
    if not items:
        return tool_ok(
            "未生成推广链接，goods_sign 可能已失效，请重新搜索商品后再试。",
            {"ok": True, "count": 0, "items": []},
            usable=False,
        )

    lines = [f"拼多多推广链接（{len(items)}/{len(signs)} 条）："]
    for index, item in enumerate(items, start=1):
        lines.append(f"{index}. {item['short_url'] or item['mobile_url']}")
        if item["goods_id"]:
            lines.append(f"   goods_id: {item['goods_id']}")
    text, truncated = truncate_text("\n".join(lines))
    structured = {
        "ok": True,
        "count": len(items),
        "requested": len(signs),
        "items": items,
        "truncated": truncated,
    }
    return tool_ok(text, structured, usable=True)


PDD_SEARCH_GOODS = McpToolDefinition(
    id=TOOL_SEARCH,
    title="拼多多商品搜索",
    description=(
        "按关键词搜索拼多多商品，支持价格区间、仅看有券和排序。"
        "结果含商品链接与 goods_id；要可直接发给用户的推广短链时用 pdd_generate_promotion_url，"
        "要看 SKU、券细则等详情时用 pdd_get_goods_detail。"
        "拼多多商品页由 JS 渲染，不要用网页抓取工具抓取。"
    ),
    remark=(
        "拼多多多多进宝官方搜索接口（直连网关，使用自有联盟账号）。需配置 client_id / "
        "client_secret 与已备案授权的推广位 pid；账号被限流（40009）时需更换账号。"
        "3C 数码等类目联盟商品较少，可能返空；pdd_explore_deals 不支持关键词，不能替代搜索。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "keyword": {"type": "string", "description": "搜索关键词，如“无线鼠标”“iPhone 17”。"},
            "sort_type": {
                "type": "string",
                "description": "排序方式，默认综合排序。",
                "enum": list(SORT_MAP),
            },
            "has_coupon": {"type": "boolean", "description": "仅返回有优惠券的商品。"},
            "price_min": {"type": "number", "description": "最低价格，单位元。"},
            "price_max": {"type": "number", "description": "最高价格，单位元。"},
            "page": {"type": "integer", "description": "页码，默认 1。", "default": 1},
            "page_size": {
                "type": "integer",
                "description": "每页数量（10-100），默认 20。",
                "default": 20,
            },
        },
        "required": ["keyword"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "keyword": {"type": "string"},
            "count": {"type": "integer"},
            "items": {"type": "array"},
            "truncated": {"type": "boolean"},
        },
    },
    handler=handle_pdd_search_goods,
    config_schema=PDD_DDK_CONFIG_SCHEMA,
    config_key=CONFIG_KEY,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)

PDD_GET_GOODS_DETAIL = McpToolDefinition(
    id=TOOL_DETAIL,
    title="拼多多商品详情",
    description=(
        "用拼多多商品的 goods_sign 查询完整信息：到手价、优惠券、SKU 规格、图片、goods_id 和商品链接。"
        "goods_sign 来自 pdd_search_goods 或 pdd_explore_deals 的结果。"
        "拼多多商品页由 JS 渲染，不要用网页抓取工具抓取；要可分享的推广短链时用 "
        "pdd_generate_promotion_url。"
    ),
    remark="拼多多多多进宝官方商品详情接口（直连网关）。",
    input_schema={
        "type": "object",
        "properties": {
            "goods_sign": {"type": "string", "description": "商品签名 ID，从搜索结果中获取。"},
        },
        "required": ["goods_sign"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "found": {"type": "boolean"},
            "goods": {"type": "object"},
        },
    },
    handler=handle_pdd_get_goods_detail,
    config_schema=PDD_DDK_CONFIG_SCHEMA,
    config_key=CONFIG_KEY,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)

PDD_EXPLORE_DEALS = McpToolDefinition(
    id=TOOL_EXPLORE,
    title="拼多多逛好价",
    description=(
        "按频道浏览拼多多精选商品，无需关键词：销量榜、热销榜、百亿补贴、秒杀、"
        "千万补贴、千万神券、品牌黑标、精选爆品。不知道买什么时可以逛一逛。"
        "结果不支持关键词或品类筛选，用户查询具体商品时不要用它替代商品搜索。"
    ),
    remark="拼多多多多进宝官方推荐接口（直连网关）；活动频道以 activity_tags 数组传参。",
    input_schema={
        "type": "object",
        "properties": {
            "channel": {
                "type": "string",
                "description": "频道名称，默认销量榜。",
                "enum": list(CHANNEL_CHOICES),
                "default": "销量榜",
            },
            "limit": {
                "type": "integer",
                "description": "返回数量（10-50），默认 20。",
                "minimum": 10,
                "maximum": 50,
                "default": 20,
            },
        },
    },
    output_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "channel": {"type": "string"},
            "count": {"type": "integer"},
            "items": {"type": "array"},
            "truncated": {"type": "boolean"},
        },
    },
    handler=handle_pdd_explore_deals,
    config_schema=PDD_DDK_CONFIG_SCHEMA,
    config_key=CONFIG_KEY,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)

PDD_GENERATE_PROMOTION_URL = McpToolDefinition(
    id=TOOL_PROMOTION_URL,
    title="拼多多推广链接",
    description=(
        "把商品的 goods_sign 转成拼多多官方推广短链，可直接发给用户点击，自带优惠券与推广归因。"
        "goods_sign 来自 pdd_search_goods 或 pdd_explore_deals 的结果，一次最多 10 个。"
        "需要给用户可点击的拼多多链接时用它，不要用网页抓取工具抓拼多多商品页。"
    ),
    remark="拼多多多多进宝官方推广链接接口（直连网关）；短链带时效，过期后重新生成。",
    input_schema={
        "type": "object",
        "properties": {
            "goods_sign_list": {
                "type": "array",
                "items": {"type": "string"},
                "description": "商品签名 ID 列表，来自搜索结果，最多 10 个。",
            },
        },
        "required": ["goods_sign_list"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "count": {"type": "integer"},
            "items": {"type": "array"},
            "truncated": {"type": "boolean"},
        },
    },
    handler=handle_pdd_generate_promotion_url,
    config_schema=PDD_DDK_CONFIG_SCHEMA,
    config_key=CONFIG_KEY,
    result_mode="reference",
    read_only=True,
    parallel_safe=True,
)