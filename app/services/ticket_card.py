"""抢票任务卡片 schema 校验（生成器与开放 API 二共用）。"""

import re
from datetime import datetime

from app.services.field_crypto import is_valid_id, is_valid_phone

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# 12306 getPassengerDTOs 只下发掩码证件号（实测 4 前缀 + 11 星 + 3 后缀），明文由 allEncStr 承载。
_MASKED_ID_RE = re.compile(r"^\d{2,6}\*{8,13}[\dX]{2,4}$")


def _is_masked_id(value: str) -> bool:
    return len(value) == 18 and bool(_MASKED_ID_RE.fullmatch(value))


def _seat_names() -> set[str]:
    # 惰性导入：mcp_hub.travel 包初始化会反向引用本模块，顶层导入会成环。
    from mcp_hub.travel.railway_tickets import SEAT_TYPES

    return {name for name, _ in SEAT_TYPES.values()}


def _valid_date(value: object) -> bool:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _valid_sale_time(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d %H:%M")
        return True
    except ValueError:
        return False


# pending=结果未知/账号被未付款订单阻塞：需用户确认，既不算成功也不算失败。
_RESULT_STATUSES = {"success", "failed", "pending", "cancelled"}
_SUBTASK_STATUSES = {"scheduled", "precheck", "running", "success", "failed", "pending", "cancelled"}


def _validate_result_card(card: dict) -> list[str]:
    """stage=result 的执行结果存证：轻量校验，不带乘车人/账户等敏感字段。"""
    reasons: list[str] = []
    if not str(card.get("batch_id") or "").strip():
        reasons.append("result 卡片必须提供 batch_id")
    if not isinstance(card.get("parent_message_id"), int):
        reasons.append("result 卡片必须提供 parent_message_id（指向 confirmed 卡片消息 id）")
    if card.get("status") not in _RESULT_STATUSES:
        reasons.append("status 必须为 success、failed、pending 或 cancelled")
    if not str(card.get("summary") or "").strip():
        reasons.append("result 卡片必须提供 summary")
    travel_dates = card.get("travel_dates")
    if not isinstance(travel_dates, list) or not travel_dates:
        reasons.append("travel_dates 不能为空")
    else:
        for item in travel_dates:
            if not _valid_date(item):
                reasons.append(f"travel_dates 含非法日期：{item!r}（要求 YYYY-MM-DD）")
    trains = card.get("trains")
    if not isinstance(trains, list) or not trains:
        reasons.append("trains 不能为空")
    else:
        for index, train in enumerate(trains, start=1):
            if not isinstance(train, dict) or not str(train.get("train_code") or "").strip():
                reasons.append(f"trains 第 {index} 项缺少 train_code")
    subtasks = card.get("subtasks")
    if not isinstance(subtasks, list) or not subtasks:
        reasons.append("subtasks 不能为空")
    else:
        for index, sub in enumerate(subtasks, start=1):
            if not isinstance(sub, dict):
                reasons.append(f"subtasks[{index - 1}] 必须为对象")
                continue
            if not _valid_date(sub.get("travel_date")):
                reasons.append(f"subtasks[{index - 1}] 的 travel_date 非法（要求 YYYY-MM-DD）")
            if sub.get("status") not in _SUBTASK_STATUSES:
                reasons.append(f"subtasks[{index - 1}] 的 status 非法")
            for field in ("fail_reason", "order_no"):
                if sub.get(field) is not None and not isinstance(sub.get(field), str):
                    reasons.append(f"subtasks[{index - 1}] 的 {field} 必须为字符串")
    return reasons


def validate_card(card: dict) -> list[str]:
    """返回错误原因列表，空列表=合法。"""
    reasons: list[str] = []
    if not isinstance(card, dict):
        return ["卡片必须是 JSON 对象"]
    if card.get("type") != "抢票":
        reasons.append("type 必须为「抢票」")
    stage = card.get("stage")
    if stage == "result":
        return reasons + _validate_result_card(card)
    if stage not in {"generated", "confirmed"}:
        reasons.append("stage 必须为 generated、confirmed 或 result")

    if stage == "generated":
        if card.get("parent_message_id") is not None:
            reasons.append("generated 卡片的 parent_message_id 必须为 null")
    elif stage == "confirmed":
        account = card.get("account")
        if not isinstance(account, dict) or not str(account.get("username") or "").strip():
            reasons.append("confirmed 卡片必须提供 account.username")
        if not card.get("passengers"):
            reasons.append("confirmed 卡片必须提供 passengers")
        if card.get("parent_message_id") in (None, ""):
            reasons.append("confirmed 卡片必须提供 parent_message_id")

    travel_dates = card.get("travel_dates")
    if not isinstance(travel_dates, list) or not travel_dates:
        reasons.append("travel_dates 不能为空")
        travel_dates = []
    for item in travel_dates:
        if not _valid_date(item):
            reasons.append(f"travel_dates 含非法日期：{item!r}（要求 YYYY-MM-DD）")

    sale_times = card.get("sale_times")
    if not isinstance(sale_times, dict):
        reasons.append("sale_times 必须为对象")
        sale_times = {}
    for day in travel_dates:
        if not isinstance(day, str):
            continue
        if day not in sale_times:
            reasons.append(f"sale_times 缺少日期 {day} 的起售时间")
        elif not _valid_sale_time(sale_times[day]):
            reasons.append(f"sale_times[{day}] 格式必须为 YYYY-MM-DD HH:MM")

    immediate_dates = card.get("immediate_dates")
    if immediate_dates is not None:
        if not isinstance(immediate_dates, list):
            reasons.append("immediate_dates 必须为数组")
        else:
            for item in immediate_dates:
                if not _valid_date(item):
                    reasons.append(f"immediate_dates 含非法日期：{item!r}（要求 YYYY-MM-DD）")
                elif item not in travel_dates:
                    reasons.append(f"immediate_dates 含 travel_dates 之外的日期：{item}")

    trains = card.get("trains")
    if not isinstance(trains, list) or not trains:
        reasons.append("trains 不能为空")
        trains = []
    for index, train in enumerate(trains, start=1):
        if not isinstance(train, dict):
            reasons.append(f"trains[{index - 1}] 必须为对象")
            continue
        if train.get("priority") != index:
            reasons.append(f"trains priority 必须从 1 连续递增，第 {index} 项应为 {index}")
        for field in ("train_code", "from_station", "to_station"):
            if not str(train.get(field) or "").strip():
                reasons.append(f"trains 第 {index} 项缺少 {field}")

    seats = card.get("seat_preferences")
    if not isinstance(seats, list) or not seats:
        reasons.append("seat_preferences 不能为空")
    else:
        seat_names = _seat_names()
        for seat in seats:
            if seat not in seat_names:
                reasons.append(f"seat_preferences 含非法席别：{seat!r}")

    count = card.get("passenger_count")
    if not isinstance(count, int) or count < 1:
        reasons.append("passenger_count 必须为正整数")
    passengers = card.get("passengers")
    if passengers is not None:
        if not isinstance(passengers, list):
            reasons.append("passengers 必须为数组")
        else:
            if isinstance(count, int) and len(passengers) != count:
                reasons.append("passengers 数量必须等于 passenger_count")
            for index, passenger in enumerate(passengers, start=1):
                if not isinstance(passenger, dict):
                    reasons.append(f"passengers[{index - 1}] 必须为对象")
                    continue
                id_number = str(passenger.get("id_number") or "")
                if not (is_valid_id(id_number) or _is_masked_id(id_number)):
                    reasons.append(
                        f"乘车人 {index} 的 id_number 必须为 18 位且通过 GB 11643 校验位验证，或 12306 下发的掩码证件号"
                    )
                phone = str(passenger.get("phone") or "")
                if not is_valid_phone(phone):
                    reasons.append(f"乘车人 {index} 的 phone 必须为 1[3-9] 开头的 11 位手机号")
    return reasons