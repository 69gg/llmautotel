"""客户七要素提取与 SOP 意向评级。"""

from __future__ import annotations

from llmautotel.profile import CustomerProfile, extract_profile, parse_budget, score_lead


def turns(*texts: str) -> list[dict[str, str]]:
    return [{"role": "user", "text": text} for text in texts]


def test_potential_needs_connected_and_plan() -> None:
    profile = extract_profile(turns("有购车计划，想买辆车"))
    assert profile.confirmed_value("purchase_plan") == "yes"
    assert profile.lead_level == "potential"


def test_high_when_model_or_budget_confirmed() -> None:
    profile = extract_profile(turns("想买亚洲龙，预算25万左右"))
    assert profile.confirmed_value("intended_model") == "亚洲龙"
    assert profile.confirmed_value("budget") == "25万"
    assert profile.lead_level == "high"


def test_very_high_requires_wechat_accepted() -> None:
    profile = extract_profile(turns("想买亚洲龙，预算25万", "可以加微信"))
    assert profile.confirmed_value("wechat_intent") == "accepted"
    assert profile.lead_level == "very_high"


def test_wechat_rejection_does_not_downgrade() -> None:
    profile = extract_profile(turns("想买亚洲龙，预算25万", "不用加微信"))
    assert profile.confirmed_value("wechat_intent") == "rejected"
    assert profile.lead_level == "high"


def test_already_bought_is_invalid() -> None:
    profile = extract_profile(turns("已经买完车了"))
    assert profile.confirmed_value("purchase_plan") == "already_bought"
    assert profile.lead_level == "invalid"
    assert profile.follow_up_action == "none"


def test_price_question_without_plan_is_unconfirmed() -> None:
    profile = extract_profile(turns("凯美瑞现在落地多少钱？"))
    assert profile.confirmed_value("intended_model") == "凯美瑞"
    assert profile.confirmed_value("purchase_plan") is None
    assert profile.lead_level == "unconfirmed"


def test_unconfirmed_fields_do_not_raise_rating() -> None:
    profile = CustomerProfile()
    profile.call_status.set("connected", source="system", confirmed=True)
    profile.purchase_plan.set("yes", source="customer", confirmed=True)
    profile.budget.set("25万", source="inferred", confirmed=False)
    assert score_lead(profile) == "potential"


def test_trade_in_and_payment_confirmed() -> None:
    profile = extract_profile(turns("有购车计划", "有台旧车想置换", "考虑贷款"))
    assert profile.confirmed_value("trade_in") == "yes"
    assert profile.confirmed_value("payment_method") == "loan"
    assert profile.lead_level == "high"


def test_region_and_wechat_considering() -> None:
    profile = extract_profile(turns("想买", "我在朝阳区", "微信再说吧"))
    assert profile.confirmed_value("customer_region") == "朝阳区"
    assert profile.confirmed_value("wechat_intent") == "considering"
    assert profile.lead_level == "high"


def test_do_not_call_and_human_handoff() -> None:
    profile = extract_profile(turns("不要给我打电话了"))
    assert profile.do_not_call is True
    assert profile.purchase_plan.value == "no"
    assert profile.follow_up_action == "do_not_call"

    handoff = extract_profile(turns("我要转人工"))
    assert handoff.needs_human is True
    assert handoff.follow_up_action == "human_handoff"


def test_one_shot_info_and_changed_model() -> None:
    profile = extract_profile(
        turns("想买亚洲龙豪华版，预算25万，有旧车置换，考虑贷款，我在朝阳区")
    )
    assert profile.confirmed_value("intended_model") == "亚洲龙"
    assert profile.confirmed_value("intended_trim") == "豪华版"
    assert profile.confirmed_value("budget") == "25万"
    assert profile.confirmed_value("trade_in") == "yes"
    assert profile.confirmed_value("payment_method") == "loan"
    assert profile.confirmed_value("customer_region") == "朝阳区"
    assert profile.lead_level == "high"

    changed = extract_profile(turns("想买亚洲龙", "其实我更喜欢凯美瑞"))
    assert changed.confirmed_value("intended_model") == "凯美瑞"


def test_model_match_ignores_asr_spaces() -> None:
    profile = extract_profile(turns("我想买红旗 H 五，预算20万"), models=["红旗H5"])
    assert profile.confirmed_value("intended_model") == "红旗H5"
    assert profile.confirmed_value("budget") == "20万"


def test_brand_model_extracted_without_knowledge() -> None:
    profile = extract_profile(turns("我想买红旗 H 五"))
    assert profile.confirmed_value("intended_model") == "红旗H5"
    other = extract_profile(turns("看中丰田凯美瑞"))
    assert other.confirmed_value("intended_model") == "凯美瑞"


def test_chinese_numeral_budget() -> None:
    assert parse_budget("预算二十万左右") == "20万"
    assert parse_budget("预算二十五万") == "25万"
    assert parse_budget("大概十五万") == "15万"
    assert parse_budget("十万以内") == "10万"
    assert parse_budget("预算一百二十万") == "120万"
    assert parse_budget("预算 25 万") == "25万"
    profile = extract_profile(turns("想买车，预算二十万"))
    assert profile.confirmed_value("budget") == "20万"
    assert profile.lead_level == "high"


def test_field_meta_records_source_and_confirmed() -> None:
    output = extract_profile(turns("预算20万")).to_output()
    meta = output["field_meta"]["budget"]
    assert meta["value"] == "20万"
    assert meta["source"] == "customer"
    assert meta["confirmed"] is True
    assert meta["updated_at"]


def test_assistant_wechat_question_is_not_customer_confirmation() -> None:
    transcript = [
        {"role": "assistant", "text": "方便加个微信吗？"},
        {"role": "user", "text": "好的"},
    ]
    profile = extract_profile(transcript)
    assert profile.confirmed_value("wechat_intent") is None


def test_empty_transcript_keeps_unconfirmed() -> None:
    profile = extract_profile([])
    assert profile.lead_level == "unconfirmed"
    assert profile.conversation_summary == "通话完成，信息待确认。"
