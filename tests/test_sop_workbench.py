import asyncio
import io
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from llmautotel.brochure import BrochureError, extract_brochure
from llmautotel.config import RuntimeConfig
from llmautotel.knowledge import Brochure, KnowledgeSettings, format_knowledge
from llmautotel.main import create_app
from llmautotel.models import AppSettings
from llmautotel.prompts import sales_system_prompt
from llmautotel.sop import SopError, SopPublish, SopWorkbench, compile_sop, dealer_sop_graph
from llmautotel.sop_publish import apply_publish
from llmautotel.store import Store


def _graph() -> dict:
    return {
        "nodes": [
            {
                "id": "start",
                "kind": "start",
                "title": "开场",
                "script": "您好，请问最近有购车计划吗？",
                "field": "purchase_plan",
                "outputs": [{"id": "next", "label": "下一步"}],
            },
            {
                "id": "branch",
                "kind": "branch",
                "title": "客户回应",
                "outputs": [
                    {"id": "yes", "label": "有意向"},
                    {"id": "no", "label": "拒绝"},
                ],
            },
            {
                "id": "ask",
                "kind": "speak",
                "title": "问车型",
                "script": "您想看哪款车？",
                "field": "intended_model",
                "outputs": [{"id": "next", "label": "下一步"}],
            },
            {
                "id": "stop",
                "kind": "end",
                "title": "结束",
                "script": "那不打扰您了，再见。",
                "outputs": [],
            },
            {
                "id": "lost",
                "kind": "speak",
                "title": "没连上",
                "script": "这段不该执行",
                "outputs": [],
            },
        ],
        "edges": [
            {"id": "e1", "source": "start", "source_port": "next", "target": "branch"},
            {"id": "e2", "source": "branch", "source_port": "yes", "target": "ask"},
            {"id": "e3", "source": "branch", "source_port": "no", "target": "stop"},
        ],
    }


def test_dealer_sop_graph_covers_original_flow() -> None:
    graph = dealer_sop_graph()
    text, opening = compile_sop(graph)
    assert "有购车计划吗" in opening
    assert "七要素" in text
    assert "反问来电原因" in text
    assert "弱拒绝挽回" in text
    assert "问预算" in text
    assert "问意向车型" in text
    assert "客户还价" in text
    assert "问旧车置换" in text
    assert "问全款或贷款" in text
    assert "问所在区域" in text
    assert "问能否加微信" in text
    assert "收尾话术" in text
    assert "不得编造留资" in text
    titles = {node.title for node in graph.nodes}
    assert {"开场问购车计划", "介绍已有车型", "礼貌结束"} <= titles


def test_empty_settings_load_injects_dealer_sop(tmp_path: Path) -> None:
    store = Store(tmp_path)

    async def roundtrip() -> None:
        empty = AppSettings.model_validate({"sales": {"goal": "只改目标"}})
        empty.sop = SopWorkbench()
        await store.save_settings(empty)
        loaded = await Store(tmp_path).get_settings()
        assert loaded.sop.nodes
        assert any(node.id == "start" for node in loaded.sop.nodes)
        assert loaded.sales.goal == "只改目标"

    asyncio.run(roundtrip())


def test_compile_follows_edges_and_names_orphans() -> None:
    text, opening = compile_sop(SopWorkbench.model_validate(_graph()))
    assert opening == "您好，请问最近有购车计划吗？"
    assert text.index("#1 开场") < text.index("#2 客户回应") < text.index("#3 问车型")
    assert "#4 结束" in text
    assert "本步要确认：购车计划" in text
    assert "若「有意向」，进入 #3 问车型" in text
    assert "若「拒绝」，进入 #4 结束" in text
    assert "没连上" in text
    assert "这段不该执行" not in text.split("未从开场连出来的节点")[0]


def test_cycle_is_reported_once() -> None:
    graph = SopWorkbench.model_validate(
        {
            "nodes": [
                {
                    "id": "start",
                    "kind": "start",
                    "title": "开场",
                    "script": "您好",
                    "outputs": [{"id": "next", "label": "下一步"}],
                },
                {
                    "id": "plan",
                    "kind": "speak",
                    "title": "再确认",
                    "script": "还有计划吗？",
                    "outputs": [{"id": "next", "label": "回到开场"}],
                },
            ],
            "edges": [
                {"id": "e1", "source": "start", "source_port": "next", "target": "plan"},
                {"id": "e2", "source": "plan", "source_port": "next", "target": "start"},
            ],
        }
    )
    text, _opening = compile_sop(graph)
    assert sum(line.startswith("#1 ") for line in text.splitlines()) == 1
    assert "进入 #1 开场" in text


