"""对话阶段状态机、会话记忆与档案工具。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from pipecat.processors.aggregators.llm_context import LLMContext

from llmautotel.dialogue import GUIDANCE_MARK, CallStage, DialogueManager
from llmautotel.models import AppSettings


def manager() -> DialogueManager:
    return DialogueManager(AppSettings())


def test_stage_progresses_with_confirmed_elements() -> None:
    dialogue = manager()
    dialogue.observe("user", "想买亚洲龙")
    assert dialogue.stage == CallStage.MODEL_DISCOVERY
    dialogue.observe("user", "预算25万左右")
    assert dialogue.stage == CallStage.TRADE_IN
    dialogue.observe("user", "有旧车想置换")
    assert dialogue.stage == CallStage.PAYMENT
    dialogue.observe("user", "考虑贷款")
    assert dialogue.stage == CallStage.LOCATION
    dialogue.observe("user", "我在朝阳区")
    assert dialogue.stage == CallStage.WECHAT
    dialogue.observe("user", "可以加微信")
    assert dialogue.stage == CallStage.CLOSING


def test_guidance_contains_confirmed_and_next_step() -> None:
    dialogue = manager()
    dialogue.observe("user", "想买亚洲龙")
    text = dialogue.guidance()
    assert text.startswith(GUIDANCE_MARK)
    assert "意向车型=亚洲龙" in text
    assert "尚未获取" in text and "预算" in text
    assert "下一步建议" in text and "预算" in text


def test_asked_questions_tracked_and_flagged_once() -> None:
    dialogue = manager()
    dialogue.observe("assistant", "您有旧车需要置换吗？")
    assert "trade_in" in dialogue.asked
    assert "已经问过但客户没有确认" in dialogue.guidance()
    dialogue.observe("user", "有旧车想置换")
    assert "已经问过但客户没有确认" not in dialogue.guidance()


def test_wechat_only_once_and_rejection_remembered() -> None:
    dialogue = manager()
    dialogue.observe("assistant", "方便加个微信吗？")
    assert dialogue.wechat_asked is True
    assert "只主动邀请一次" in dialogue.guidance()
    dialogue.observe("user", "不用加微信")
    assert dialogue.wechat_declined is True
    assert "不得再次要求" in dialogue.guidance()


def test_do_not_call_and_human_handoff_stages() -> None:
    dialogue = manager()
    dialogue.observe("user", "不要给我打电话了")
    assert dialogue.stage == CallStage.DO_NOT_CALL
    assert "立即礼貌结束" in dialogue.guidance()

    other = manager()
    other.observe("user", "我要转人工")
    assert other.stage == CallStage.HUMAN_HANDOFF
    assert "转交人工" in other.guidance()


def test_profile_merge_keeps_latest_confirmed_value() -> None:
    dialogue = manager()
    dialogue.observe("user", "想买亚洲龙")
    dialogue.observe("user", "其实我更喜欢凯美瑞")
    assert dialogue.profile.confirmed_value("intended_model") == "凯美瑞"


def test_apply_guidance_injects_before_last_user_and_replaces_previous() -> None:
    context = LLMContext(
        [
            {"role": "system", "content": "系统提示"},
            {"role": "user", "content": "你好"},
        ]
    )
    dialogue = manager()
    dialogue.observe("user", "想买亚洲龙")
    dialogue.apply_guidance(context)
    messages = context.get_messages()
    assert messages[-1]["role"] == "user"
    assert any(
        str(message.get("content", "")).startswith(GUIDANCE_MARK) for message in messages
    )
    dialogue.apply_guidance(context)
    assert (
        sum(
            1
            for message in context.get_messages()
            if str(message.get("content", "")).startswith(GUIDANCE_MARK)
        )
        == 1
    )


async def test_update_profile_tool_sets_field_and_recomputes_level() -> None:
    dialogue = manager()
    params = SimpleNamespace(
        arguments={"field": "purchase_plan", "value": "yes", "confirmed": True},
        result_callback=AsyncMock(),
    )
    await dialogue.update_profile(params)
    assert dialogue.profile.confirmed_value("purchase_plan") == "yes"
    assert dialogue.profile.lead_level == "potential"
    result = params.result_callback.await_args.args[0]
    assert result["accepted"] is True and "lead_level" in result


async def test_update_profile_rejects_unconfirmed_values() -> None:
    dialogue = manager()
    params = SimpleNamespace(
        arguments={"field": "budget", "value": "20万", "confirmed": False},
        result_callback=AsyncMock(),
    )
    await dialogue.update_profile(params)
    assert dialogue.profile.confirmed_value("budget") is None


async def test_mark_do_not_call_tool() -> None:
    dialogue = manager()
    params = SimpleNamespace(
        arguments={"evidence": "别再打了"},
        result_callback=AsyncMock(),
    )
    await dialogue.mark_do_not_call(params)
    assert dialogue.do_not_call is True
    assert dialogue.stage == CallStage.DO_NOT_CALL
    assert dialogue.profile.do_not_call is True


async def test_request_human_tool() -> None:
    dialogue = manager()
    params = SimpleNamespace(
        arguments={"reason": "客户要求转人工"},
        result_callback=AsyncMock(),
    )
    await dialogue.request_human(params)
    assert dialogue.human_requested is True
    assert dialogue.stage == CallStage.HUMAN_HANDOFF
    assert dialogue.profile.needs_human is True
