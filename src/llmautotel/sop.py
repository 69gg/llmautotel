"""可视化 SOP 工作台：节点、连线，以及编译成通话话术。"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from llmautotel.knowledge import KnowledgeSettings

_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

FIELD_LABELS = {
    "purchase_plan": "购车计划",
    "budget": "预算",
    "intended_model": "意向车型",
    "trade_in": "旧车置换",
    "payment_method": "付款方式",
    "customer_region": "所在区域",
    "wechat_intent": "微信意向",
}

SopKind = Literal["start", "speak", "branch", "end"]


class SopError(ValueError):
    """流程图无法编译成可执行话术。"""


class SopModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SopPort(SopModel):
    id: str
    label: str = Field(default="", max_length=40)

    @field_validator("id")
    @classmethod
    def check_id(cls, value: str) -> str:
        if not _ID.fullmatch(value):
            raise ValueError("端口编号只能包含字母、数字、下划线和短横线")
        return value


class SopNode(SopModel):
    id: str
    kind: SopKind
    x: float = 0
    y: float = 0
    title: str = Field(default="", max_length=80)
    script: str = Field(default="", max_length=4000)
    field: str = Field(default="", max_length=40)
    outputs: list[SopPort] = Field(default_factory=list, max_length=8)

    @field_validator("id")
    @classmethod
    def check_id(cls, value: str) -> str:
        if not _ID.fullmatch(value):
            raise ValueError("节点编号只能包含字母、数字、下划线和短横线")
        return value

    @field_validator("x", "y")
    @classmethod
    def check_position(cls, value: float) -> float:
        if value != value or abs(value) > 20_000:
            raise ValueError("节点坐标超出画布")
        return value

    @field_validator("field")
    @classmethod
    def check_field(cls, value: str) -> str:
        if value and value not in FIELD_LABELS:
            raise ValueError("未知的客户信息字段")
        return value

    @field_validator("outputs")
    @classmethod
    def unique_ports(cls, value: list[SopPort]) -> list[SopPort]:
        seen = [port.id for port in value]
        if len(seen) != len(set(seen)):
            raise ValueError("同一节点的端口编号不能重复")
        return value


class SopEdge(SopModel):
    id: str
    source: str
    source_port: str
    target: str

    @field_validator("id", "source", "source_port", "target")
    @classmethod
    def check_id(cls, value: str) -> str:
        if not _ID.fullmatch(value):
            raise ValueError("连线编号只能包含字母、数字、下划线和短横线")
        return value


class SopWorkbench(SopModel):
    nodes: list[SopNode] = Field(default_factory=list, max_length=80)
    edges: list[SopEdge] = Field(default_factory=list, max_length=160)


def _node(
    node_id: str,
    kind: SopKind,
    x: float,
    y: float,
    title: str,
    script: str,
    field: str,
    outputs: list[tuple[str, str]],
) -> dict[str, object]:
    return {
        "id": node_id,
        "kind": kind,
        "x": x,
        "y": y,
        "title": title,
        "script": script,
        "field": field,
        "outputs": [{"id": port_id, "label": label} for port_id, label in outputs],
    }


def _edge(edge_id: str, source: str, source_port: str, target: str) -> dict[str, str]:
    return {"id": edge_id, "source": source, "source_port": source_port, "target": target}


def dealer_sop_graph() -> SopWorkbench:
    """《对答流程 & 对答话术》固化进工作台的默认流程图。"""
    return SopWorkbench.model_validate(
        {
            "nodes": [
                _node(
                    "start",
                    "start",
                    40,
                    90,
                    "开场问购车计划",
                    "欸，打扰了先生/女士，我是资料里的经销商销售经理，现在厂家有优惠活动，这儿问一下您有购车计划吗先生/女士？",
                    "purchase_plan",
                    [("next", "下一步")],
                ),
                _node(
                    "reply",
                    "branch",
                    360,
                    40,
                    "客户回应",
                    "按客户这句话分流。已经说过的信息不要再问。反问来电原因时不得编造留资；弱拒绝最多挽回一次。",
                    "",
                    [
                        ("ask", "反问来电原因"),
                        ("strong", "强拒绝"),
                        ("weak", "弱拒绝"),
                        ("fuzzy", "模糊意向"),
                        ("model", "已有意向车型"),
                    ],
                ),
                _node(
                    "explain",
                    "speak",
                    720,
                    20,
                    "解释来电",
                    "只有线索确为线上留资时才可以说：应该是您之前关注过我们店，在网上留过电话，那您现在还有购车计划吗先生/女士？不确定时改为道歉，不要编造留资记录，再问一次有没有购车计划。",
                    "purchase_plan",
                    [("next", "下一步")],
                ),
                _node(
                    "recover",
                    "speak",
                    720,
                    240,
                    "弱拒绝挽回",
                    "这次厂家的优惠活动力度挺大的，比如资料中的车型优惠和旧车置换补贴，您不考虑一下吗先生/女士？车型、金额以知识库为准，不得照搬示例数字。大多数情况仍应结束，只有客户开始松口才继续。",
                    "purchase_plan",
                    [("go", "继续了解"), ("stop", "结束")],
                ),
                _node(
                    "end-stop",
                    "end",
                    1080,
                    240,
                    "礼貌结束",
                    "好的，那不打扰您了先生/女士，祝您生活愉快，再见。",
                    "",
                    [],
                ),
                _node(
                    "ask-budget",
                    "speak",
                    40,
                    430,
                    "问预算",
                    "想问一下您预算大概多少？我来帮您按资料推荐一下。",
                    "budget",
                    [("next", "下一步")],
                ),
                _node(
                    "ask-model",
                    "speak",
                    360,
                    430,
                    "问意向车型",
                    "现在我们店里的车都有优惠，力度挺大的，资料中的车型最高优惠、置换和分期补贴都在。您看您具体想看哪个车？我给您介绍一下。",
                    "intended_model",
                    [("next", "下一步"), ("wechat", "先加微信发资料")],
                ),
                _node(
                    "known-model",
                    "speak",
                    720,
                    430,
                    "介绍已有车型",
                    "现在该车型全系都有优惠，最高优惠以资料为准；如果您有旧车置换的话还有厂家补贴，同品牌和其他品牌补贴都以资料为准。方便的话我稍后让同事加您微信，把具体优惠和落地价发给您。",
                    "intended_model",
                    [("next", "下一步"), ("bargain", "客户还价"), ("wechat", "加微信发资料")],
                ),
                _node(
                    "bargain",
                    "speak",
                    1080,
                    430,
                    "客户还价",
                    "现在官方该车型最高优惠以资料为准，我们店里还有促销活动，方便的话我加一下您微信，把具体优惠和落地价发给您。",
                    "intended_model",
                    [("next", "下一步")],
                ),
                _node(
                    "trade",
                    "speak",
                    360,
                    660,
                    "问旧车置换",
                    "您这边有旧车置换吗？有旧车置换的话现在还有厂家补贴，同品牌和其他品牌补贴都以资料为准。",
                    "trade_in",
                    [("next", "下一步")],
                ),
                _node(
                    "pay",
                    "speak",
                    720,
                    660,
                    "问全款或贷款",
                    "您这边是打算全款还是贷款呢？贷款的话现在还有贴息或者免息的优惠，您想了解一下吗？具体以资料为准。",
                    "payment_method",
                    [("next", "下一步")],
                ),
                _node(
                    "region",
                    "speak",
                    1080,
                    660,
                    "问所在区域",
                    "您是在哪个区啊先生/女士？那您要是过来看车的话，搜索资料中的导航关键词就行，我们就在资料中的门店地址，您看您什么时候方便过来看车？",
                    "customer_region",
                    [("next", "下一步")],
                ),
                _node(
                    "wechat",
                    "speak",
                    720,
                    880,
                    "问能否加微信",
                    "加微信可以贯穿介绍车型到约到店，但不要频繁要求。合适时机：发具体优惠和落地价、发门店地址、或收尾。方便的话我稍后让同事加您微信，把优惠和地址发给您。本系统不能直接加微信或发资料，需转人工跟进或请客户到店。",
                    "wechat_intent",
                    [("next", "下一步")],
                ),
                _node(
                    "end-close",
                    "end",
                    1080,
                    880,
                    "收尾话术",
                    "好的那今天先聊到这里，我稍后让同事加您微信，把优惠信息发给您参考，您有什么问题可以随时沟通，祝您生活愉快，再见。",
                    "",
                    [],
                ),
            ],
            "edges": [
                _edge("e-start", "start", "next", "reply"),
                _edge("e-ask", "reply", "ask", "explain"),
                _edge("e-strong", "reply", "strong", "end-stop"),
                _edge("e-weak", "reply", "weak", "recover"),
                _edge("e-fuzzy", "reply", "fuzzy", "ask-budget"),
                _edge("e-known", "reply", "model", "known-model"),
                _edge("e-explain", "explain", "next", "start"),
                _edge("e-go", "recover", "go", "ask-budget"),
                _edge("e-stop", "recover", "stop", "end-stop"),
                _edge("e-budget", "ask-budget", "next", "ask-model"),
                _edge("e-model", "ask-model", "next", "trade"),
                _edge("e-model-wx", "ask-model", "wechat", "wechat"),
                _edge("e-known-next", "known-model", "next", "trade"),
                _edge("e-known-bargain", "known-model", "bargain", "bargain"),
                _edge("e-known-wx", "known-model", "wechat", "wechat"),
                _edge("e-bargain", "bargain", "next", "wechat"),
                _edge("e-trade", "trade", "next", "pay"),
                _edge("e-pay", "pay", "next", "region"),
                _edge("e-region", "region", "next", "wechat"),
                _edge("e-wechat", "wechat", "next", "end-close"),
            ],
        }
    )


class SopPublish(SopModel):
    sop: SopWorkbench
    knowledge: KnowledgeSettings
    goal: str = Field(default="", max_length=4000)
    product_info: str = Field(default="", max_length=100_000)


def compile_sop(
    graph: SopWorkbench, *, channel: Literal["phone", "wecom"] = "phone"
) -> tuple[str, str]:
    """把从开场出发、沿连线可达的节点编译成经销商 SOP 正文和开场白。

    支持 channel='phone'（电话语音）与 channel='wecom'（企业微信文字聊天）双渠道泛化编译。
    """
    if not graph.nodes:
        raise SopError("请至少放入一个开场节点")
    nodes = {node.id: node for node in graph.nodes}
    if len(nodes) != len(graph.nodes):
        raise SopError("节点编号不能重复")
    starts = [node for node in graph.nodes if node.kind == "start"]
    if len(starts) != 1:
        raise SopError("流程图需要且只能有一个开场节点")
    start = starts[0]
    ports = {(node.id, port.id) for node in graph.nodes for port in node.outputs}
    outgoing: dict[tuple[str, str], SopEdge] = {}
    for edge in graph.edges:
        if edge.source not in nodes or edge.target not in nodes:
            raise SopError("有连线指向了已经删除的节点")
        if edge.source == edge.target:
            raise SopError("节点不能连接到自己")
        if (edge.source, edge.source_port) not in ports:
            raise SopError(f"节点「{nodes[edge.source].title or edge.source}」的连线端口不存在")
        outgoing[(edge.source, edge.source_port)] = edge

    order: list[str] = []
    seen: set[str] = set()

    def walk(node_id: str) -> None:
        if node_id in seen:
            return
        seen.add(node_id)
        order.append(node_id)
        node = nodes[node_id]
        for port in node.outputs:
            edge = outgoing.get((node.id, port.id))
            if edge is not None:
                walk(edge.target)

    walk(start.id)
    index = {node_id: position + 1 for position, node_id in enumerate(order)}
    if channel == "wecom":
        lines = [
            "【企业微信客户要素与评级（内部规则，严禁向客户提及）】客户已通过企业微信建立联系，"
            "核心了解：①购车计划；②具体预算或意向车型；③有无旧车置换；④全款或贷款；⑤所在区域；⑥到店试驾或专属顾问跟进意向。"
            "未回答的问题不算满足；无需再次要求「加微信」。",
            "按下面的节点顺序灵活推进。客户已经说过的信息不要重复追问；客户主动提问时优先回答当前问题。",
            "话术里的车型、金额、地址必须改成知识库或产品销售册中的事实，没有的就说需要核实，不得照搬示例数字。",
            "若参考话术中出现「来电/打电话/加您微信/让同事加您微信/收线/挂断」等电话用语，"
            "请自动转化为企业微信在线聊天表达（例如直接在此发文字说明、预约到店试驾或转专属顾问跟进）。",
            "不要把节点编号、分支名称发给客户。得知客户姓氏后把示例中的‘先生/女士’换成具体称呼。",
            "",
        ]
    else:
        lines = [
            "【七要素与评级（内部规则，严禁向客户提及）】①电话能否接通；②有无购车计划；"
            "③具体预算或意向车型；④有无旧车置换；⑤是否分期购车；⑥客户所在区域；⑦可否加上微信。"
            "满足①②为潜在客户；再加③至⑥任一项为高意向客户；明确同意加微信为超高意向客户。"
            "未回答的问题不算满足；拒绝加微信不影响已有评级。",
            "按下面的节点顺序执行。客户已经说过的信息不要重复追问。"
            "加微信贯穿介绍车型到约到店，但不宜频繁要求。",
            "话术里的车型、金额、地址必须改成知识库或产品销售册中的事实，没有的就说需要核实，不得照搬示例数字。",
            "不要把节点编号、分支名称读给客户。得知客户姓氏后把示例中的‘先生/女士’换成具体称呼。",
            "",
        ]
    for node_id in order:
        node = nodes[node_id]
        number = index[node_id]
        if channel == "wecom" and node.field == "wechat_intent":
            lines.append(f"#{number} {node.title.strip() or _kind_label(node.kind)}（企微场景适配）")
            lines.append("本步已处于企业微信会话中，无需再邀约加微信；自然改为发送车型优惠/门店地址或邀约到店试驾。")
        else:
            lines.append(f"#{number} {node.title.strip() or _kind_label(node.kind)}")
            if node.field:
                lines.append(f"本步要确认：{FIELD_LABELS[node.field]}")
            if node.script.strip():
                lines.append(f"参考话术：{node.script.strip()}")
        links: list[str] = []
        for port in node.outputs:
            edge = outgoing.get((node.id, port.id))
            if edge is None or edge.target not in index:
                continue
            label = port.label.strip() or "下一步"
            target = nodes[edge.target]
            title = target.title.strip() or _kind_label(target.kind)
            links.append(f"若「{label}」，进入 #{index[edge.target]} {title}")
        if node.kind == "end":
            lines.append(
                "本步回复后礼貌收尾，不要再连续追发消息。"
                if channel == "wecom"
                else "本步说完后礼貌收线，不要再追问。"
            )
        elif links:
            lines.append("分支：")
            lines.extend(f"- {item}" for item in links)
        lines.append("")
    skipped = [
        node.title.strip() or node.id
        for node in graph.nodes
        if node.id not in seen
    ]
    if skipped:
        lines.append("未从开场连出来的节点不会执行：" + "、".join(skipped))
    return "\n".join(lines).strip(), start.script.strip()


def _kind_label(kind: SopKind) -> str:
    return {"start": "开场", "speak": "话术", "branch": "分支", "end": "结束"}[kind]
