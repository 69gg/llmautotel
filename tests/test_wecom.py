"""企业微信接入模块、双渠道提示词与 DeepSeek 参数兼容性测试。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_wecom_queue import Gateway

from llmautotel.config import RuntimeConfig
from llmautotel.dialogue import DialogueManager
from llmautotel.knowledge import KnowledgeSettings, ModelInfo, Offer, StoreInfo
from llmautotel.main import create_app
from llmautotel.models import AppSettings, LLMSettings
from llmautotel.prompts import consultation_system_prompt, sales_system_prompt
from llmautotel.sop import compile_sop, dealer_sop_graph
from llmautotel.store import Store
from llmautotel.wecom.llm import build_wecom_chat_kwargs, generate_wecom_reply, sanitize_wecom_reply
from llmautotel.wecom.service import WeComService, parse_incoming_message
from llmautotel.wecom.settings import WeComSettings


def _bmw_settings() -> AppSettings:
    settings = AppSettings()
    settings.conversation.mode = "sales"
    settings.sales.goal = "了解购车意向并邀约到店试驾"
    settings.llm = LLMSettings(
        base_url="https://api.deepseek.com",
        model="deepseek-flash",
        api_key="sk-test-secret",
        reasoning_effort="low",
    )
    settings.knowledge = KnowledgeSettings(
        store=StoreInfo(
            dealer_name="晨宝金港店",
            brand="宝马",
            address="北京市朝阳区金港汽车公园",
        ),
        models=[ModelInfo(name="宝马3系", trims=["325Li"], stock="有现车")],
        promotions=[Offer(name="置换礼", conditions="全品牌")],
    )
    settings.wecom = WeComSettings(
        enabled=True,
        gateway_url="http://127.0.0.1:8091",
        api_token="wecom-secret-token",
        auto_reply=True,
        reply_policy="whitelist",
        allowed_conversations=["测试客户", "宝马测试群"],
        debounce_seconds=0.0,
        custom_instructions="优先邀约周末到晨宝金港店试驾。",
    )
    return settings


def test_prompts_generalized_for_wecom_and_compliance_redlines() -> None:
    settings = _bmw_settings()
    phone_prompt = sales_system_prompt(settings, today=date(2026, 12, 15), channel="phone")
    wecom_prompt = sales_system_prompt(settings, today=date(2026, 12, 15), channel="wecom")

    assert "三条一票否决合规红线" in phone_prompt
    assert "AI 身份诚实原则" in phone_prompt
    assert "电话交流规则" in phone_prompt

    assert "企微上的 AI 购车顾问" in wecom_prompt
    assert "如实回答是门店的 AI 顾问，不冒充真人" in wecom_prompt
    assert "停止营销，不挽留" in wecom_prompt
    assert "不虚构限时、即将售罄或贷款保证" in wecom_prompt
    assert "线上只报官方指导价" in wecom_prompt
    assert "优先邀约周末到晨宝金港店试驾" in wecom_prompt
    assert "电话交流规则" not in wecom_prompt
    assert "结束通话" not in wecom_prompt

    consult_wecom = consultation_system_prompt(settings, channel="wecom")
    assert "企业微信" in consult_wecom
    assert "不主动推销" in consult_wecom
    assert "三条一票否决合规红线" in consult_wecom


def test_sop_compile_supports_both_phone_and_wecom() -> None:
    graph = dealer_sop_graph()
    phone_sop, phone_open = compile_sop(graph, channel="phone")
    wecom_sop, wecom_open = compile_sop(graph, channel="wecom")
    assert "七要素" in phone_sop
    assert "礼貌收线" in phone_sop
    assert "企微场景适配" in wecom_sop
    assert "不要再连续追发消息" in wecom_sop
    assert phone_open == wecom_open


def test_dialogue_manager_skips_wechat_invite_on_wecom() -> None:
    manager = DialogueManager(_bmw_settings(), channel="wecom")
    assert manager.profile.confirmed_value("wechat_intent") == "accepted"
    assert "主动邀约试驾" in manager.guidance()
    assert "加微信" not in manager.guidance()
    assert "微信邀请已经提出过" not in manager.guidance()


def test_deepseek_kwargs_never_pass_max_tokens_and_sanitize_reply() -> None:
    llm = LLMSettings(
        base_url="https://api.deepseek.com",
        model="deepseek-flash",
        reasoning_effort="low",
    )
    kwargs = build_wecom_chat_kwargs(llm, [{"role": "user", "content": "3系有现车吗"}])
    assert kwargs["model"] == "deepseek-flash"
    assert kwargs["reasoning_effort"] == "low"
    assert "max_tokens" not in kwargs
    assert "max_completion_tokens" not in kwargs

    cleaned = sanitize_wecom_reply(
        "<think>思考过程</think>\n## 宝马3系\n**有现车**，欢迎到店试驾。"
    )
    assert cleaned == "宝马3系\n有现车，欢迎到店试驾。"


def test_wecom_settings_whitelist_and_secret_redaction() -> None:
    cfg = WeComSettings(
        enabled=True,
        gateway_url="http://127.0.0.1:8091/",
        api_token="top-secret",
        reply_policy="whitelist",
        allowed_conversations=["张三"],
        blocked_conversations=["文件传输助手"],
    )
    assert cfg.gateway_url == "http://127.0.0.1:8091"
    pub = cfg.public()
    assert pub["api_token_set"] is True
    assert "api_token" not in pub

    assert cfg.allows_conversation(conversation="张三") == (True, "allowed")
    assert cfg.allows_conversation(conversation="李四") == (False, "not_in_whitelist")
    assert cfg.allows_conversation(conversation="文件传输助手") == (False, "blocked_conversation")
    assert cfg.allows_conversation(conversation="张三", is_group=True) == (False, "groups_disabled")

    cfg_empty = WeComSettings(reply_policy="whitelist", allowed_conversations=[])
    assert cfg_empty.allows_conversation(conversation="任何人") == (False, "whitelist_empty")


def test_parse_incoming_message_filters_self_and_baseline() -> None:
    baseline = {
        "post_type": "message",
        "event_id": 10,
        "data": {
            "event_id": 10,
            "change": "insert",
            "native_delta": False,
            "message": {"source": "native", "scope": "张三", "text": "旧消息", "user_id": "u1"},
        },
    }
    assert parse_incoming_message(baseline, self_id="me") is None

    self_msg = {
        "post_type": "message",
        "event_id": 11,
        "data": {
            "event_id": 11,
            "change": "insert",
            "native_delta": True,
            "message": {"source": "native", "scope": "张三", "text": "我发的", "user_id": "me"},
        },
    }
    assert parse_incoming_message(self_msg, self_id="me") is None

    customer_msg = {
        "post_type": "message",
        "event_id": 12,
        "data": {
            "event_id": 12,
            "change": "insert",
            "native_delta": True,
            "message": {
                "source": "native",
                "scope": "测试客户",
                "text": "宝马3系现在有现车吗？",
                "user_id": "cust-1",
                "fields": {"conversation_id": "S:cust-1", "sender_name": "测试客户"},
            },
        },
    }
    parsed = parse_incoming_message(customer_msg, self_id="me")
    assert parsed is not None
    assert parsed.conversation == "测试客户"
    assert parsed.conversation_id == "S:cust-1"
    assert parsed.text == "宝马3系现在有现车吗？"
    assert parsed.is_group is False


class _FakeUsage:
    def model_dump(self) -> dict[str, int]:
        return {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}


class _FakeMessage:
    def __init__(self, content: str) -> None:
        self.content = content
        self.reasoning_content = "内部推理不应外泄"


class _FakeChoice:
    def __init__(self, content: str) -> None:
        self.message = _FakeMessage(content)


class _FakeCompletion:
    def __init__(self, content: str) -> None:
        self.choices = [_FakeChoice(content)]
        self.usage = _FakeUsage()


class _FakeCompletionsAPI:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> _FakeCompletion:
        self.calls.append(kwargs)
        return _FakeCompletion(self.reply)


class _FakeChatAPI:
    def __init__(self, reply: str) -> None:
        self.completions = _FakeCompletionsAPI(reply)


class _FakeOpenAIClient:
    def __init__(self, reply: str) -> None:
        self.chat = _FakeChatAPI(reply)


class _FakeGateway(Gateway):
    async def direct_target(self, cid: str, sender: str) -> tuple[str, str]:
        assert (cid, sender) == ("S:u-test", "u-test")
        return "测试客户", "test-target"


@pytest.mark.asyncio
async def test_wecom_service_whitelist_reply_and_persistence(tmp_path: Path) -> None:
    store = Store(tmp_path)
    await store.save_settings(_bmw_settings())
    fake_llm = _FakeOpenAIClient("宝马3系有现车，您打算全款还是贷款呢？")
    fake_gateway = _FakeGateway()
    service = WeComService(store, llm_client=fake_llm)  # type: ignore[arg-type]

    # 非白名单客户应跳过
    non_wl = {
        "post_type": "message",
        "event_id": 100,
        "data": {
            "event_id": 100,
            "change": "insert",
            "native_delta": True,
            "message": {
                "source": "native",
                "scope": "路人甲",
                "text": "你好",
                "user_id": "u-other",
            },
        },
    }
    assert await service.handle_envelope(non_wl, gateway=fake_gateway) == "not_in_whitelist"  # type: ignore[arg-type]
    assert not fake_gateway.sent

    # 白名单客户触发自动回复并持久化记录与客户档案
    wl_msg = {
        "post_type": "message",
        "event_id": 101,
        "data": {
            "event_id": 101,
            "change": "insert",
            "native_delta": True,
            "message": {
                "source": "native",
                "scope": "测试客户",
                "text": "我想买宝马3系，预算30万，在朝阳区",
                "user_id": "u-test",
                "fields": {"conversation_id": "S:u-test"},
            },
        },
    }
    result = await service.handle_envelope(wl_msg, gateway=fake_gateway)  # type: ignore[arg-type]
    assert result == "replied"
    assert len(fake_gateway.sent) == 1
    assert fake_gateway.sent[0]["conversation"] == "测试客户"
    assert "宝马3系" in fake_gateway.sent[0]["text"]
    assert "max_tokens" not in fake_llm.chat.completions.calls[0]

    calls = await store.list_calls()
    assert len(calls) == 1
    assert calls[0]["channel"] == "wecom"
    assert calls[0]["usage"]["total_tokens"] == 150
    profile = await store.get_profile(calls[0]["id"])
    assert profile is not None
    assert profile["intended_model"] == "宝马3系"
    assert profile["budget"] == "30万"
    assert profile["lead_level"] == "very_high"


@pytest.mark.asyncio
async def test_generate_wecom_reply_uses_deepseek_no_max_tokens() -> None:
    fake_llm = _FakeOpenAIClient("您好，请问关注哪款宝马车型？")
    reply, usage = await generate_wecom_reply(
        _bmw_settings(),
        [{"role": "user", "content": "在吗"}],
        client=fake_llm,  # type: ignore[arg-type]
    )
    assert reply == "您好，请问关注哪款宝马车型？"
    assert usage is not None and usage.total_tokens == 150
    call_kwargs = fake_llm.chat.completions.calls[0]
    assert "max_tokens" not in call_kwargs
    assert "max_completion_tokens" not in call_kwargs
    assert call_kwargs["reasoning_effort"] == "low"


def test_wecom_routes_and_settings_secret_preservation(tmp_path: Path) -> None:
    app = create_app(RuntimeConfig(data_dir=tmp_path, frontend_dir=tmp_path / "missing"))
    with TestClient(app) as client:
        res = client.get("/api/settings")
        assert res.status_code == 200
        body = res.json()
        assert body["wecom"]["enabled"] is False
        assert body["wecom"]["reply_policy"] == "whitelist"
        assert body["wecom"]["api_token_set"] is False

        # 保存含 token 的 wecom 配置
        body["wecom"]["gateway_url"] = "http://127.0.0.1:8091"
        body["wecom"]["api_token"] = "secret-123"
        body["wecom"]["allowed_conversations"] = ["测试客户"]
        del body["wecom"]["api_token_set"]
        for stage in ("asr", "llm", "tts"):
            body[stage].pop("api_key_set", None)
        for prov in ("asterisk", "freeswitch", "aliyun", "tencent"):
            body["telephony"][prov] = {
                k: v for k, v in body["telephony"][prov].items() if not k.endswith("_set")
            }

        saved = client.put("/api/settings", json=body)
        assert saved.status_code == 200
        assert saved.json()["wecom"]["api_token_set"] is True
        assert "api_token" not in saved.json()["wecom"]

        # 不传 api_token 再次保存应保留原令牌
        body2 = saved.json()
        body2["wecom"].pop("api_token_set", None)
        body2["wecom"]["allowed_conversations"] = ["测试客户", "测试群"]
        for stage in ("asr", "llm", "tts"):
            body2[stage].pop("api_key_set", None)
        for prov in ("asterisk", "freeswitch", "aliyun", "tencent"):
            body2["telephony"][prov] = {
                k: v for k, v in body2["telephony"][prov].items() if not k.endswith("_set")
            }
        saved2 = client.put("/api/settings", json=body2)
        assert saved2.status_code == 200
        assert saved2.json()["wecom"]["api_token_set"] is True
        assert saved2.json()["wecom"]["allowed_conversations"] == ["测试客户", "测试群"]

        status_res = client.get("/api/wecom/status")
        assert status_res.status_code == 200
        assert status_res.json()["reply_policy"] == "whitelist"
