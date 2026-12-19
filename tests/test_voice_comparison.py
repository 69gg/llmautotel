"""浏览器双链路对照。只在临时数据库预约通话，不建立媒体或模型连接。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_incoming_sessions import IncomingRuntime, incoming_settings
from test_telephony_sessions import FakePhone, phone_settings

from llmautotel.config import RuntimeConfig
from llmautotel.knowledge import Brochure, ModelInfo, Offer
from llmautotel.lead import LeadInfo
from llmautotel.main import create_app
from llmautotel.models import AppSettings, CallRecord, ComparisonPipeline, ConversationMode
from llmautotel.sessions import SessionManager
from llmautotel.store import Store
from llmautotel.telephony.incoming import IncomingCall
from llmautotel.telephony.service import IncomingService
from llmautotel.voice import realtime_prompt


@pytest.fixture
def gpu_config(tmp_path: Path) -> dict[str, str]:
    template = json.loads(Path("experiments/openi_latency/settings.service.json").read_text())
    config = {
        "base_url": "https://gpu.example/v1",
        "api_key": "gpu-secret",
        **{
            k: template[k] for k in ("asr_model", "llm_model", "service_tts_model", "service_voice")
        },
    }
    path = tmp_path / "openi.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    return config


@pytest.fixture
def opening(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    generate = AsyncMock(return_value="您好，我是门店顾问，现在方便聊两句吗？")
    monkeypatch.setattr("llmautotel.sessions.generate_opening", generate)
    return generate


def settings() -> AppSettings:
    return AppSettings.model_validate(
        {
            "voice": {
                "pipeline": "seed_realtime",
                "playback_speed": 1.15,
                "ambient_noise_level": 0.025,
                "gender_min_confidence": 0.82,
                "vad_stop_seconds": 0.45,
            },
            "conversation": {"mode": "sales"},
            "sales": {"goal": "预约试驾", "product_info": "到店试驾", "instructions": "先确认车型"},
            "consultation": {"product_info": "每日营业", "instructions": "只答疑"},
            "asr": {"base_url": "https://previous.example/v1", "model": "previous-asr"},
            "llm": {
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "api_key": "text-secret",
            },
            "tts": {
                "base_url": "https://previous.example/v1",
                "model": "previous-tts",
                "voice": "previous-voice",
            },
        }
    )


def start(client: TestClient, **options: Any) -> dict[str, Any]:
    response = client.post("/api/calls", json=options) if options else client.post("/api/calls")
    assert response.status_code == 201, response.text
    assert "gpu-secret" not in response.text and "text-secret" not in response.text
    return response.json()["call"]


@pytest.mark.parametrize("mode", ["sales", "consultation"])
@pytest.mark.parametrize("first,second", [("seed_realtime", "gpu"), ("gpu", "seed_realtime")])
def test_replay_preserves_business_snapshot_after_global_edits(
    tmp_path: Path,
    gpu_config: dict[str, str],
    opening: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: ConversationMode,
    first: ComparisonPipeline,
    second: ComparisonPipeline,
) -> None:
    original = settings()
    original.conversation.mode = mode
    original.knowledge.store.dealer_name = "西区门店"
    original.knowledge.models = [ModelInfo(name="晴空", guide_price="十八万")]
    original.knowledge.brochures = [Brochure(filename="春季手册", text="全系配备座椅加热")]
    original.sop.nodes[0].script = "礼貌确认来意"
    lead = LeadInfo(customer_info="李女士", intended_model="晴空", budget="二十万")
    choose = AsyncMock(return_value=lead)
    monkeypatch.setattr(Store, "random_lead", choose)
    with TestClient(create_app(RuntimeConfig(data_dir=tmp_path))) as client:
        client.headers["X-Auth-User"] = "tester"
        assert client.put("/api/settings", json=original.private()).status_code == 200
        baseline = start(client, pipeline=first)
        source = baseline["settings"]
        assert source["voice"]["pipeline"] == first
        assert source["lead"] == lead.model_dump()
        assert source[mode]["opening"] == opening.return_value
        initial_prompt = realtime_prompt(client.app.state.sessions._active.settings)
        assert client.post(f"/api/calls/{baseline['id']}/end").status_code == 200

        edited = settings()
        edited.conversation.mode = "consultation" if mode == "sales" else "sales"
        edited.sales.instructions = "另一个流程"
        edited.consultation.product_info = "改为工作日营业"
        edited.voice.playback_speed = 0.95
        edited.voice.ambient_noise_level = 0
        edited.voice.gender_min_confidence = 0.78
        edited.voice.vad_stop_seconds = 0.15
        saved = client.put("/api/settings", json=edited.private()).json()
        replay = start(client, pipeline=second, compare_with=baseline["id"])
        assert replay["id"] != baseline["id"]
        assert replay["compare_with"] == baseline["id"]
        assert replay["knowledge_date"] == baseline["knowledge_date"]
        for group in ("conversation", "consultation", "sales", "knowledge", "sop", "lead"):
            assert replay["settings"][group] == source[group]
        assert replay["settings"]["voice"] == {**source["voice"], "pipeline": second}
        assert realtime_prompt(client.app.state.sessions._active.settings) == initial_prompt
        assert client.get("/api/settings").json() == saved
        choose.assert_awaited_once()
        opening.assert_awaited_once()
        assert opening.await_args.args[0].llm.model == original.llm.model

        assert client.post(f"/api/calls/{replay['id']}/end").status_code == 200
        record = client.get(f"/api/calls/{replay['id']}")
        assert record.json()["compare_with"] == baseline["id"]
        history = client.get("/api/calls")
        summaries = {row["id"]: row for row in history.json()}
        assert summaries[baseline["id"]]["pipeline"] == first
        assert summaries[baseline["id"]]["can_compare"]
        assert summaries[replay["id"]]["pipeline"] == second
        assert summaries[replay["id"]]["compare_with"] == baseline["id"]
        with sqlite3.connect(tmp_path / "app.sqlite3") as connection:
            stored = [row[0] for row in connection.execute("SELECT body FROM calls")]
        for text in (record.text, history.text, *stored):
            assert gpu_config["api_key"] not in text and "text-secret" not in text


def test_global_gpu_default_and_one_call_override_have_separate_slots_and_credentials(
    tmp_path: Path, gpu_config: dict[str, str], opening: AsyncMock
) -> None:
    default = settings()
    default.voice.pipeline = "gpu"
    with TestClient(create_app(RuntimeConfig(data_dir=tmp_path))) as client:
        saved = client.put("/api/settings", json=default.private())
        assert saved.status_code == 200
        assert "gpu-secret" not in saved.text and "text-secret" not in saved.text
        call = start(client)
        gpu = client.app.state.sessions._active.settings
        assert gpu.voice.pipeline == "gpu"
        assert gpu.llm.api_key.get_secret_value() == gpu_config["api_key"]
        assert gpu.llm.base_url == gpu_config["base_url"]
        assert gpu.asr.model == gpu_config["asr_model"]
        assert gpu.llm.model == gpu_config["llm_model"]
        assert gpu.tts.model == gpu_config["service_tts_model"]
        assert gpu.tts.voice == gpu_config["service_voice"]
        assert opening.await_args.args[0].llm.model == default.llm.model
        assert client.post("/api/calls", json={"pipeline": "gpu"}).status_code == 409
        seed = start(client, pipeline="seed_realtime")
        assert seed["settings"]["voice"]["pipeline"] == "seed_realtime"
        assert seed["settings"]["llm"]["model"] == default.llm.model
        assert client.get("/api/settings").json() == saved.json()
        assert client.post(f"/api/calls/{call['id']}/end").status_code == 200
        assert start(client)["settings"]["voice"]["pipeline"] == "gpu"


def test_comparison_reuses_original_offer_validity_date(
    tmp_path: Path, gpu_config: dict[str, str], opening: AsyncMock
) -> None:
    original = settings()
    original.sales.opening = "您好，欢迎咨询本月活动。"
    original.voice.gender_service_url = "https://old-classifier.example"
    original.knowledge.promotions = [
        Offer(name="原有优惠", valid_to="2000-01-01"),
        Offer(name="后续优惠", valid_from="2000-01-02"),
    ]
    record = CallRecord(
        id="previous-browser-call",
        account="tester",
        started_at="2000-01-01T13:00:00+00:00",
        ended_at="2000-01-01T13:01:00+00:00",
        status="ended",
        knowledge_date=date(2000, 1, 1),
        settings=original.public(),
    )
    asyncio.run(Store(tmp_path).save_call(record))
    with TestClient(create_app(RuntimeConfig(data_dir=tmp_path))) as client:
        client.headers["X-Auth-User"] = "tester"
        assert client.put("/api/settings", json=settings().private()).status_code == 200
        replay = start(client, compare_with=record.id)
        assert replay["settings"]["voice"]["pipeline"] == "gpu"
        assert (
            replay["settings"]["voice"]["gender_service_url"] == settings().voice.gender_service_url
        )
        assert replay["knowledge_date"] == "2000-01-01"
        prompt = realtime_prompt(client.app.state.sessions._active.settings)
        assert "原有优惠" in prompt and "后续优惠" not in prompt
        opening.assert_not_awaited()


def test_old_single_endpoint_still_works_without_separate_gpu_profile(
    tmp_path: Path, opening: AsyncMock
) -> None:
    old = settings()
    old.voice.pipeline = "gpu"
    old.llm.base_url = old.asr.base_url
    old.llm.model = "previous-llm"
    with TestClient(create_app(RuntimeConfig(data_dir=tmp_path))) as client:
        assert client.put("/api/settings", json=old.private()).status_code == 200
        result = start(client)
        assert result["settings"]["llm"]["base_url"] == old.llm.base_url
        assert result["settings"]["llm"]["model"] == old.llm.model
        assert result["settings"]["voice"]["pipeline"] == "gpu"


def test_missing_gpu_override_rejects_mixed_endpoints_without_affecting_seed(
    tmp_path: Path, opening: AsyncMock
) -> None:
    with TestClient(create_app(RuntimeConfig(data_dir=tmp_path))) as client:
        assert client.put("/api/settings", json=settings().private()).status_code == 200
        failed = client.post("/api/calls", json={"pipeline": "gpu"})
        assert failed.status_code == 422
        assert "text-secret" not in failed.text
        assert client.get("/api/calls").json() == []
        opening.assert_not_awaited()
        assert start(client)["settings"]["voice"]["pipeline"] == "seed_realtime"


@pytest.mark.parametrize("truncated", [True, False], ids=["broken-json", "bad-url"])
def test_invalid_gpu_profile_does_not_leak_its_contents_or_redirect_to_old_endpoint(
    tmp_path: Path, gpu_config: dict[str, str], opening: AsyncMock, truncated: bool
) -> None:
    broken = (
        json.dumps(gpu_config)[:-1]
        if truncated
        else json.dumps({**gpu_config, "base_url": "https://gpu.example/v1?key=gpu-secret"})
    )
    (tmp_path / "openi.json").write_text(broken)
    old = settings()
    old.llm.base_url = old.asr.base_url
    with TestClient(create_app(RuntimeConfig(data_dir=tmp_path))) as client:
        assert client.put("/api/settings", json=old.private()).status_code == 200
        failed = client.post("/api/calls", json={"pipeline": "gpu"})
        assert failed.status_code == 422
        assert "gpu-secret" not in failed.text and "text-secret" not in failed.text
        opening.assert_not_awaited()
        assert start(client)["settings"]["voice"]["pipeline"] == "seed_realtime"


def test_comparison_checks_account_call_state_and_conflicting_lead(
    tmp_path: Path, gpu_config: dict[str, str], opening: AsyncMock
) -> None:
    with TestClient(create_app(RuntimeConfig(data_dir=tmp_path))) as client:
        client.headers["X-Auth-User"] = "tester"
        assert client.put("/api/settings", json=settings().private()).status_code == 200
        call = start(client, lead={"customer_info": "李女士"})
        body = {"pipeline": "gpu", "compare_with": call["id"]}
        assert client.post("/api/calls", json=body).status_code == 409
        assert not client.get("/api/calls").json()[0]["can_compare"]
        assert client.post(f"/api/calls/{call['id']}/end").status_code == 200
        other = client.post("/api/calls", json=body, headers={"X-Auth-User": "other"})
        assert other.status_code == 404
        conflict = client.post("/api/calls", json={**body, "lead": {"customer_info": "新线索"}})
        assert conflict.status_code == 422
        assert client.get("/api/calls/active/list").json() == []
        assert len(client.get("/api/calls").json()) == 1
        opening.assert_awaited_once()


async def test_old_history_without_lead_is_not_a_comparison_source(tmp_path: Path) -> None:
    store = Store(tmp_path)
    old = settings().public()
    del old["lead"]
    record = CallRecord(
        id="old",
        started_at="2026-01-01T12:00:00Z",
        ended_at="2026-01-01T12:05:00Z",
        account="tester",
        status="ended",
        settings=old,
    )
    await store.save_call(record)
    (summary,) = await store.list_calls()
    assert summary["pipeline"] == "seed_realtime" and not summary["can_compare"]
    with pytest.raises(HTTPException) as error:
        await SessionManager(store).start(account="tester", compare_with=record.id)
    assert error.value.status_code == 422


async def test_native_calls_share_gpu_slot_and_keep_business_llm(
    tmp_path: Path, gpu_config: dict[str, str], opening: AsyncMock
) -> None:
    store = Store(tmp_path)
    manager = SessionManager(
        store,
        phone_factory=lambda p, n, c, s, cb: FakePhone(s, cb),
        incoming_factory=lambda i, c, s, cb: IncomingRuntime(cb),
    )
    outgoing = phone_settings()
    outgoing.voice.pipeline = "gpu"
    await store.save_settings(outgoing)
    try:
        result = await manager.start_phone("asterisk", "13800000000")
        assert result["call"]["settings"]["llm"]["model"] == gpu_config["llm_model"]
        assert opening.await_args.args[0].llm.model == outgoing.llm.model
        await manager.end(result["call"]["id"])
        inbound = incoming_settings()
        inbound.voice.pipeline = "gpu"
        inbound.asr.base_url = ""
        await store.save_settings(inbound)
        status = await IncomingService(store, manager).status()
        assert next(p for p in status if p["provider"] == "asterisk")["state"] != "incomplete"
        call = IncomingCall("asterisk", "test", "13800000000", "01012345678")
        record = await manager.accept_incoming(call)
        assert record.settings["llm"]["model"] == gpu_config["llm_model"]
        assert (await manager.accept_incoming(call)).id == record.id
        assert (await store.get_settings()).llm == inbound.llm
        with pytest.raises(HTTPException) as error:
            await manager.start(pipeline="gpu")
        assert error.value.status_code == 409
        assert (await manager.start(pipeline="seed_realtime"))["call"]["channel"] == "browser"
    finally:
        await manager.close()


def test_seed_primary_handoff_preserves_login_and_blocks_old_relay(
    tmp_path: Path, gpu_config: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    socket = AsyncMock()
    socket.recv.side_effect = [json.dumps({"type": "ticket", "ticket": "one-time"}), "{}"]
    monkeypatch.setattr("llmautotel.openi_page.connect", AsyncMock(return_value=socket))
    with TestClient(create_app(RuntimeConfig(data_dir=tmp_path, seed_primary=True))) as client:
        client.headers["X-Auth-User"] = "tester"
        assert client.get("/api/me").json() == {"username": "tester", "site": "seed"}
        config = settings()
        assert client.put("/api/settings", json=config.private()).status_code == 200
        config.voice.pipeline = "gpu"
        assert client.put("/api/settings", json=config.private()).status_code == 422
        assert client.post("/api/calls", json={"pipeline": "gpu"}).status_code == 409
        reply = client.get("/api/openi/launch", follow_redirects=False)
        assert reply.status_code == 303
        assert reply.headers["location"] == "https://gpu.example/ui/#one-time"
        assert client.get("/api/calls").json() == []
