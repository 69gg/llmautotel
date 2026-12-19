"""对话阶段状态机、会话记忆与客户档案增量更新。

本模块在服务端跟踪每通电话的阶段、已确认信息、已问过的问题和已发出的微信邀请，
把内部状态以系统消息注入上下文（仅本机管线），并通过工具让模型显式更新档案。
状态是内部标签，绝不向客户朗读。
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pipecat.adapters.schemas.function_schema import FunctionSchema
from pipecat.frames.frames import Frame, FunctionCallResultProperties, LLMContextFrame
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import FunctionCallParams

from llmautotel.knowledge import knowledge_models
from llmautotel.models import AppSettings
from llmautotel.profile import (
    PROFILE_FIELD_NAMES,
    CustomerProfile,
    extract_profile,
    merge_profile,
    refresh_profile,
)

GUIDANCE_MARK = "【对话管理提示（内部规则，禁止朗读）】"


def wecom_sales_profile_text(text: str) -> str:
    """Disambiguate profile signals without changing what the customer said."""
    # The generic phone extractor treats any amount in 万 as a budget.
    # Exclude distance and externally quoted figures, scoped to their clause.
    text = re.sub(
        r"[\d.零〇一二两三四五六七八九十百几]+\s*[万wW]\s*(?=公里|千米|km)",
        "里程",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"(?:别家|别的店|其他店|隔壁|人家|另一家|优惠|便宜|指导价|报价|降价|补贴|首付|月供)"
        r"(?:(?!预算|控制在|打算花)[^，,。！？!?\n]){0,14}?"
        r"[\d.零〇一二两三四五六七八九十百几]+\s*[万wW]",
        lambda m: re.sub(r"[万wW]$", "（非预算）", m[0]),
        text,
    )
    # The extractor treats any occurrence of 真人 as a request for a human.
    # Preserve separate requests and complaints, including in a merged turn.
    text = re.sub(
        r"(?:[你您](?:到底|真|究竟)?是(?:不是)?(?:个)?|机器人还是|AI还是)真人(?:客服|销售)?"
        r"|(?:^|[，。？！、\s])真人(?:吗|么|嘛|吧|还是机器人|还是AI|[?？])",
        "身份询问",
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(r"(?:找|转|换|叫|来)(?:一?个|一?位)人工(?!智能)", "找人工", text)


class CallStage(StrEnum):
    CALLING = "calling"
    OPENING = "opening"
    INTENT_DETECTION = "intent_detection"
    MODEL_DISCOVERY = "model_discovery"
    TRADE_IN = "trade_in"
    PAYMENT = "payment"
    LOCATION = "location"
    WECHAT = "wechat"
    CLOSING = "closing"
    ENDED = "ended"
    HUMAN_HANDOFF = "human_handoff"
    DO_NOT_CALL = "do_not_call"


STAGE_LABELS = {
    CallStage.CALLING: "拨打中",
    CallStage.OPENING: "开场介绍",
    CallStage.INTENT_DETECTION: "购车意向识别",
    CallStage.MODEL_DISCOVERY: "车型与预算识别",
    CallStage.TRADE_IN: "置换需求识别",
    CallStage.PAYMENT: "付款方式识别",
    CallStage.LOCATION: "所在区域识别",
    CallStage.WECHAT: "微信邀约",
    CallStage.CLOSING: "结束对话",
    CallStage.ENDED: "通话结束",
    CallStage.HUMAN_HANDOFF: "人工接管",
    CallStage.DO_NOT_CALL: "禁止再次营销联系",
}

ELEMENT_LABELS = {
    "purchase_plan": "购车计划",
    "intended_model": "意向车型",
    "budget": "预算",
    "trade_in": "旧车置换",
    "payment_method": "付款方式",
    "customer_region": "所在区域",
    "wechat_intent": "微信意向",
}

_NEXT_ORDER = (
    "purchase_plan",
    "intended_model",
    "budget",
    "trade_in",
    "payment_method",
    "customer_region",
)

_QUESTION_HINTS = {
    "purchase_plan": re.compile(r"考虑买车|购车计划|想买车|近期买车|打算买|购车吗|换车吗"),
    "intended_model": re.compile(r"什么车|哪款车|车型|看中|看车"),
    "budget": re.compile(r"预算"),
    "trade_in": re.compile(r"旧车|置换"),
    "payment_method": re.compile(r"全款|贷款|付款方式|分期|首付"),
    "customer_region": re.compile(r"哪个区|住哪|在哪个区|区域|位置|过来"),
    "wechat_intent": re.compile(r"微信"),
}


class DialogueManager:
    """单次会话的内部状态：阶段、档案、已问问题、微信邀请次数。支持电话与企业微信渠道。"""

    def __init__(self, settings: AppSettings, *, channel: str = "phone") -> None:
        self._settings = settings
        self._channel = channel
        self._models = knowledge_models(settings.knowledge)
        self.profile = CustomerProfile()
        # 该管理器只在会话建立后创建，接通状态为真；未接通的外呼由外呼策略单独记录。
        self.profile.call_status.set("connected", source="system", confirmed=True)
        if channel == "wecom":
            self.profile.wechat_intent.set("accepted", source="system", confirmed=True)
        self.stage = CallStage.OPENING
        self.asked: set[str] = set()
        self.answered: set[str] = {"wechat_intent"} if channel == "wecom" else set()
        self.wechat_asked = channel == "wecom"
        self.wechat_declined = False
        self.human_requested = False
        self.do_not_call = False
        self.notes: list[str] = []

    # ---- 观察通话内容 ----

    def observe(self, role: str, text: str) -> None:
        if role == "user":
            self._observe_user(text)
        elif role == "assistant":
            self._observe_assistant(text)

    def _observe_user(self, text: str) -> None:
        if self._channel == "wecom" and self._settings.conversation.mode == "sales":
            text = wecom_sales_profile_text(text)
        update = extract_profile(
            [{"role": "user", "text": text}], models=self._models, call_status="connected"
        )
        merge_profile(self.profile, update)
        if update.needs_human and not self.human_requested:
            self.human_requested = True
            self.notes.append("客户要求人工")
        if update.do_not_call and not self.do_not_call:
            self.do_not_call = True
            self.notes.append("客户要求停止联系")
        if self.profile.confirmed_value("wechat_intent") == "rejected":
            self.wechat_declined = True
        for name in PROFILE_FIELD_NAMES:
            if self.profile.confirmed_value(name):
                self.answered.add(name)
        self._refresh_stage()
        refresh_profile(self.profile)

    def _observe_assistant(self, text: str) -> None:
        for element, pattern in _QUESTION_HINTS.items():
            if pattern.search(text):
                self.asked.add(element)
                if element == "wechat_intent":
                    self.wechat_asked = True

    def _refresh_stage(self) -> None:
        if self.do_not_call:
            self.stage = CallStage.DO_NOT_CALL
            return
        if self.human_requested:
            self.stage = CallStage.HUMAN_HANDOFF
            return
        if self.profile.confirmed_value("purchase_plan") == "already_bought":
            self.stage = CallStage.CLOSING
            return
        self.stage = self._next_stage()

    def _next_stage(self) -> CallStage:
        confirmed = {name for name in ELEMENT_LABELS if self.profile.confirmed_value(name)}
        if not {"purchase_plan", "intended_model", "budget"} & confirmed:
            return CallStage.INTENT_DETECTION
        if "intended_model" not in confirmed or "budget" not in confirmed:
            return CallStage.MODEL_DISCOVERY
        if "trade_in" not in confirmed:
            return CallStage.TRADE_IN
        if "payment_method" not in confirmed:
            return CallStage.PAYMENT
        if "customer_region" not in confirmed:
            return CallStage.LOCATION
        if "wechat_intent" not in confirmed:
            return CallStage.WECHAT
        return CallStage.CLOSING

    def _next_element(self) -> str | None:
        for name in _NEXT_ORDER:
            if not self.profile.confirmed_value(name):
                return name
        return None

    def set_stage(self, stage: CallStage) -> None:
        self.stage = stage

    # ---- 内部提示 ----

    def _wecom_sales_guidance(self) -> str:
        """Use known context without turning unfilled CRM fields into questions."""
        lines = [GUIDANCE_MARK]
        if self.do_not_call:
            return "\n".join(lines + ["客户要求停止联系。只简短道歉并结束，不再追问或营销。"])
        if self.human_requested:
            return "\n".join(
                lines
                + [
                    "客户要求人工或有投诉。只处理当前诉求，不推销、不问购车信息。"
                    "要求转人工就用一两句话说明此处不能直接转接，能确认门店电话时可提供。"
                    "不承诺回电，不反问，不介绍自己的功能或邀约到店。"
                ]
            )
        if self.profile.confirmed_value("purchase_plan") == "already_bought":
            return "\n".join(lines + ["客户已购车，直接回应当下的问题，不再推进买车。"])
        known = []
        for field in ("intended_model", "budget", "trade_in", "payment_method", "customer_region"):
            value = self.profile.confirmed_value(field)
            if value:
                known.append(f"{ELEMENT_LABELS[field]}={value}")
        if known:
            lines.append(
                "参考已有信息，若有变化以客户最新说法为准。不要复述或重复问。" + "、".join(known)
            )
        lines.append(
            "先答客户真正想知道的。新线索值得深聊时，顺着它问一个容易回答的问题。"
            "主动了解预算、购车或用车时间、实际用途，信息够了就给建议，结合客户在意的细节主动邀约试驾。"
            "比价时弄清报价条件，别把其他店的报价当成他的预算。尊重节奏，维护长期关系。"
            "一句玩笑、谢谢或告别就自然接话，不拉回销售。"
        )
        return "\n".join(lines)

    def guidance(self) -> str:
        """生成下一轮的系统提示；只含内部状态与下一步建议。"""
        if self._channel == "wecom" and self._settings.conversation.mode == "sales":
            return self._wecom_sales_guidance()
        lines = [GUIDANCE_MARK]
        if self._channel == "wecom":
            lines.append(
                "当前沟通渠道：企业微信文字聊天（客户已在企微内，禁止再邀约「加微信」，重点答疑与邀约到店/转顾问）"
            )
        lines.append(f"当前阶段：{STAGE_LABELS[self.stage]}")
        confirmed = []
        for name, label in ELEMENT_LABELS.items():
            value = self.profile.confirmed_value(name)
            if value:
                confirmed.append(f"{label}={value}")
        lines.append("已确认：" + ("、".join(confirmed) if confirmed else "暂无"))
        missing = [label for name, label in ELEMENT_LABELS.items() if name not in self.answered]
        if missing:
            lines.append("尚未获取：" + "、".join(missing))
        next_element = self._next_element()
        if next_element and self.stage not in {CallStage.DO_NOT_CALL, CallStage.HUMAN_HANDOFF}:
            lines.append(
                f"下一步建议：先回答客户当前问题，再围绕“{ELEMENT_LABELS[next_element]}”"
                "自然提一个问题；一次只问一个。"
            )
        asked_missing = [
            ELEMENT_LABELS[n] for n in _NEXT_ORDER if n in self.asked and n not in self.answered
        ]
        if asked_missing:
            lines.append(
                "已经问过但客户没有确认（不要机械重复，可换种问法或暂时跳过）："
                + "、".join(asked_missing)
            )
        if self._channel != "wecom":
            if self.wechat_asked:
                lines.append("微信邀请已经提出过：本通原则只主动邀请一次，不要反复要求。")
            if self.wechat_declined:
                lines.append("客户已明确拒绝加微信：不得再次要求，也不影响已有意向评级。")
        if self.stage == CallStage.DO_NOT_CALL:
            lines.append("客户要求停止联系：立即礼貌结束，不得挽回或继续营销。")
        elif self.stage == CallStage.HUMAN_HANDOFF:
            lines.append("客户要求人工：说明会转交人工跟进并简短收尾，不继续推销。")
        elif self.profile.confirmed_value("purchase_plan") == "already_bought":
            lines.append("客户已经购车：不复购推进，礼貌结束并记录。")
        if self.notes:
            lines.append("会话备注：" + "；".join(self.notes))
        return "\n".join(lines)

    def apply_guidance(self, context: LLMContext) -> None:
        """把最新内部状态注入上下文。

        放在主系统提示词之后、历史消息之前：不改变"被打断背景紧邻最新用户发言"
        的结构（该结构被模型请求投影依赖），也不与用户消息交织。
        """
        messages = [
            message
            for message in context.get_messages()
            if not (
                isinstance(message, dict)
                and message.get("role") == "system"
                and str(message.get("content") or "").startswith(GUIDANCE_MARK)
            )
        ]
        insertion = 1 if messages and messages[0].get("role") == "system" else 0
        guidance = {"role": "system", "content": self.guidance()}
        context.set_messages(messages[:insertion] + [guidance] + messages[insertion:])

    # ---- 工具 ----

    def tools(self) -> list[FunctionSchema]:
        return [
            FunctionSchema(
                name="update_customer_profile",
                description=(
                    "记录客户明确确认的购车信息。只记录客户亲口确认的内容，"
                    "不要填入推测或没听到的信息；客户改主意时用最新值覆盖。"
                ),
                properties={
                    "field": {
                        "type": "string",
                        "enum": [
                            "purchase_plan",
                            "budget",
                            "intended_model",
                            "intended_trim",
                            "trade_in",
                            "trade_in_model",
                            "payment_method",
                            "customer_region",
                            "wechat_intent",
                        ],
                        "description": (
                            "purchase_plan=yes|no|unsure|already_bought；"
                            "trade_in=yes|no；payment_method=full|loan；"
                            "wechat_intent=accepted|rejected|considering；其余填客户原话要点。"
                        ),
                    },
                    "value": {"type": "string", "description": "客户确认后的取值或原话要点。"},
                    "confirmed": {
                        "type": "boolean",
                        "enum": [True],
                        "description": "必须是客户本轮明确表达，不能是推测。",
                    },
                },
                required=["field", "value", "confirmed"],
                handler=self.update_profile,
            ),
            FunctionSchema(
                name="request_human_handoff",
                description=(
                    "客户要求人工、投诉或问题超出范围时记录转人工；"
                    "说明会转交人工跟进并简短收尾，不继续推销。"
                ),
                properties={
                    "reason": {"type": "string", "description": "转人工原因，引用客户原话要点。"},
                },
                required=["reason"],
                handler=self.request_human,
            ),
            FunctionSchema(
                name="mark_do_not_call",
                description=(
                    "客户明确要求不要再联系或不要再打电话时记录禁止营销联系；"
                    "随后礼貌结束通话，不得挽回。"
                ),
                properties={
                    "evidence": {"type": "string", "description": "客户明确拒绝联系的原文。"},
                },
                required=["evidence"],
                handler=self.mark_do_not_call,
            ),
        ]

    async def update_profile(self, params: FunctionCallParams) -> None:
        field = params.arguments.get("field")
        value = params.arguments.get("value")
        confirmed = params.arguments.get("confirmed") is True
        if (
            field not in PROFILE_FIELD_NAMES
            or not isinstance(value, str)
            or not value.strip()
            or not confirmed
        ):
            await params.result_callback(
                {
                    "accepted": False,
                    "message": "字段、取值或确认状态无效；只记录客户明确确认的信息。",
                },
                properties=FunctionCallResultProperties(run_llm=False),
            )
            return
        self.profile.set_field(field, value.strip())
        self.answered.add(field)
        if field == "wechat_intent" and value.strip() == "rejected":
            self.wechat_declined = True
        self._refresh_stage()
        refresh_profile(self.profile)
        await params.result_callback(
            {
                "accepted": True,
                "lead_level": self.profile.lead_level,
                "message": "已记录；不要向客户朗读字段名或评级。",
            },
            properties=FunctionCallResultProperties(run_llm=False),
        )

    async def request_human(self, params: FunctionCallParams) -> None:
        reason = params.arguments.get("reason")
        self.human_requested = True
        self.profile.needs_human = True
        self.notes.append(
            "客户要求人工" + (f"：{reason}" if isinstance(reason, str) and reason.strip() else "")
        )
        self._refresh_stage()
        refresh_profile(self.profile)
        await params.result_callback(
            {"accepted": True, "message": "已记录转人工；简短收尾，不继续推销。"},
            properties=FunctionCallResultProperties(run_llm=False),
        )

    async def mark_do_not_call(self, params: FunctionCallParams) -> None:
        evidence = params.arguments.get("evidence")
        self.do_not_call = True
        self.profile.do_not_call = True
        if isinstance(evidence, str) and evidence.strip():
            self.notes.append(f"客户要求停止联系：{evidence.strip()}")
        self._refresh_stage()
        refresh_profile(self.profile)
        await params.result_callback(
            {"accepted": True, "message": "已登记禁止再次营销联系；礼貌结束通话。"},
            properties=FunctionCallResultProperties(run_llm=False),
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "stage_label": STAGE_LABELS[self.stage],
            "asked": sorted(self.asked),
            "answered": sorted(self.answered),
            "wechat_asked": self.wechat_asked,
            "wechat_declined": self.wechat_declined,
            "human_requested": self.human_requested,
            "do_not_call": self.do_not_call,
            "profile": self.profile.to_output(),
        }


class DialogueGuidance(FrameProcessor):
    """在每轮 LLM 请求前注入最新内部状态（放在用户聚合器之后、LLM 之前）。"""

    def __init__(self, manager: DialogueManager) -> None:
        super().__init__()
        self._manager = manager

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame) and direction == FrameDirection.DOWNSTREAM:
            self._manager.apply_guidance(frame.context)
        await self.push_frame(frame, direction)
