"""外呼线索：字段模型、提示词片段与按线索生成开场白。"""

from __future__ import annotations

import re
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

if TYPE_CHECKING:
    from llmautotel.knowledge import Offer
    from llmautotel.models import AppSettings

_FIELD_ALIASES = {
    "线索分类": "classification",
    "手机号码": "phone",
    "号码": "phone",
    "电话": "phone",
    "线索来源": "source",
    "意向车型": "intended_model",
    "客户信息": "customer_info",
    "客户姓名": "customer_info",
    "购车预算": "budget",
    "预算": "budget",
    "上次联系": "last_contact",
    "门店": "store",
}


def normalize_phone(value: str) -> str:
    """只保留数字；去掉 +86 / 86 国家码前缀。"""
    digits = re.sub(r"\D", "", value or "")
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


class LeadInfo(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    classification: str = ""
    phone: str = ""
    source: str = ""
    intended_model: str = ""
    customer_info: str = ""
    budget: str = ""
    last_contact: str = ""
    store: str = ""

    @field_validator("*", mode="before")
    @classmethod
    def blank_placeholders(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped in {"/", "\\", "-", "—", "无", "未知", "N/A", "n/a"}:
                return ""
            return stripped
        return value

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        return normalize_phone(value)

    @model_validator(mode="before")
    @classmethod
    def accept_chinese_columns(cls, value: Any) -> Any:
        if isinstance(value, dict):
            data = dict(value)
            for alias, field in _FIELD_ALIASES.items():
                if alias in data and field not in data:
                    data[field] = data[alias]
            return data
        return value

    def has_content(self) -> bool:
        return any(
            getattr(self, name).strip()
            for name in (
                "classification",
                "phone",
                "source",
                "intended_model",
                "customer_info",
                "budget",
                "last_contact",
                "store",
            )
        )

    def prompt_block(self) -> str:
        rows = (
            ("线索分类", self.classification),
            ("客户称呼/信息", self.customer_info),
            ("线索来源", self.source),
            ("意向车型", self.intended_model),
            ("购车预算", self.budget),
            ("上次联系", self.last_contact),
            ("线索门店", self.store),
        )
        return "\n".join(f"- {label}：{value}" for label, value in rows if value.strip())


def format_lead_block(lead: LeadInfo) -> str:
    return lead.prompt_block()


def _active_promotions(settings: AppSettings) -> list[Offer]:
    day = settings._knowledge_date or date.today()
    return [offer for offer in settings.knowledge.promotions if offer.active_on(day)]


def _knowledge_brief(settings: AppSettings) -> str:
    store = settings.knowledge.store
    models = "、".join(m.name for m in settings.knowledge.models[:8] if m.name.strip())
    promotions = "；".join(
        promotion.name + (f"（{promotion.amount}）" if promotion.amount else "")
        for promotion in _active_promotions(settings)[:4]
        if promotion.name.strip()
    )
    rows = [
        ("品牌", store.brand),
        ("门店", store.dealer_name or store.store_name),
        ("地址", store.address),
        ("在售车型", models),
        ("优惠活动", promotions),
    ]
    return "\n".join(f"{label}：{value}" for label, value in rows if value)


OPENING_SYSTEM_PROMPT = (
    "你是汽车经销商门店的电话销售顾问。请根据客户线索写一句自然口语的电话开场白，"
    "30 到 70 个汉字，只输出这一句话正文。要求：\n"
    "1. 线索里有客户称呼（如“王先生”）就直接使用；没有称呼时不要猜性别，用“您”。\n"
    "2. 线索有上次联系时间或属于“战败线索”时，自然提到之前联系过/之前沟通过，"
    "不要编造具体沟通内容。\n"
    "3. 线索有意向车型或预算时自然带到；有真实优惠资料时可以提一个，"
    "没有就绝不编造价格、优惠或补贴。\n"
    "4. 报门店品牌和店名（以门店资料为准），"
    "以问题收尾（例如问近期是否还有购车计划，或是否方便聊两句）。\n"
    "5. 不要使用“先生/女士”猜测性别；不要出现“线索”“标签”“系统”“数据”等内部词；"
    "不要输出引号、序号或解释。\n"
    "6. 如果线索与门店在售车型不符，不要硬推具体车型，可以问客户想了解什么车或推荐到店咨询。"
)


def _clean_opening(text: str) -> str:
    cleaned = re.sub(r"[\r\n]+", " ", text or "").strip()
    cleaned = cleaned.strip("“”\"'‘’「」【】 ")
    cleaned = re.sub(r"^\s*(?:开场白|开场|话术)\s*[：:]\s*", "", cleaned)
    return cleaned[:160]


async def generate_opening(settings: AppSettings, lead: LeadInfo) -> str:
    """用文本模型按线索生成一句开场白；未配置 LLM 或失败时返回空串。"""
    base = (settings.llm.base_url or "").strip().rstrip("/")
    model = (settings.llm.model or "").strip()
    key = settings.llm.api_key.get_secret_value() if settings.llm.api_key else ""
    if not base or not model or not key:
        return ""
    user = "# 门店资料\n" + (
        _knowledge_brief(settings) or "（未配置门店资料，不要提及具体车型和优惠）"
    )
    user += "\n\n# 客户线索\n" + format_lead_block(lead)
    user += "\n\n请只输出一句开场白。"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": OPENING_SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ],
        "temperature": 0.6,
        "max_tokens": 160,
    }
    try:
        async with httpx.AsyncClient(timeout=min(8.0, settings.llm.timeout_seconds)) as client:
            response = await client.post(
                base + "/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=payload,
            )
            response.raise_for_status()
            data = response.json()
        content = data["choices"][0]["message"]["content"]
    except Exception:
        return ""
    return _clean_opening(content) if isinstance(content, str) else ""


def fallback_opening(settings: AppSettings, lead: LeadInfo) -> str:
    """模型不可用时的降级开场白，只用线索和门店资料里的事实。"""
    store = settings.knowledge.store
    dealer = store.dealer_name or "我们店"
    brand = f"（{store.brand}）" if store.brand else ""
    greeting = f"{lead.customer_info}您好" if lead.customer_info else "您好"
    parts = [f"{greeting}，我是{dealer}{brand}的销售顾问"]
    if lead.last_contact or "战败" in lead.classification:
        parts.append("之前联系过您")
    if lead.intended_model:
        parts.append(f"您之前关注过{lead.intended_model}")
    promotion = next(
        (p for p in _active_promotions(settings) if p.name.strip() or p.amount.strip()), None
    )
    if promotion is not None:
        offer = promotion.amount or promotion.name
        parts.append(f"现在有{offer}")
    parts.append("想问问您近期还有购车计划吗？")
    return "，".join(parts)


def opening_for_lead(settings: AppSettings, lead: LeadInfo, generated: str) -> str:
    return generated or fallback_opening(settings, lead)