def test_compile_rejects_broken_graphs() -> None:
    missing = _graph()
    missing["nodes"] = [node for node in missing["nodes"] if node["kind"] != "start"]
    try:
        compile_sop(SopWorkbench.model_validate(missing))
    except SopError as exc:
        assert "开场" in str(exc)
    else:
        raise AssertionError("缺少开场节点时应失败")

    loop = _graph()
    loop["edges"].append({"id": "self", "source": "ask", "source_port": "next", "target": "ask"})
    try:
        compile_sop(SopWorkbench.model_validate(loop))
    except SopError as exc:
        assert "自己" in str(exc)
    else:
        raise AssertionError("自连接应失败")


def test_publish_clears_fixed_opening_and_writes_brochure_excerpt() -> None:
    knowledge = KnowledgeSettings(
        brochures=[Brochure(id="b1", filename="销售册.txt", text="亚洲龙现金优惠两万元")]
    )
    current = AppSettings()
    current.sales.opening = "旧的固定开场白"
    updated = apply_publish(
        current,
        SopPublish(sop=SopWorkbench.model_validate(_graph()), knowledge=knowledge, goal=""),
    )
    assert updated.conversation.mode == "sales"
    # 固定开场白已取消：发布 SOP 不再写入开场白（开场白在拨号前按线索生成）。
    assert updated.sales.opening == ""
    assert "问车型" in updated.sales.instructions
    assert updated.sales.goal.startswith("按搭建工作台")
    assert "亚洲龙现金优惠" in updated.sales.product_info
    assert "【经销商 SOP" in sales_system_prompt(updated)
    assert "参考话术：您想看哪款车？" in sales_system_prompt(updated)


def test_extract_text_docx_and_pdf() -> None:
    assert extract_brochure("册子.txt", "亚洲龙现车充足".encode()) == "亚洲龙现车充足"
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>置换补贴见销售册</w:t></w:r></w:p></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        package.writestr("word/document.xml", document)
    assert extract_brochure("手册.docx", buffer.getvalue()) == "置换补贴见销售册"
    pdf = "%PDF-1.4\n(亚洲龙到店礼) \n".encode()
    assert "亚洲龙" in extract_brochure("手册.pdf", pdf)
    try:
        extract_brochure("图.png", b"not-a-brochure")
    except BrochureError as exc:
        assert "txt" in str(exc)
    else:
        raise AssertionError("不支持的格式应失败")


def test_brochure_appears_in_knowledge_prompt() -> None:
    text = format_knowledge(
        KnowledgeSettings(brochures=[Brochure(id="b1", filename="活动.md", text="免息 12 期")])
    )
    assert "【产品销售册】" in text
    assert "免息 12 期" in text


def test_upload_publish_and_preserve_graph(tmp_path: Path) -> None:
    runtime = RuntimeConfig(data_dir=tmp_path)
    with TestClient(create_app(runtime)) as client:
        uploaded = client.post(
            "/api/knowledge/brochures",
            files={"file": ("活动.txt", "导航关键词是三元桥丰田".encode(), "text/plain")},
        )
        assert uploaded.status_code == 200
        brochure = uploaded.json()["knowledge"]["brochures"][0]
        assert "三元桥丰田" in brochure["text"]
        published = client.post(
            "/api/sop/publish",
            json={
                "sop": _graph(),
                "knowledge": uploaded.json()["knowledge"],
                "goal": "争取到店",
                "product_info": "以销售册为准",
            },
        )
        assert published.status_code == 200
        body = published.json()
        assert body["conversation"]["mode"] == "sales"
        assert body["sales"]["goal"] == "争取到店"
        assert body["sales"]["product_info"] == "以销售册为准"
        assert body["sales"]["opening"] == ""
        assert body["sop"]["nodes"][0]["id"] == "start"
        preview = client.post("/api/sop/preview", json=_graph())
        assert preview.status_code == 200
        assert preview.json()["instructions"] == body["sales"]["instructions"]
        removed = client.delete(f"/api/knowledge/brochures/{brochure['id']}")
        assert removed.status_code == 200
        assert removed.json()["knowledge"]["brochures"] == []
        assert removed.json()["sop"]["nodes"][0]["id"] == "start"

    saved = asyncio.run(_save_goal_only(Store(tmp_path)))
    assert saved.sales.goal == "只改目标"
    assert saved.sop.nodes[0].id == "start"
    assert saved.sales.instructions == ""


async def _save_goal_only(store: Store) -> AppSettings:
    incoming = AppSettings.model_validate({"sales": {"goal": "只改目标"}})
    return await store.save_settings(incoming)
