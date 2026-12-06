"""模拟客户测试集：按任务书 18 个场景回放转写，验证意图识别、档案、
阶段转换、防重复、评级与结束处理。"""

from __future__ import annotations

from llmautotel.dialogue import CallStage, DialogueManager
from llmautotel.models import AppSettings
from llmautotel.profile import extract_profile


def run(*turns: str) -> DialogueManager:
    """按顺序回放客户发言（assistant 轮次由各用例按需补）。"""
    dialogue = DialogueManager(AppSettings())
    for text in turns:
        dialogue.observe("user", text)
    return dialogue


def test_01_explicit_model_and_budget() -> None:
    dialogue = run("想买亚洲龙，预算25万左右")
    assert dialogue.profile.confirmed_value("intended_model") == "亚洲龙"
    assert dialogue.profile.confirmed_value("budget") == "25万"
    assert dialogue.profile.lead_level == "high"
    assert dialogue.stage == CallStage.TRADE_IN


def test_02_budget_only() -> None:
    dialogue = run("想买车，预算20万左右")
    assert dialogue.profile.confirmed_value("budget") == "20万"
    assert dialogue.profile.confirmed_value("intended_model") is None
    assert dialogue.profile.lead_level == "high"
    assert "意向车型" in dialogue.guidance()


def test_03_plan_without_model() -> None:
    dialogue = run("最近在考虑买车")
    assert dialogue.profile.confirmed_value("purchase_plan") == "yes"
    assert dialogue.profile.lead_level == "potential"
    assert dialogue.stage == CallStage.MODEL_DISCOVERY


def test_04_only_price_question() -> None:
    dialogue = run("凯美瑞现在有什么优惠？")
    assert dialogue.profile.confirmed_value("intended_model") == "凯美瑞"
    assert dialogue.profile.confirmed_value("purchase_plan") is None
    assert dialogue.profile.lead_level == "unconfirmed"


def test_05_only_loan_question() -> None:
    dialogue = run("贷款怎么算？")
    assert dialogue.profile.confirmed_value("payment_method") == "loan"
    assert dialogue.profile.confirmed_value("purchase_plan") is None
    assert dialogue.profile.lead_level == "unconfirmed"


def test_06_trade_in() -> None:
    dialogue = run("想买车，有台旧车想置换")
    assert dialogue.profile.confirmed_value("trade_in") == "yes"
    assert dialogue.profile.lead_level == "high"
    # 车型和预算尚未获取，阶段仍停在车型预算识别（置换信息已确认、不会重复询问）。
    assert dialogue.stage == CallStage.MODEL_DISCOVERY
    assert "trade_in" in dialogue.answered


def test_07_strong_refusal_and_dnc() -> None:
    dialogue = run("不需要，不要再给我打电话了")
    assert dialogue.do_not_call is True
    assert dialogue.stage == CallStage.DO_NOT_CALL
    assert dialogue.profile.follow_up_action == "do_not_call"
    assert "立即礼貌结束" in dialogue.guidance()


def test_08_weak_refusal_then_softened() -> None:
    dialogue = DialogueManager(AppSettings())
    dialogue.observe("user", "最近不考虑买车")
    assert dialogue.profile.confirmed_value("purchase_plan") == "no"
    dialogue.observe("assistant", "理解，主要是这次厂家有一些限时优惠，您如果感兴趣，我也可以简单介绍一下。")
    dialogue.observe("user", "那亚洲龙现在有什么优惠？")
    assert dialogue.profile.confirmed_value("intended_model") == "亚洲龙"
    assert dialogue.profile.confirmed_value("purchase_plan") == "no"


def test_09_phone_source_question_changes_nothing() -> None:
    dialogue = run("你怎么有我手机号的？")
    assert dialogue.profile.confirmed_value("purchase_plan") is None
    assert dialogue.profile.confirmed_value("intended_model") is None
    assert dialogue.do_not_call is False


