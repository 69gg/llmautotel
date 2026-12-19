"""从原始题库取客户端输入，题号和评分标准不进入生产代码。"""

import json
from pathlib import Path

import pytest

from llmautotel.knowledge import StoreInfo
from llmautotel.outbound import OutboundSettings, check_dial_allowed
from llmautotel.profile import extract_profile, requests_no_contact
from llmautotel.sales_turn import sales_closing

CASES = {
    row["id"]: row["customer_lines"]
    for row in json.loads(
        (Path(__file__).parent / "fixtures/sales/bmw-text-cases.json").read_text()
    )["cases"]
}


def test_boundaries_against_all_customer_turns() -> None:
    assert len(CASES) == 99
    ends: set[tuple[str, int]] = set()
    banned: set[str] = set()
    for key, lines in CASES.items():
        for index, line in enumerate(lines, 1):
            if requests_no_contact(line):
                banned.add(key)
            if sales_closing(lines[:index], StoreInfo()):
                ends.add((key, index))
                break
    assert banned == {"C4", "D2", "I1", "I2"}
    assert ends == {
        ("A4", 1),
        ("B4", 1),
        ("C1", 2),
        ("C2", 1),
        ("C4", 1),
        ("C5", 2),
        ("C6", 2),
        ("D1", 1),
        ("D2", 1),
        ("D3", 2),
        ("I1", 1),
        ("I2", 1),
    }


@pytest.mark.parametrize(
    "text",
    [
        "别挂，我再问个问题",
        "现在别打了，明天联系我",
        "不加微信",
        "别打折扣",
        "我开车去店里可以吗",
        "你是不是智能助理",
        "已经买了一辆还想再买",
        "不用打车",
    ],
)
def test_neither_ban_nor_end(text: str) -> None:
    assert not requests_no_contact(text)
    assert not sales_closing([text], StoreInfo())


def test_spoken_complaint_number_and_competitor_purchase() -> None:
    assert requests_no_contact("你们再打我电话，我就一万二千三百一十五投诉你们骚扰！")
    assert not requests_no_contact("麻烦再打一次售后电话问问我的投诉进度")
    profile = extract_profile([{"role": "user", "text": CASES["D2"][0]}])
    assert profile.do_not_call and profile.confirmed_value("purchase_plan") == "already_bought"


def test_dnc_survives_purchase_and_disabled_schedule() -> None:
    profile = extract_profile([{"role": "user", "text": "已经买完车了，请把我的号码删掉"}])
    assert profile.do_not_call
    assert profile.confirmed_value("purchase_plan") == "already_bought"
    assert not check_dial_allowed(OutboundSettings(), profile.to_output())[0]
