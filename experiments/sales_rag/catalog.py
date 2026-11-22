"""从销售样例生成当前门店可在电话中使用的资料。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

type Record = dict[str, Any]

SECTIONS = {
    "store": "地址、地标、交通、营业时间",
    "inventory": "车系、配置、颜色、现车状态",
    "offers": "本地已生效且可公开的活动。草稿、未公开活动和金额不在结果中",
    "financing": "首付范围、可选贷款期限、有无免息",
    "visit": "到店后有哪些服务",
}


def active_on(row: Record, day: date) -> bool:
    return (
        date.fromisoformat(row["effective_from"]) <= day <= date.fromisoformat(row["effective_to"])
    )


def dealer_context(data: Record, store_id: str, as_of: datetime) -> Record:
    if as_of.utcoffset() is None:
        raise ValueError("as_of 需要包含时区")
    stores = data["I-1"]
    store = next(row for row in stores["store"] if row["store_id"] == store_id)
    city = store["city_code"]
    series = {row["model_id"]: row["series"] for row in stores["series_model"]}

    inventory: list[Record] = []
    for row in stores["inventory"]:
        if row["store_id"] != store_id:
            continue
        entry = {"series": series[row["model_id"]], "availability": "needs_confirmation"}
        updated = datetime.fromisoformat(row["updated_at"])
        if updated.utcoffset() is not None and timedelta() <= as_of - updated <= timedelta(
            hours=24
        ):
            entry.update(
                config=row["config"],
                color=row["color"],
                availability="in_stock"
                if row["qty"] > (row.get("reserved") or 0)
                else "out_of_stock",
            )
        if entry not in inventory:
            inventory.append(entry)

    return {
        "store": {
            field: store[field]
            for field in ("short_name", "city", "address", "landmark", "business_hours")
            if field in store
        }
        | {"traffic": store.get("speak", {}).get("traffic")},
        "inventory": inventory,
        "offers": [
            {field: row.get(field) for field in ("policy_name", "scope", "scope_value")}
            for row in data["I-2"]["policy"]
            if row["city_code"] in (city, "ALL")
            and row["can_say_on_phone"] is True
            and row["status"] in ("active", "expiring")
            and active_on(row, as_of.date())
        ],
        "financing": [
            {
                field: row[field]
                for field in ("brand", "down_payment_ratio", "term_months", "is_interest_free")
            }
            for row in data["I-3"]["loan_policy"]
            if row["city_code"] in (city, "ALL") and active_on(row, as_of.date())
        ],
        "visit": [
            row["step_name"] for row in data["I-3"]["sales_flow"] if row["ai_can_promise"] is True
        ],
    }


def lookup_sections(context: Record, arguments: str) -> Record:
    try:
        request: object = json.loads(arguments)
        sections = request.get("sections") if isinstance(request, dict) else None
        # Seed-Realtime 有时把数组编码为 JSON 字符串。
        if isinstance(sections, str):
            sections = json.loads(sections)
    except (TypeError, ValueError):
        return {"error": "invalid_arguments"}
    if (
        not isinstance(sections, list)
        or not sections
        or any(not isinstance(section, str) or section not in context for section in sections)
    ):
        return {"error": "invalid_sections"}
    return {section: context[section] for section in sections}