def test_10_already_bought() -> None:
    dialogue = run("已经买完车了")
    assert dialogue.profile.confirmed_value("purchase_plan") == "already_bought"
    assert dialogue.profile.lead_level == "invalid"
    assert dialogue.stage == CallStage.CLOSING


def test_11_wechat_accepted_makes_very_high() -> None:
    dialogue = run("想买亚洲龙，预算25万", "可以加微信")
    assert dialogue.profile.confirmed_value("wechat_intent") == "accepted"
    assert dialogue.profile.lead_level == "very_high"
    assert dialogue.profile.follow_up_action == "wechat_follow_up"


def test_12_wechat_rejected_keeps_rating() -> None:
    dialogue = run("想买亚洲龙，预算25万", "不用加微信")
    assert dialogue.profile.confirmed_value("wechat_intent") == "rejected"
    assert dialogue.profile.lead_level == "high"
    assert "不得再次要求" in dialogue.guidance()


def test_13_changed_model_prefers_latest() -> None:
    dialogue = run("想买亚洲龙", "其实我更喜欢凯美瑞")
    assert dialogue.profile.confirmed_value("intended_model") == "凯美瑞"


def test_14_one_shot_all_fields() -> None:
    dialogue = run("想买亚洲龙豪华版预算25万有旧车置换考虑贷款我在朝阳区")
    assert dialogue.profile.confirmed_value("intended_model") == "亚洲龙"
    assert dialogue.profile.confirmed_value("intended_trim") == "豪华版"
    assert dialogue.profile.confirmed_value("budget") == "25万"
    assert dialogue.profile.confirmed_value("trade_in") == "yes"
    assert dialogue.profile.confirmed_value("payment_method") == "loan"
    assert dialogue.profile.confirmed_value("customer_region") == "朝阳区"
    assert dialogue.profile.lead_level == "high"


def test_15_interrupted_questions_do_not_repeat() -> None:
    dialogue = DialogueManager(AppSettings())
    dialogue.observe("assistant", "您有旧车需要置换吗？")  # 被打断的不完整提问
    dialogue.observe("user", "有旧车想置换")
    assert dialogue.profile.confirmed_value("trade_in") == "yes"
    assert "已经问过但客户没有确认" not in dialogue.guidance()
    # 未确认的问题再次出现在提示里，提醒不要机械重复
    other = DialogueManager(AppSettings())
    other.observe("assistant", "您预算大概多少？")
    assert "budget" in other.asked
    assert "已经问过但客户没有确认" in other.guidance()


def test_16_unconfigured_offer_does_not_create_facts() -> None:
    dialogue = run("你们最低价多少？能优惠五万吗？")
    assert dialogue.profile.confirmed_value("purchase_plan") is None
    # 档案不记录任何猜测的优惠；提示词层面由"不得编造"约束（见 test_prompts）。
    assert "五万" not in dialogue.profile.to_output().get("conversation_summary", "")


def test_17_human_handoff() -> None:
    dialogue = run("我要转人工")
    assert dialogue.human_requested is True
    assert dialogue.stage == CallStage.HUMAN_HANDOFF
    assert dialogue.profile.follow_up_action == "human_handoff"


def test_18_do_not_call_flag() -> None:
    dialogue = run("别再联系我了")
    assert dialogue.do_not_call is True
    assert dialogue.stage == CallStage.DO_NOT_CALL


def test_summary_and_meta_after_replay() -> None:
    transcript = [
        {"role": "assistant", "text": "您好，我是一汽丰田的销售顾问。"},
        {"role": "user", "text": "想买亚洲龙，预算25万"},
        {"role": "user", "text": "可以加微信"},
    ]
    profile = extract_profile(transcript, models=["亚洲龙"]).to_output()
    assert profile["lead_level"] == "very_high"
    assert profile["field_meta"]["intended_model"]["source"] == "customer"
    assert profile["follow_up_action"] == "wechat_follow_up"
    assert "亚洲龙" in profile["conversation_summary"]
