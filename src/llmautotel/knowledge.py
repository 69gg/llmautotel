"""经销商业务知识库：门店、车型、促销、金融政策。

所有面向客户的事实都必须来自这里；提示词只引用有效期内且配置完整的条目，
过期或缺失的数据由模型明确表示需要核实，而不是编造。
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field


class KnowledgeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StoreInfo(KnowledgeModel):
    dealer_name: str = ""
    brand: str = ""
    store_name: str = ""
    address: str = ""
    phone: str = ""
    hours: str = ""
    navigation_keyword: str = ""
    location_note: str = ""


class Offer(KnowledgeModel):
    """优惠/补贴政策，含有效期与适用条件。"""

    name: str = ""
    models: list[str] = Field(default_factory=list)
    amount: str = ""
    conditions: str = ""
    valid_from: str = ""
    valid_to: str = ""
    source: str = ""
    updated_at: str = ""

    def active_on(self, day: date) -> bool:
        try:
            start = date.fromisoformat(self.valid_from) if self.valid_from else None
            end = date.fromisoformat(self.valid_to) if self.valid_to else None
        except ValueError:
            # 日期格式错误按不可用处理，避免把不确定的政策告诉客户。
            return False
        if start is not None and day < start:
            return False
        if end is not None and day > end:
            return False
        return True


class ModelInfo(KnowledgeModel):
    name: str = ""
    trims: list[str] = Field(default_factory=list)
    guide_price: str = ""
    store_price: str = ""
    stock: str = ""
    offers: list[Offer] = Field(default_factory=list)


class FinancePolicy(KnowledgeModel):
    name: str = ""
    models: list[str] = Field(default_factory=list)
    interest_free_months: int | None = None
    down_payment: str = ""
    terms: str = ""
    fee: str = ""
    conditions: str = ""
    valid_from: str = ""
    valid_to: str = ""
    source: str = ""
    updated_at: str = ""

    def active_on(self, day: date) -> bool:
        try:
            start = date.fromisoformat(self.valid_from) if self.valid_from else None
            end = date.fromisoformat(self.valid_to) if self.valid_to else None
        except ValueError:
            return False
        if start is not None and day < start:
            return False
        if end is not None and day > end:
            return False
        return True


class Brochure(KnowledgeModel):
    """上传的产品销售册。只保留提取出的文字，不保存原文件。"""

    id: str = Field(default="", max_length=40)
    filename: str = Field(default="", max_length=180)
    text: str = Field(default="", max_length=100_000)
    uploaded_at: str = Field(default="", max_length=40)


class KnowledgeSettings(KnowledgeModel):
    store: StoreInfo = Field(default_factory=StoreInfo)
    models: list[ModelInfo] = Field(default_factory=list)
    promotions: list[Offer] = Field(default_factory=list)
    finance: list[FinancePolicy] = Field(default_factory=list)
    brochures: list[Brochure] = Field(default_factory=list, max_length=12)
    updated_at: str = ""


def _offer_line(offer: Offer) -> str:
    parts = [offer.name or "未命名政策"]
    if offer.models:
        parts.append("适用车型：" + "、".join(offer.models))
    if offer.amount:
        parts.append("内容：" + offer.amount)
    if offer.conditions:
        parts.append("条件：" + offer.conditions)
    validity = []
    if offer.valid_from:
        validity.append(f"自 {offer.valid_from}")
    if offer.valid_to:
        validity.append(f"至 {offer.valid_to}")
    if validity:
        parts.append("有效期：" + " ".join(validity))
    if offer.source:
        parts.append("来源：" + offer.source)
    return "；".join(parts)


def format_knowledge(
    knowledge: KnowledgeSettings | None, *, today: date | None = None, include_stock: bool = True
) -> str:
    """把知识库格式化为提示词片段；过期政策不进入。"""
    day = today or date.today()
    if knowledge is None:
        return "（未配置业务知识库；不得编造门店、车型、价格、优惠和金融政策。）"
    lines: list[str] = []
    store = knowledge.store
    store_fields = [
        ("经销商", store.dealer_name),
        ("品牌", store.brand),
        ("门店", store.store_name),
        ("地址", store.address),
        ("电话", store.phone),
        ("营业时间", store.hours),
        ("导航关键词", store.navigation_keyword),
        ("位置说明", store.location_note),
    ]
    store_lines = [f"{label}：{value}" for label, value in store_fields if value.strip()]
    if store_lines:
        lines.append("【门店信息】")
        lines.extend("- " + line for line in store_lines)

    active_models = [model for model in knowledge.models if model.name.strip()]
    if active_models:
        lines.append("【在售车型】")
        for model in active_models:
            parts = [model.name]
            if model.trims:
                parts.append("配置：" + "、".join(model.trims))
            if model.guide_price:
                parts.append("指导价：" + model.guide_price)
            if model.store_price:
                parts.append("门店价：" + model.store_price)
            if include_stock and model.stock:
                parts.append("现车：" + model.stock)
            lines.append("- " + "；".join(parts))
            for offer in model.offers:
                if offer.active_on(day):
                    lines.append("  · " + _offer_line(offer))

    active_promos = [offer for offer in knowledge.promotions if offer.active_on(day)]
    if active_promos:
        lines.append("【促销与补贴（仅列有效期内）】")
        lines.extend("- " + _offer_line(offer) for offer in active_promos)

    active_finance = [policy for policy in knowledge.finance if policy.active_on(day)]
    if active_finance:
        lines.append("【金融政策（仅列有效期内）】")
        for policy in active_finance:
            parts = [policy.name or "未命名金融政策"]
            if policy.models:
                parts.append("适用车型：" + "、".join(policy.models))
            if policy.interest_free_months:
                parts.append(f"免息期：{policy.interest_free_months} 个月")
            if policy.down_payment:
                parts.append("首付：" + policy.down_payment)
            if policy.terms:
                parts.append("期限：" + policy.terms)
            if policy.fee:
                parts.append("服务费：" + policy.fee)
            if policy.conditions:
                parts.append("条件：" + policy.conditions)
            validity = []
            if policy.valid_from:
                validity.append(f"自 {policy.valid_from}")
            if policy.valid_to:
                validity.append(f"至 {policy.valid_to}")
            if validity:
                parts.append("有效期：" + " ".join(validity))
            lines.append("- " + "；".join(parts))

    brochure_lines: list[str] = []
    for brochure in knowledge.brochures:
        text = "\n".join(
            " ".join(line.split()) for line in brochure.text.splitlines() if line.strip()
        )
        if not text:
            continue
        clipped = text[:8000]
        if len(text) > 8000:
            clipped += "…（销售册较长，只引用以上摘录）"
        brochure_lines.append(f"- {brochure.filename or '销售册'}：{clipped}")
    if brochure_lines:
        lines.append("【产品销售册】")
        lines.extend(brochure_lines[:12])

    if not lines:
        return "（知识库为空；不得编造门店、车型、价格、优惠和金融政策。）"
    lines.append(f"（知识库更新时间：{knowledge.updated_at or '未标注'}；只引用以上事实。）")
    return "\n".join(lines)


def knowledge_models(knowledge: KnowledgeSettings | None) -> list[str]:
    if knowledge is None:
        return []
    return [model.name for model in knowledge.models if model.name.strip()]


def touch(knowledge: KnowledgeSettings) -> KnowledgeSettings:
    knowledge.updated_at = datetime.now().isoformat(timespec="seconds")
    return knowledge
