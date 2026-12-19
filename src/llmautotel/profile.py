"""客户七要素档案、字段来源与意向评级。

评级严格按经销商 SOP：
- 潜在：接通 + 有购车计划。
- 高意向：潜在 + 预算/车型、置换、付款方式、区域中任一确认。
- 超高意向：高意向 + 明确同意加微信。
未确认的信息不得用于评级；客户已购车且无新需求不再算有效线索。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

LeadLevel = Literal["unconfirmed", "potential", "high", "very_high", "invalid"]
FieldSource = Literal["customer", "inferred", "system", "unknown"]

PURCHASE_PLAN = {"yes": "有购车计划", "no": "无购车计划", "unsure": "暂不确定", "already_bought": "已购车"}
PAYMENT_METHOD = {"full": "全款", "loan": "贷款"}
TRADE_IN = {"yes": "有置换", "no": "无置换"}
WECHAT_INTENT = {"accepted": "同意添加微信", "rejected": "拒绝添加微信", "considering": "考虑中", "not_asked": "尚未询问"}
CALL_STATUS = {"connected": "已接通", "not_connected": "未接通", "rejected": "拒接", "invalid": "号码无效", "unknown": "未知"}

_MODEL_HINTS = (
    "亚洲龙", "凯美瑞", "卡罗拉", "雷凌", "锋兰达", "威兰达", "汉兰达", "凌放", "皇冠", "普拉多",
    "亚洲狮", "RAV4", "荣放", "陆放", "格瑞维亚", "赛那", "bZ3", "bZ4X", "奕泽", "C-HR", "威驰", "致炫",
)
_NUMERAL_MAP = str.maketrans(
    {"一": "1", "二": "2", "两": "2", "三": "3", "四": "4", "五": "5",
     "六": "6", "七": "7", "八": "8", "九": "9", "零": "0"}
)

_BRANDS = (
    "红旗", "丰田", "本田", "大众", "奥迪", "宝马", "奔驰", "特斯拉", "比亚迪", "吉利",
    "长安", "奇瑞", "哈弗", "蔚来", "小鹏", "理想", "问界", "极氪", "领克", "日产",
    "马自达", "沃尔沃", "雷克萨斯", "凯迪拉克", "别克", "雪佛兰", "福特", "现代", "起亚",
    "标致", "雪铁龙", "斯柯达", "捷豹", "路虎", "保时捷", "五菱", "宝骏", "传祺", "荣威", "名爵",
)
_BRAND_MODEL_RE = re.compile(
    r"(?:想买|打算买|准备买|看中|考虑|了解|要买|换)((?:%s)[A-Za-z0-9]{0,8})" % "|".join(_BRANDS)
)


def _normalize(text: str) -> str:
    """语音转写常见差异归一化：去空格、中文数字转阿拉伯数字、小写。"""
    return re.sub(r"\s+", "", text).lower().translate(_NUMERAL_MAP)
_TRIM_RE = re.compile(
    r"(?:豪华|尊贵|精英|运动|旗舰|舒适|进取|领先|铂金|行政|科技|时尚|智享|双擎|混动|四驱|两驱)(?:版|型)?"
)
_BUDGET_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:万|w|W)")
_CN_BUDGET_RE = re.compile(r"([零一二两三四五六七八九十百]+)\s*万")
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(value: str) -> int | None:
    """解析 1-999 的中文数字（十/二十五/三十/一百二十 等）。"""
    if not value:
        return None
    total = 0
    if "百" in value:
        head, _, tail = value.partition("百")
        if head and not all(char in _CN_DIGITS for char in head):
            return None
        hundreds = 1 if not head else int("".join(str(_CN_DIGITS[char]) for char in head))
        total = hundreds * 100
        value = tail
        if not value:
            return total
    if "十" in value:
        head, _, tail = value.partition("十")
        if head and not all(char in _CN_DIGITS for char in head):
            return None
        if tail and not all(char in _CN_DIGITS for char in tail):
            return None
        tens = 1 if not head else int("".join(str(_CN_DIGITS[char]) for char in head))
        ones = 0 if not tail else int("".join(str(_CN_DIGITS[char]) for char in tail))
        return total + tens * 10 + ones
    if all(char in _CN_DIGITS for char in value):
        return total + int("".join(str(_CN_DIGITS[char]) for char in value))
    return None


def parse_budget(text: str) -> str | None:
    """从客户发言提取预算：支持"25万""二十万""二十五万"等说法。"""
    match = _BUDGET_RE.search(text)
    if match:
        return f"{match.group(1)}万"
    match = _CN_BUDGET_RE.search(text)
    if match:
        value = _cn_to_int(match.group(1))
        if value:
            return f"{value}万"
    return None
_REGION_RE = re.compile(r"([\u4e00-\u9fa5]{2,6}(?:区|县))")
_CITY_RE = re.compile(r"(北京|上海|天津|重庆|[\u4e00-\u9fa5]{2,3}市)")
_REGION_PREFIXES = (
    "贷款", "全款", "置换", "居住在", "住在", "家在", "位于", "现住",
    "我在", "在", "住", "是", "于", "我", "家",
)
_DNC_RE = re.compile(
    r"(?:不要|别|不用|不必|停止)(?:再)?(?:给我)?(?:打(?:我)?电话|来电|联系|骚扰|营销|打扰|发消息|打了)"
    r"|(?:删(?:除|掉)?(?:我的?)?(?:手机)?号码|(?:号码|手机号)(?:给我)?删(?:了|掉|除))"
    r"|退订(?:营销|短信|通知)|有完没完.{0,8}(?:天天|每天)打"
    r"|再(?:给我)?打(?:我)?(?:电话)?(?:我)?(?:就|要|就要|会|就会)?(?:打|去|向)?"
    r"[\d零〇一幺二两三四五六七八九十百千万]*投诉"
)


def requests_no_contact(text: str) -> bool:
    """只有明确拒绝联系才禁呼，保留改约和拒绝某个业务动作的意愿。"""
    compact = re.sub(r"[\s，。！、,!.]", "", text)
    if re.search(r"(?:现在|今天|这会儿|暂时)(?:先)?(?:别|不要|不用)打", compact) and not re.search(
        r"以后|永远|删|投诉|退订", compact
    ):
        return False
    return bool(_DNC_RE.search(compact))


_HUMAN_RE = re.compile(r"(转人工|人工客服|找人工|要人工|真人|人工服务)")
_COMPLAINT_RE = re.compile(r"(投诉|曝光|骗人|骗子|骚扰我|告你们|被坑过)")

PURCHASE_ALREADY_RE = re.compile(r"(?:已经|刚|刚刚)(?:买|提)(?:了|完|车)|买完车|已经提车|车已经买了|买了车|早买了|买了[，,。\s]*[定订]了")

PROFILE_FIELD_NAMES = (
    "call_status", "purchase_plan", "budget", "intended_model", "intended_trim",
    "trade_in", "trade_in_model", "payment_method", "customer_region", "wechat_intent",
)
PURCHASE_NO_RE = re.compile(r"(?:不打算|没打算|暂时不|不)(?:考虑)?(?:买|购)(?:车|一台)|没有购车计划|不需要买车|不买车|近期不买|暂时不买|不看了")
PURCHASE_UNSURE_RE = re.compile(r"先看看|了解一下|看看再说|还没想好|没想好|不确定|先咨询|看价格|有合适|到时候再说")
PURCHASE_YES_RE = re.compile(r"想买|打算买|准备买|考虑买|在考虑买车|在看车|看车|换车|购车|买车")
TRADE_IN_YES_RE = re.compile(r"有旧车|旧车置换|置换|换购|有台.{0,8}车要(?:卖|置换)")
TRADE_IN_NO_RE = re.compile(r"没有旧车|没旧车|不置换|不需要置换|没有置换")
PAYMENT_FULL_RE = re.compile(r"全款|一次性|一把付清")
PAYMENT_LOAN_RE = re.compile(r"贷款|分期|按揭|首付|月供|利率|免息|贴息")


class FieldEntry(BaseModel):
    """字段值、来源、确认状态与最近更新时间。"""

    model_config = ConfigDict(extra="forbid")
    value: str | None = None
    source: FieldSource = "unknown"
    confirmed: bool = False
    updated_at: str = ""

    def set(self, value: str | None, *, source: FieldSource, confirmed: bool) -> None:
        self.value = value
        self.source = source
        self.confirmed = confirmed
        self.updated_at = datetime.now().isoformat(timespec="seconds")


def _entry() -> FieldEntry:
    return FieldEntry()


class CustomerProfile(BaseModel):
    """一通外呼结束后的结构化客户档案。"""

    model_config = ConfigDict(extra="forbid")
    call_status: FieldEntry = Field(default_factory=_entry)
    purchase_plan: FieldEntry = Field(default_factory=_entry)
    budget: FieldEntry = Field(default_factory=_entry)
    intended_model: FieldEntry = Field(default_factory=_entry)
    intended_trim: FieldEntry = Field(default_factory=_entry)
    trade_in: FieldEntry = Field(default_factory=_entry)
    trade_in_model: FieldEntry = Field(default_factory=_entry)
    payment_method: FieldEntry = Field(default_factory=_entry)
    customer_region: FieldEntry = Field(default_factory=_entry)
    wechat_intent: FieldEntry = Field(default_factory=_entry)
    lead_level: LeadLevel = "unconfirmed"
    customer_sentiment: str = "neutral"
    conversation_summary: str = ""
    follow_up_action: str = "nurture"
    needs_human: bool = False
    do_not_call: bool = False

    def confirmed_value(self, name: str) -> str | None:
        entry: FieldEntry = getattr(self, name)
        if entry.confirmed and entry.value not in (None, "", "unknown"):
            return entry.value
        return None

    def set_field(
        self, name: str, value: str, *, source: FieldSource = "customer", confirmed: bool = True
    ) -> None:
        """按字段名写入（供对话管理工具使用）。"""
        if name not in PROFILE_FIELD_NAMES:
            raise ValueError(f"unknown profile field: {name}")
        getattr(self, name).set(value, source=source, confirmed=confirmed)

    def to_output(self) -> dict[str, Any]:
        """扁平输出，便于写库与 CRM 对接；字段来源单独放在 field_meta。"""
        names = (
            "call_status", "purchase_plan", "budget", "intended_model", "intended_trim",
            "trade_in", "trade_in_model", "payment_method", "customer_region", "wechat_intent",
        )
        result: dict[str, Any] = {name: self.confirmed_value(name) for name in names}
        result.update(
            lead_level=self.lead_level,
            customer_sentiment=self.customer_sentiment,
            conversation_summary=self.conversation_summary,
            follow_up_action=self.follow_up_action,
            needs_human=self.needs_human,
            do_not_call=self.do_not_call,
        )
        result["field_meta"] = {
            name: getattr(self, name).model_dump() for name in names
        }
        return result


def score_lead(profile: CustomerProfile) -> LeadLevel:
    """按 SOP 计算意向等级；未确认的信息不参与。"""
    plan = profile.confirmed_value("purchase_plan")
    if plan == "already_bought":
        return "invalid"
    if profile.confirmed_value("call_status") != "connected" or plan != "yes":
        return "unconfirmed"
    high = any(
        (
            profile.confirmed_value("budget"),
            profile.confirmed_value("intended_model"),
            profile.confirmed_value("trade_in") == "yes",
            profile.confirmed_value("payment_method") in {"full", "loan"},
            profile.confirmed_value("customer_region"),
        )
    )
    if not high:
        return "potential"
    if profile.confirmed_value("wechat_intent") == "accepted":
        return "very_high"
    return "high"


def _text_of(turn: Any) -> str:
    if isinstance(turn, dict):
        return str(turn.get("text") or "")
    return str(getattr(turn, "text", "") or "")


def _role_of(turn: Any) -> str:
    if isinstance(turn, dict):
        return str(turn.get("role") or "")
    return str(getattr(turn, "role", "") or "")


def _set(profile: CustomerProfile, name: str, value: str, *, source: FieldSource = "customer", confirmed: bool = True) -> None:
    getattr(profile, name).set(value, source=source, confirmed=confirmed)


def _extract_from_turn(profile: CustomerProfile, text: str, models: list[str]) -> None:
    # 已购车与明确拒绝优先判断，避免"买过车了"同时命中"买车"。
    refused = requests_no_contact(text)
    profile.do_not_call |= refused
    if PURCHASE_ALREADY_RE.search(text):
        _set(profile, "purchase_plan", "already_bought")
    elif refused:
        _set(profile, "purchase_plan", "no")
    elif PURCHASE_NO_RE.search(text):
        _set(profile, "purchase_plan", "no")
    elif PURCHASE_UNSURE_RE.search(text):
        _set(profile, "purchase_plan", "unsure")
    elif PURCHASE_YES_RE.search(text):
        _set(profile, "purchase_plan", "yes")

    budget = parse_budget(text)
    if budget:
        _set(profile, "budget", budget)

    matched_model: str | None = None
    compact = _normalize(text)
    for model in models:
        if model and _normalize(model) in compact:
            matched_model = model
            break
    if matched_model is None:
        for hint in _MODEL_HINTS:
            if _normalize(hint) in compact:
                matched_model = hint
                break
    if matched_model is None:
        brand_match = _BRAND_MODEL_RE.search(_normalize(text))
        if brand_match:
            # 知识库未配置时，从"想买红旗H5"这类表达中提取"品牌+型号"。
            matched_model = re.sub(r"[a-z]+", lambda match: match.group(0).upper(), brand_match.group(1))
    if matched_model:
        # 客户中途改主意时以最新一次明确提及为准。
        _set(profile, "intended_model", matched_model)
    trim = _TRIM_RE.search(compact)
    if trim:
        _set(profile, "intended_trim", trim.group(0))

    if TRADE_IN_NO_RE.search(text):
        _set(profile, "trade_in", "no")
    elif TRADE_IN_YES_RE.search(text):
        _set(profile, "trade_in", "yes")

    if PAYMENT_FULL_RE.search(text):
        _set(profile, "payment_method", "full")
    elif PAYMENT_LOAN_RE.search(text):
        _set(profile, "payment_method", "loan")

    region = _REGION_RE.search(text)
    if region:
        value = region.group(1)
        changed = True
        while changed:
            changed = False
            for prefix in _REGION_PREFIXES:
                if value.startswith(prefix) and len(value) > len(prefix) + 1:
                    value = value[len(prefix):]
                    changed = True
                    break
        if len(value) >= 2:
            city = _CITY_RE.search(text)
            if city and not value.startswith(city.group(1)):
                value = city.group(1) + value
            _set(profile, "customer_region", value)

    if "微信" in text:
        if re.search(r"(不加|不用|不方便|不想|不需要|拒绝)", text):
            _set(profile, "wechat_intent", "rejected")
        elif re.search(r"(加|发我|同意|可以加|好啊|行啊|没问题)", text):
            _set(profile, "wechat_intent", "accepted")
        elif re.search(r"(考虑|再说|稍后|回头)", text):
            _set(profile, "wechat_intent", "considering")

    if _HUMAN_RE.search(text):
        profile.needs_human = True
    if _COMPLAINT_RE.search(text):
        profile.needs_human = True


def _summarize(profile: CustomerProfile) -> str:
    parts: list[str] = []
    if (plan := profile.confirmed_value("purchase_plan")):
        parts.append(PURCHASE_PLAN.get(plan, plan))
    if (model := profile.confirmed_value("intended_model")):
        trim = profile.confirmed_value("intended_trim")
        parts.append(f"意向车型 {model}{(' ' + trim) if trim else ''}")
    if (budget := profile.confirmed_value("budget")):
        parts.append(f"预算 {budget}")
    if (trade := profile.confirmed_value("trade_in")):
        parts.append(TRADE_IN.get(trade, trade))
    if (pay := profile.confirmed_value("payment_method")):
        parts.append(PAYMENT_METHOD.get(pay, pay))
    if (region := profile.confirmed_value("customer_region")):
        parts.append(f"区域 {region}")
    if (wechat := profile.confirmed_value("wechat_intent")):
        parts.append(WECHAT_INTENT.get(wechat, wechat))
    if profile.do_not_call:
        parts.append("客户要求停止联系")
    if profile.needs_human:
        parts.append("需要人工跟进")
    return "；".join(parts) + "。" if parts else "通话完成，信息待确认。"


def _sentiment(profile: CustomerProfile, texts: list[str]) -> str:
    text = "".join(texts)
    if _COMPLAINT_RE.search(text):
        return "negative"
    if re.search(r"(谢谢|好的|可以|有兴趣|行|没问题)", text):
        return "positive"
    return "neutral"


def merge_profile(target: CustomerProfile, update: CustomerProfile) -> CustomerProfile:
    """增量合并：只采用客户已确认的新值，后出现的确认覆盖旧值。"""
    for name in PROFILE_FIELD_NAMES:
        entry: FieldEntry = getattr(update, name)
        if entry.confirmed and entry.value:
            getattr(target, name).set(entry.value, source=entry.source, confirmed=True)
    target.needs_human = target.needs_human or update.needs_human
    target.do_not_call = target.do_not_call or update.do_not_call
    return target


def refresh_profile(profile: CustomerProfile) -> CustomerProfile:
    """重算评级、摘要与跟进动作（评级永远基于最新确认信息）。"""
    profile.lead_level = score_lead(profile)
    profile.conversation_summary = _summarize(profile)
    if profile.do_not_call:
        profile.follow_up_action = "do_not_call"
    elif profile.needs_human:
        profile.follow_up_action = "human_handoff"
    elif profile.confirmed_value("wechat_intent") == "accepted":
        profile.follow_up_action = "wechat_follow_up"
    elif profile.lead_level in {"high", "very_high"}:
        profile.follow_up_action = "schedule_store_visit"
    elif profile.lead_level == "invalid":
        profile.follow_up_action = "none"
    else:
        profile.follow_up_action = "nurture"
    return profile


def extract_profile(transcript: list[Any], *, models: list[str] | None = None, call_status: str = "connected") -> CustomerProfile:
    """从通话转写中提取七要素；只对客户明确说过的内容标记为已确认。"""
    profile = CustomerProfile()
    if call_status:
        _set(profile, "call_status", call_status, source="system", confirmed=True)
    user_texts: list[str] = []
    for turn in transcript:
        role = _role_of(turn)
        text = _text_of(turn).strip()
        if role != "user" or not text:
            continue
        user_texts.append(text)
        _extract_from_turn(profile, text, list(models or []))
    if not profile.confirmed_value("call_status") and user_texts:
        _set(profile, "call_status", "connected", source="system", confirmed=True)
    profile.customer_sentiment = _sentiment(profile, user_texts)
    return refresh_profile(profile)
