"""把工作台草稿写入销售配置。"""

from __future__ import annotations

from llmautotel.knowledge import Brochure, touch
from llmautotel.models import AppSettings
from llmautotel.sop import SopPublish, compile_sop

DEFAULT_GOAL = "按搭建工作台的流程完成外呼，了解购车需求并争取加微信或到店。"


def apply_publish(current: AppSettings, body: SopPublish) -> AppSettings:
    instructions, _ = compile_sop(body.sop)
    settings = current.model_copy(deep=True)
    settings.sop = body.sop
    settings.knowledge = touch(body.knowledge)
    settings.conversation = settings.conversation.model_copy(update={"mode": "sales"})
    sales = settings.sales.model_copy(deep=True)
    sales.instructions = instructions
    # 固定开场白已取消：开场白在拨号前按客户线索生成，不再随 SOP 发布写入。
    sales.opening = ""
    if body.goal.strip():
        sales.goal = body.goal.strip()
    elif not sales.goal.strip():
        sales.goal = DEFAULT_GOAL
    info = body.product_info.strip()
    if info:
        sales.product_info = info
    elif not sales.product_info.strip():
        excerpt = _brochure_excerpt(settings.knowledge.brochures)
        if excerpt:
            sales.product_info = excerpt
    settings.sales = sales
    return settings


def _brochure_excerpt(brochures: list[Brochure]) -> str:
    chunks: list[str] = []
    for brochure in brochures:
        text = brochure.text.strip()
        if not text:
            continue
        name = brochure.filename or "销售册"
        chunks.append(f"【{name}】\n{text[:1500]}")
    return "\n\n".join(chunks)[:4000]
