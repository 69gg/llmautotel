"""Check WeCom prompt assembly without a gateway, real customers or model calls."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from llmautotel import prompts
from llmautotel.dialogue import GUIDANCE_MARK, DialogueManager
from llmautotel.wecom import service


class SalesChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.settings = service.AppSettings()
        self.settings.conversation.mode = "sales"
        self.settings.knowledge.store.dealer_name = "样例店"
        self.settings.wecom.custom_instructions = "遵守样例门店约定"
        self.store = AsyncMock()
        self.store.get_settings.return_value = self.settings
        self.bot = service.WeComService(self.store)

    async def turn(self, text: str, reply: str = "好的", reset: bool = False) -> tuple[str, str]:
        with patch.object(service, "generate_wecom_reply", new_callable=AsyncMock) as model:
            model.return_value = (reply, None)
            await self.bot.simulate_reply(conversation="样例", text=text, reset=reset)
        messages = model.await_args.args[1]
        self.assertEqual(messages[-1], {"role": "user", "content": text})
        self.assertEqual(sum(m["role"] == "system" for m in messages), 1)
        system, mark, guidance = messages[0]["content"].partition(GUIDANCE_MARK)
        self.assertTrue(mark)
        self.assertIn("遵守样例门店约定", system)
        self.assertIn("样例店", system)
        self.assertIn("不冒充真人", system)
        self.assertNotIn("尚未获取", guidance)
        return system, guidance

    async def test_opening_then_follow_up_on_two_new_details(self) -> None:
        intro, opening = await self.turn("你是谁", "您好，我是样例店的小程。")
        self.assertIn("不反问", opening)
        self.assertNotIn("业务知识库", intro)
        self.assertNotIn("门店目标", intro)
        _, next_turn = await self.turn("我姓陈，想换车", "现在这车哪儿不够用？")
        self.assertIn("不加先生", next_turn)
        self.assertIn("新线索", next_turn)
        _, family = await self.turn("二胎了，后排挤")
        self.assertIn("顺着细节再问", family)
        self.assertNotIn("初次接话", family)
        self.store.save_call.assert_not_called()
        self.assertFalse(self.bot._sessions)

    async def test_source_after_intro_stays_in_context_without_pitch(self) -> None:
        await self.turn("你是谁", "您好，我是样例店的小程。")
        explanation = "这是店里的微信，最早怎么加上的我还真不清楚。"
        system, guidance = await self.turn("在那加我的", explanation)
        self.assertIn("联系方式的来路", system)
        self.assertIn("不要推断公司分配", system)
        self.assertNotIn("业务知识库", system)
        self.assertIn("不反问", guidance)
        session = next(iter(self.bot._sim_sessions.values()))
        self.assertEqual(len(session.record.transcript), 4)
        self.assertEqual(session.record.transcript[-1].text, explanation)
        system, _ = await self.turn("我想换车，家里地库特别窄")
        self.assertIn("业务知识库", system)
        self.store.save_call.assert_not_called()

    def test_only_standalone_questions_get_a_contact_response(self) -> None:
        for text in ("在哪加我的", "在那加我的？", "你从哪儿加的我", "你怎么有我微信的"):
            self.assertEqual(prompts.wecom_contact_topic(text), "source", text)
        self.assertEqual(prompts.wecom_contact_topic("你谁啊，怎么有我微信的"), "both")
        self.assertEqual(prompts.wecom_contact_topic("你是真人吗"), "ai")
        self.assertEqual(prompts.wecom_contact_topic("你加我干嘛"), "purpose")
        self.assertEqual(prompts.wecom_contact_topic("加我干吗呀"), "purpose")
        self.assertEqual(prompts.wecom_contact_topic("谁给你我的电话"), "phone")
        self.assertEqual(prompts.wecom_contact_topic("我们之前聊过吗"), "known")
        for text in (
            "在那加我的\n3系多少钱",
            "我在哪加我的车险",
            "在哪加我的，别联系了",
            "你好，转人工",
        ):
            self.assertFalse(prompts.wecom_contact_topic(text), text)

    def test_no_assumption_about_how_contact_began(self) -> None:
        intro = "您好，我是样例店的小程。"
        clean = prompts.check_wecom_contact_reply
        reply = clean("both", intro + "可能是之前看车时留下的电话。")
        self.assertTrue(reply.startswith(intro))
        self.assertNotIn("留下", reply)
        self.assertNotIn("公司", clean("source", "公司分给我的。"))
        self.assertNotIn("之前没聊过", clean("known", "咱们之前没聊过。"))
        self.assertEqual(
            clean(
                "purpose",
                "我也没主动加您。这个微信负责解答看车的问题。您要是不想收到消息，跟我说一声。",
            ),
            "这个微信负责解答看车的问题。",
        )
        self.assertEqual(
            clean("purpose", "这个号是店里的咨询微信。具体怎么加上的，我没法确认。"),
            "这个号是店里的咨询微信。",
        )
        grounded = "这是店里的微信，怎么加上的我不清楚。"
        self.assertEqual(clean("source", grounded), grounded)

    async def test_compound_and_stop_requests_take_priority(self) -> None:
        system, _ = await self.turn("怎么有我的微信？\n想看看3系")
        self.assertIn("业务知识库", system)
        _, instruction = await self.turn("你在哪加我的？别再联系我了")
        self.assertIn("停止联系", instruction)

    async def test_sticker_and_stock(self) -> None:
        _, greeting = await self.turn("（客户发来一个表情）")
        self.assertIn("只收到表情", greeting)
        regular, _ = await self.turn("地库不好停")
        stock, _ = await self.turn("有白色现车吗", reset=True)
        self.assertNotIn("若只有颜色或时间", regular)
        self.assertIn("若只有颜色或时间", stock)

    def price_settings(self) -> service.AppSettings:
        body = self.settings.model_dump()
        body["knowledge"]["store"]["brand"] = "宝马"
        body["knowledge"]["models"] = [
            {"name": "宝马3系", "store_price": "22.6万元", "trims": ["325Li M运动套装"]},
            {"name": "宝马X5"},
            {"name": "宝马iX"},
        ]
        return service.AppSettings.model_validate(body)

    def test_wecom_catalog_hides_dealer_numbers_without_mutating_the_store(self) -> None:
        settings = self.price_settings()
        system = prompts.sales_system_prompt(settings, channel="wecom")
        self.assertIn("325Li M运动套装27.8万元", system)
        self.assertIn("325i M运动套装25.8万元", system)
        self.assertNotIn("22.6万元", system)
        self.assertIn("22.6万元", prompts.sales_system_prompt(settings, channel="phone"))
        settings.knowledge.models[0].guide_price = "新款测试版29.9万元"
        revised = prompts.sales_system_prompt(settings, channel="wecom")
        self.assertIn("新款测试版29.9万元", revised)
        self.assertNotIn("325Li M运动套装27.8万元", revised)

    def test_price_checks_preserve_msrp_and_normal_non_price_replies(self) -> None:
        settings = self.price_settings()
        for reply in (
            "325Li M运动套装指导价是27.8万元，店里有优惠。",
            "3系指导价25.8万起。",
            "X5 40Li M运动曜夜套装指导价 67.8 万。",
            "iX xDrive40 的指导价是746,900元。",
            "您一年开两万公里吗？",
            "后排坐3个人，还是得带着座椅试试。",
            "店里有优惠，具体到店聊。",
        ):
            self.assertEqual(prompts.check_wecom_price_reply(settings, reply, "多少钱"), reply)

    def test_price_checks_reject_nonpublic_quotes(self) -> None:
        settings = self.price_settings()
        for reply in (
            "指导价27.8万，能省5万。",
            "指导价22.8万元。",
            "优惠三万。",
            "给您打八折。",
            "落地大概23到25万。",
            "全款25.8万。",
            "裸车220000。",
            "月供3800元。",
            "优惠12%。",
            "指导价27.8万，优惠后25.8万。",
            "可以省8个点。",
            "按您说的22万全包可以谈。",
            "首付3成月供3500。",
            "现金价23w。",
        ):
            self.assertNotEqual(prompts.check_wecom_price_reply(settings, reply, "多少钱"), reply)

    def test_after_price_sales_questions_are_preserved(self) -> None:
        settings = self.price_settings()
        for followup in (
            "您大概什么时候用上车？",
            "您落地预算大概多少？",
            "平时通勤多吗？",
            "周末方便来试驾吗？",
            "您看的是哪个版本？",
        ):
            reply = "325Li M运动套装指导价27.8万元，店里有优惠，具体到店聊。" + followup
            self.assertEqual(prompts.check_wecom_price_reply(settings, reply, "现在什么价"), reply)

    async def test_quote_retains_sales_goals(self) -> None:
        self.settings.sales.goal = "样例购车目标"
        system, hint = await self.turn("325Li现在什么价")
        self.assertIn("样例购车目标", system)
        self.assertIn("什么时候想用上车", hint)
        self.assertIn("主动邀约试驾", hint)
        self.assertIn("维护长期关系", hint)
        self.assertNotIn("不问购车时间", hint)

    def test_other_quotes_and_mileage_are_not_customer_budgets(self) -> None:
        for text in ("别家22万全包，能做吗", "一年开两万公里", "现在优惠3万吗？"):
            dialogue = DialogueManager(self.settings, channel="wecom")
            dialogue.observe("user", text)
            self.assertFalse(dialogue.profile.confirmed_value("budget"), text)
        dialogue.observe("user", "别家报了22万，我的预算是25万")
        self.assertIn("25", str(dialogue.profile.confirmed_value("budget")))

    def test_budget_and_competitor_quote_do_not_erase_recommendations(self) -> None:
        settings = self.price_settings()
        advice = "接孩子我会先看3系长轴版。周末方便带家人来试驾吗？"
        draft = "您预算30万，" + advice
        self.assertEqual(
            prompts.check_wecom_price_reply(settings, draft, "主要接娃，推荐哪台？"), advice
        )
        draft = "X5指导价59.8万起，3系25.8万起。" + advice
        self.assertEqual(prompts.check_wecom_price_reply(settings, draft, "X5和3系怎么选"), advice)
        draft = "想要动力，可以看330Li指导价30.8万，不过会超一些。" + advice
        self.assertEqual(prompts.check_wecom_price_reply(settings, draft, "家用选哪个"), advice)
        draft = "我建议先试3系长轴版，325Li指导价27.8万元。后排可以带孩子试坐。"
        self.assertEqual(
            prompts.check_wecom_price_reply(settings, draft, "接娃推荐哪款？"),
            "我建议先试3系长轴版。后排可以带孩子试坐。",
        )

    async def test_declined_visit_is_not_rescheduled(self) -> None:
        _, hint = await self.turn("周末没时间，先不去了")
        self.assertIn("不提改期", hint)
        self.assertNotIn("愿意就顺着问一个合适的时段", hint)

    async def test_casual_address_in_chat_and_short_greetings(self) -> None:
        address, hint = await self.turn("叫我哥就行", "好的哥")
        self.assertIn("好的哥", address)
        self.assertNotIn("业务知识库", address)
        self.assertIn("不反问", hint)
        contact, hint = await self.turn("在吗", "在呢")
        self.assertIn("在呢", contact)
        self.assertIn("没说过怎么称呼就省掉", contact)
        self.assertIn("不反问", hint)
        self.assertNotIn("好的哥", prompts.sales_system_prompt(self.settings, channel="phone"))
        self.assertEqual(service._reply_parts("好嘞王姐"), ("好嘞王姐",))

    async def test_casual_tone_keeps_customer_questions_and_boundaries(self) -> None:
        sales, hint = await self.turn("哥，3系多少钱")
        self.assertIn("别反过来照搬", sales)
        self.assertIn("别把他喊你的称呼用回他身上", hint)
        self.assertIn("问价先报对应指导价", hint)
        self.assertIn("先回答实际问题", hint)
        _, close = await self.turn("谢谢，我先忙去了")
        self.assertIn("短短一句就够了", close)
        _, stop = await self.turn("别再联系了")
        self.assertIn("停止联系", stop)
        self.assertNotIn("短短一句就够了", stop)

    def test_only_standalone_acknowledgements_get_short_prompts(self) -> None:
        classify = prompts.wecom_contact_topic
        self.assertEqual(classify("叫我哥就行"), "address")
        self.assertEqual(classify("您喊我王姐就好"), "address")
        self.assertEqual(classify("谢谢啊，先这样"), "thanks")
        self.assertEqual(classify("我先开个会，晚点聊"), "pause")
        for text in (
            "哥，3系多少钱",
            "谢谢，那优惠呢",
            "喊我王姐就好\n有现车吗",
            "我在开车，晚点能去试驾吗",
            "叫我去试驾",
            "别叫我哥",
            "谢谢，别再联系了",
        ):
            self.assertFalse(classify(text), text)

    async def test_unconfirmed_surname_is_not_carried_into_a_later_farewell(self) -> None:
        await self.turn("我姓陈，想换车", "陈哥好，您现在开什么车？")
        await self.turn("我有事，先忙去了", "好嘞陈哥，您先忙")
        session = next(iter(self.bot._sim_sessions.values()))
        replies = [e.text for e in session.record.transcript if e.role == "assistant"]
        self.assertEqual(replies, ["您现在开什么车？", "您先忙"])
        await self.turn("叫我陈哥就行", "好的陈哥")
        self.assertEqual(session.record.transcript[-1].text, "好的陈哥")

    async def test_short_turns_open_a_topic_without_overriding_source_question(self) -> None:
        await self.turn("你是谁", "我是样例店的小程。")
        _, store = await self.turn("啥店", "在金港那边，您以前去过吗？")
        self.assertIn("主动接一个轻松的小话题", store)
        _, source = await self.turn("你咋加到我的", "这是店里的微信，具体怎么加上的我还真不清楚。")
        self.assertIn("不反问", source)
        _, hint = await self.turn("哦哦")
        self.assertIn("主动找一个轻松的话题", hint)

    async def test_preview_uses_same_message_boundaries_as_delivery(self) -> None:
        parts = ["店里有优惠，具体能谈到多少要看车型和到店政策。", "您大概打算什么时候把车用上？"]
        reply = "\n".join(parts)
        with patch.object(service, "generate_wecom_reply", new_callable=AsyncMock) as model:
            model.return_value = (reply, None)
            out = await self.bot.simulate_reply(conversation="样例", text="有优惠吗")
        self.assertEqual(out["reply"], reply)
        self.assertEqual(out["parts"], parts)
        self.assertEqual(out["message_count"], 3)

    def test_short_and_indivisible_messages_are_not_split(self) -> None:
        for text in ("行，您先忙。", "请看这里 https://example.test/" + "a" * 50, "车" * 120):
            self.assertEqual(service._reply_parts(text), (text,))
        first = "325Li M运动套装指导价是27.8万元，店里有优惠。"
        last = "您打算什么时候用上车？"
        self.assertEqual(service._reply_parts(first + last), (first, last))

    async def test_quoted_competitor_amount_not_echoed_by_service(self) -> None:
        self.store.get_settings.return_value = self.price_settings()
        await self.turn("别家22万全包能做吗", "那边22万全包是全款吗？")
        session = next(iter(self.bot._sim_sessions.values()))
        self.assertNotIn("22万", session.record.transcript[-1].text)

    def test_strip_only_an_unconfirmed_salutation(self) -> None:
        clean = service._strip_guessed_title
        for prefix in ("陈先生，", "陈您好，", "老陈，", "陈，"):
            self.assertEqual(clean("我姓陈，想换车", prefix + "您想换哪款？"), "您想换哪款？")
        for prefix in ("陈先生", "陈哥您", "陈姐", "陈总"):
            self.assertEqual(clean("我姓陈", prefix + "想换哪款？"), "您想换哪款？")
        for customer, response in [
            ("我姓陈，叫我老陈", "老陈，周末来吗？"),
            ("免贵姓陈", "您说的是陈先生之前看的那台吗？"),
            ("我姓陈，想换车", "陈列区在一楼。"),
            ("我姓欧阳", "欧阳，您说。"),
        ]:
            self.assertEqual(clean(customer, response), response)

    def test_in_person_offer_does_not_replace_practical_advice(self) -> None:
        clean = service._strip_personal_visit_offer
        advice = "试车时找个相似的窄车位倒一把。"
        self.assertEqual(clean(advice + "您周末来店里，我陪您专门试试这个？"), advice)
        self.assertIn("只能在线", clean("我带您试驾。"))
        for reply in ("您可以请家人陪您试车。", "我不能陪您试驾。", "您想什么时候试车？"):
            self.assertEqual(clean(reply), reply)

    async def test_handoff_and_opt_out_override_sales(self) -> None:
        for text, expected in [
            ("你好，想找个人工聊", "不问购车信息"),
            ("你是真人吗？\n帮我转人工", "不问购车信息"),
            ("别再联系我了", "停止联系"),
        ]:
            with self.subTest(text=text):
                _, instruction = await self.turn(text, reset=True)
                self.assertIn(expected, instruction)
                self.assertNotIn("初次接话", instruction)
                self.assertNotIn("顺着", instruction)

    async def test_identity_is_not_a_handoff_even_when_saved(self) -> None:
        await self.turn("你是真人吗？", "我是店里的 AI 购车顾问。")
        _, instruction = await self.turn("想看看车")
        self.assertIn("接着当前话题", instruction)
        session = next(iter(self.bot._sim_sessions.values()))
        await self.bot._persist_session(session)
        self.assertFalse(session.dialogue.profile.needs_human)
        self.assertEqual(session.record.transcript[0].text, "你是真人吗？")
        self.store.save_call.assert_awaited_once()

    def test_phone_and_consultation_are_separate(self) -> None:
        self.assertNotIn("小程", prompts.sales_system_prompt(self.settings, channel="phone"))
        phone = DialogueManager(self.settings, channel="phone")
        self.assertNotIn("顺着它问", phone.guidance())
        self.settings.conversation.mode = "consultation"
        self.assertNotIn("小程", service._build_system_prompt(self.settings))
        consult = DialogueManager(self.settings, channel="wecom")
        self.assertNotIn("顺着它问", consult.guidance())


if __name__ == "__main__":
    unittest.main()
