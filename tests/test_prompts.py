"""SOP 系统提示词结构与知识库事实约束。"""

from __future__ import annotations

from datetime import date

from llmautotel.knowledge import FinancePolicy, KnowledgeSettings, ModelInfo, Offer, StoreInfo
from llmautotel.models import AppSettings
from llmautotel.prompts import consultation_system_prompt, sales_system_prompt


def settings_with_knowledge() -> AppSettings:
    settings = AppSettings()
    settings.conversation.mode = "sales"
    settings.sales.goal = "邀请到店看车"
    settings.knowledge = KnowledgeSettings(
        store=StoreInfo(
            dealer_name="一汽丰田三元桥店",
            brand="一汽丰田",
            address="朝阳区左家庄路2号",
            phone="010-12345678",
            navigation_keyword="三元桥丰田",
        ),
        models=[
            ModelInfo(
                name="亚洲龙",
                trims=["豪华版", "尊贵版"],
                guide_price="20.88万",
                store_price="18.5万",
                stock="现车",
            )
        ],
        promotions=[
            Offer(
                name="厂家限时优惠",
                models=["亚洲龙"],
                amount="1.5万",
                conditions="本店购车",
                valid_from="2026-01-01",
                valid_to="2026-12-31",
            )
        ],
        finance=[
            FinancePolicy(
                name="24期免息",
                models=["亚洲龙"],
                interest_free_months=24,
                conditions="首付50%",
            )
        ],
    )
    return settings


def test_sop_sections_present() -> None:
    prompt = sales_system_prompt(settings_with_knowledge())
    for text in (
        "客户七要素", "意向评级", "微信邀约", "禁止行为", "异常场景",
        "对话流程", "拒绝处理", "业务知识库", "电话交流规则", "结束通话",
    ):
        assert text in prompt


def test_phone_stock_is_separate_from_trims_without_changing_catalog() -> None:
    settings = settings_with_knowledge()
    model = settings.knowledge.models[0]
    model.stock = "仅登记银色"
    model.trims.append("尊享版")
    phone = sales_system_prompt(settings)
    catalog, stock = phone.split("【车系库存登记", 1)
    assert model.stock not in catalog and all(trim in catalog for trim in model.trims)
    assert model.name in stock and model.stock in stock
    assert all(trim not in stock for trim in model.trims)
    assert model.stock in consultation_system_prompt(settings)
    model.stock = ""
    assert "【车系库存登记" not in sales_system_prompt(settings)


def test_knowledge_injected_and_expired_excluded() -> None:
    settings = settings_with_knowledge()
    settings.knowledge.promotions.append(
        Offer(name="过期政策", amount="9.9万", valid_from="2025-01-01", valid_to="2025-06-30")
    )
    settings.knowledge.models[0].offers.append(
        Offer(name="过期车型优惠", amount="8.8万", valid_from="2025-01-01", valid_to="2025-06-30")
    )
    prompt = sales_system_prompt(settings, today=date(2026, 12, 2))
    assert "一汽丰田三元桥店" in prompt
    assert "朝阳区左家庄路2号" in prompt
    assert "亚洲龙" in prompt and "18.5万" in prompt
    assert "厂家限时优惠" in prompt
    assert "24期免息" in prompt
    assert "过期政策" not in prompt
    assert "过期车型优惠" not in prompt


def test_empty_knowledge_prevents_fabrication() -> None:
    settings = AppSettings()
    settings.conversation.mode = "sales"
    prompt = sales_system_prompt(settings)
    assert "知识库为空" in prompt or "未配置业务知识库" in prompt
    assert "不得编造" in prompt


def test_conversational_style_avoids_fixed_pitch() -> None:
    settings = settings_with_knowledge()
    prompt = sales_system_prompt(settings)
    assert "口语化销售" in prompt
    assert "最后以‘考虑 + 目标行动" not in prompt


def test_direct_style_keeps_legacy_pitch_rule() -> None:
    settings = settings_with_knowledge()
    settings.sales.style = "direct"
    prompt = sales_system_prompt(settings)
    assert "直接推销" in prompt
    assert "考虑 + 目标行动 + 吗" in prompt
    assert "行动与配置目标一致" in prompt


def test_consultation_prompt_does_not_push_sales() -> None:
    settings = AppSettings()
    settings.conversation.mode = "consultation"
    settings.consultation.product_info = "示例产品说明"
    settings.sales.goal = "不应该出现的销售目标"
    prompt = consultation_system_prompt(settings)
    assert "不主动推销" in prompt and "不做销售挽留" in prompt
    assert "示例产品说明" in prompt
    assert settings.sales.goal not in prompt


def test_legacy_product_info_is_still_a_fact_source() -> None:
    settings = settings_with_knowledge()
    settings.sales.product_info = "补充资料：门店提供试驾预约。"
    prompt = sales_system_prompt(settings)
    assert "补充资料：门店提供试驾预约。" in prompt
    assert "同样可作为事实依据" in prompt
    assert "两者冲突时以知识库为准" in prompt


def test_dealer_sop_replaces_generic_flow() -> None:
    settings = settings_with_knowledge()
    settings.sales.instructions = "## 七要素\n①电话能否接通 ②有无购车计划 ③预算/车型"
    prompt = sales_system_prompt(settings)
    assert "【经销商 SOP（按此执行" in prompt
    assert "①电话能否接通" in prompt
    assert "【对话流程（动态，不是问卷）】" not in prompt
    assert "【微信邀约】" not in prompt
    assert "【微信能力约束】" in prompt


def test_without_dealer_sop_generic_flow_remains() -> None:
    settings = settings_with_knowledge()
    prompt = sales_system_prompt(settings)
    assert "【对话流程（动态，不是问卷）】" in prompt
    assert "【经销商 SOP（按此执行" not in prompt


def test_prompt_forbids_fabrication_and_repeat_questions() -> None:
    prompt = sales_system_prompt(settings_with_knowledge())
    assert "编造车型、价格、优惠" in prompt
    assert "重复询问已确认信息" in prompt
    assert "未回答的问题不算满足" in prompt
    assert "拒绝加微信不影响已有评级" in prompt


def test_prompt_includes_colloquial_particles_and_surname_addressing() -> None:
    settings = settings_with_knowledge()
    for prompt in (
        sales_system_prompt(settings),
        consultation_system_prompt(settings),
    ):
        assert "口语化与语气词" in prompt
        assert "询问姓氏与自然称呼" in prompt
        assert "您贵姓" in prompt
        assert "只知道姓氏、不知道性别时继续称呼‘您’" in prompt
        assert "叫我王先生" in prompt

    settings.sales.instructions = "## 自定义 SOP\n问一下您有购车计划吗先生/女士？"
    sop_prompt = sales_system_prompt(settings)
    assert "询问姓氏与自然称呼" in sop_prompt
    assert "把示例中的‘先生/女士’换为具体称呼" in sop_prompt


def test_phone_sections_override_only_selected_rule_and_preserve_sop() -> None:
    settings = settings_with_knowledge()
    settings.sales.instructions = "已经发布的流程"
    original = settings.sales.phone_prompts
    settings.sales.phone_prompts = type(original)(contact="", facts="车型报价先核对年款")
    prompt = sales_system_prompt(settings, auto_hangup=False)
    assert original.contact in prompt and original.facts not in prompt
    assert "驾驶资格优先于试驾邀约" in prompt
    assert "车型报价先核对年款" in prompt
    assert prompt.count("已经发布的流程") == 1
    assert "车型报价先核对年款" not in sales_system_prompt(settings, channel="wecom")
    assert "车型报价先核对年款" not in consultation_system_prompt(settings)
