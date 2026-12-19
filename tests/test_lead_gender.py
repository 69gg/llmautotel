"""外呼线索导入、线索开场白与语音性别检测。"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from llmautotel.config import RuntimeConfig
from llmautotel.gender import GenderResult, GenderServiceClient, GenderTap
from llmautotel.knowledge import Offer
from llmautotel.lead import LeadInfo, fallback_opening, format_lead_block, normalize_phone
from llmautotel.main import create_app
from llmautotel.models import AppSettings
from llmautotel.prompts import sales_system_prompt
from llmautotel.sessions import SessionManager
from llmautotel.store import Store


def lead(**overrides: str) -> LeadInfo:
    data = {
        "classification": "战败线索2",
        "phone": "13800000001",
        "source": "垂媒（汽车之家等）",
        "intended_model": "宝马5系",
        "customer_info": "王先生",
        "budget": "50万",
        "last_contact": "11.23",
    }
    data.update(overrides)
    return LeadInfo.model_validate(data)


def test_lead_accepts_chinese_columns_and_normalizes_phone() -> None:
    parsed = LeadInfo.model_validate(
        {
            "线索分类": "毛线索1",
            "手机号码": "138-0000-0002",
            "线索来源": "直播",
            "意向车型": "宝马3系",
            "客户信息": "王先生",
            "购车预算": "50万",
            "上次联系": "11.20",
        }
    )
    assert parsed.classification == "毛线索1"
    assert parsed.phone == "13800000002"
    assert parsed.intended_model == "宝马3系"
    assert normalize_phone("+86 138 0000 0001") == "13800000001"
    assert parsed.has_content()


def test_lead_block_and_prompt_include_lead() -> None:
    block = format_lead_block(lead())
    assert "王先生" in block and "宝马5系" in block and "11.23" in block
    settings = AppSettings()
    settings.conversation.mode = "sales"
    settings.sales.goal = "了解购车需求"
    settings.sales.product_info = "门店资料"
    settings.lead = lead()
    prompt = sales_system_prompt(settings)
    assert "【本次外呼线索】" in prompt
    assert "王先生" in prompt and "宝马5系" in prompt and "50万" in prompt
    assert "【会话恢复规则】" in prompt


def test_fallback_opening_uses_lead_facts_only() -> None:
    settings = AppSettings()
    settings.knowledge.store.dealer_name = "三元桥丰田店"
    settings.knowledge.store.brand = "丰田"
    opening = fallback_opening(settings, lead(intended_model="宝马5系", last_contact="11.23"))
    assert "王先生" in opening
    assert "三元桥丰田店" in opening
    assert "宝马5系" in opening
    assert "之前联系过" in opening


async def test_generate_opening_without_llm_returns_empty() -> None:
    from llmautotel.lead import generate_opening

    assert await generate_opening(AppSettings(), lead()) == ""


@pytest.mark.parametrize("snapshot", [date(2000, 1, 1), None])
async def test_opening_and_fallback_use_only_active_promotions(
    monkeypatch: pytest.MonkeyPatch, snapshot: date | None
) -> None:
    from llmautotel.lead import generate_opening

    settings = AppSettings.model_validate(
        {"llm": {"base_url": "https://model.example", "model": "fixture", "api_key": "test"}}
    )
    settings._knowledge_date = snapshot
    day = snapshot or date.today()
    settings.knowledge.promotions = [
        Offer(name="已过期", valid_to=(day - timedelta(days=1)).isoformat()),
        Offer(name="未开始", valid_from=(day + timedelta(days=1)).isoformat()),
        Offer(name="日期有误", valid_to="invalid"),
        Offer(name="无效日期", valid_from="invalid"),
        Offer(name="当日专享", valid_from=day.isoformat(), valid_to=day.isoformat()),
    ]
    post = AsyncMock(side_effect=httpx.ConnectError("offline"))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert await generate_opening(settings, lead()) == ""
    prompt = post.await_args.kwargs["json"]["messages"][-1]["content"]
    for text in (prompt, fallback_opening(settings, lead())):
        assert "当日专享" in text
        assert all(offer.name not in text for offer in settings.knowledge.promotions[:-1])


async def test_store_leads_roundtrip(tmp_path: Path) -> None:
    store = Store(tmp_path)
    assert await store.import_leads([lead(), lead(phone="13800000003", customer_info="")]) == 2
    assert await store.get_lead("138 0000 0001") == lead()
    assert len(await store.list_leads()) == 2
    assert await store.delete_lead("13800000003") is True
    assert await store.get_lead("13800000003") is None
    assert await store.import_leads([LeadInfo()]) == 0


def test_leads_api_import_list_delete(tmp_path: Path) -> None:
    with TestClient(create_app(RuntimeConfig(data_dir=tmp_path))) as client:
        response = client.post(
            "/api/leads/import",
            json={
                "leads": [
                    {
                        "线索分类": "战败线索3",
                        "手机号码": "13800000004",
                        "意向车型": "宝马M系",
                        "客户信息": "刘先生",
                        "购车预算": "50万",
                        "上次联系": "11.25",
                    }
                ]
            },
        )
        assert response.status_code == 200 and response.json()["imported"] == 1
        listed = client.get("/api/leads").json()
        assert listed[0]["phone"] == "13800000004"
        assert listed[0]["customer_info"] == "刘先生"
        assert client.delete("/api/leads/13800000004").json()["deleted"] is True
        assert client.get("/api/leads").json() == []


async def test_with_lead_generates_opening_and_attaches_lead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path)
    manager = SessionManager(store)

    async def fake_opening(settings: AppSettings, value: LeadInfo) -> str:
        assert value.phone == "13800000001"
        return "王先生您好，之前联系过您，想问问宝马5系还考虑吗？"

    monkeypatch.setattr("llmautotel.sessions.generate_opening", fake_opening)
    settings = AppSettings()
    settings.conversation.mode = "sales"
    settings.sales.goal = "了解购车需求"
    settings.sales.product_info = "门店资料"
    settings.sales.opening = "固定开场"
    updated = await manager._with_lead(settings, lead())
    assert updated.sales.opening.startswith("王先生您好")
    assert updated.sales.opening != "固定开场"
    assert updated.lead is not None and updated.lead.intended_model == "宝马5系"
    assert settings.sales.opening == "固定开场"  # 原设置不被修改


def test_lead_placeholder_slashes_become_empty() -> None:
    parsed = LeadInfo.model_validate(
        {
            "线索分类": "毛线索1",
            "手机号码": "13800000002",
            "线索来源": "/",
            "意向车型": "/",
            "客户信息": "/",
            "购车预算": "/",
            "上次联系": "/",
        }
    )
    assert parsed.source == parsed.intended_model == parsed.customer_info == ""
    assert parsed.budget == "" and parsed.last_contact == ""
    assert parsed.classification == "毛线索1"


async def test_store_random_lead(tmp_path: Path) -> None:
    store = Store(tmp_path)
    assert await store.random_lead() is None
    await store.import_leads([lead(), lead(phone="13800000003", customer_info="王先生")])
    picked = await store.random_lead()
    assert picked is not None and picked.phone in {"13800000001", "13800000003"}


async def test_with_lead_none_generates_generic_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path)
    manager = SessionManager(store)

    async def fake_opening(settings: AppSettings, value: LeadInfo) -> str:
        assert value.has_content() is False
        return "您好，我是晨宝金港店的销售顾问，现在有全系金融贴息，想问问您近期还有购车计划吗？"

    monkeypatch.setattr("llmautotel.sessions.generate_opening", fake_opening)
    settings = AppSettings()
    settings.conversation.mode = "sales"
    settings.sales.opening = "旧的固定开场白"
    updated = await manager._with_lead(settings, None)
    assert updated.sales.opening.startswith("您好，我是晨宝金港店")
    assert updated.lead is None
    assert settings.sales.opening == "旧的固定开场白"


def test_gender_note_for_male_and_female() -> None:
    from llmautotel.gender import gender_note

    assert "女士" in gender_note("female")
    assert "先生" in gender_note("male")
    assert gender_note("") == ""


def test_gender_service_client_parses_response() -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = json.dumps({"gender": "female", "confidence": 0.91}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = GenderServiceClient(f"http://127.0.0.1:{server.server_port}")
        result = asyncio.run(client.classify(b"\x00" * 6400))
        assert result == GenderResult("female", 0.91)
    finally:
        server.shutdown()
        server.server_close()


async def test_gender_tap_collects_speech_and_emits_once() -> None:
    class FakeClient:
        def __init__(self) -> None:
            self.calls = 0

        async def classify(self, pcm: bytes) -> GenderResult:
            self.calls += 1
            assert len(pcm) >= 32000
            return GenderResult("male", 0.95)

    settings = AppSettings()
    settings.voice.gender_detection_enabled = True
    settings.voice.gender_sample_seconds = 1.0
    settings.voice.gender_min_confidence = 0.6
    results: list[GenderResult] = []

    async def on_result(result: GenderResult) -> None:
        results.append(result)

    tap = GenderTap(settings.voice, on_result, client=FakeClient())
    loud = b"\x10\x20" * 320  # 640 字节，有能量
    from pipecat.frames.frames import InputAudioRawFrame
    from pipecat.processors.frame_processor import FrameDirection

    for _ in range(60):
        await tap.process_frame(InputAudioRawFrame(loud, 16000, 1), FrameDirection.DOWNSTREAM)
        if tap._task is not None:
            break
    task = tap._task
    assert task is not None
    await task
    assert tap.client.calls == 1
    assert results and results[0].gender == "male"
