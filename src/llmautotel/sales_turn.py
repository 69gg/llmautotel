"""实时销售通话的结束条件。只检查客户已说完的话，不从销售话术推断意愿。"""

import re

from llmautotel.knowledge import StoreInfo
from llmautotel.profile import PURCHASE_ALREADY_RE, requests_no_contact

_WEAK = re.compile(
    r"(?:近期|最近|暂时|目前|这阵子|现在)?(?:没(?:有)?(?:购车计划|打算(?:买车|换车|购车)?|计划|需求)|"
    r"不(?:打算|考虑|准备)(?:买车|购车|换车)?)(?:了|啊|吧)?$"
)
_EXIT = re.compile(r"(?:快点?挂|请挂断|挂了吧|我挂了|结束通话|不想聊|不聊了|再见|就这样吧)")
_DRIVING = re.compile(
    r"(?:我|正在|正|现在|这会儿)(?:正在|在|正)?(?:开车|开着车|驾驶)(?:呢|中|啊|不方便|$)"
)
_BUSY = re.compile(r"开会|陪孩子|吃饭|不方便接|在忙")
_ACK = re.compile(r"(?:嗯|哦|啊|都行吧?|行吧?|好吧?)+$")
_QUESTION = re.compile(r"多少|怎么|什么|哪[款个里]|能不能|还想|再问|想问|别挂|不要挂|吗|么")


def played_closing(expected: str, spoken: str) -> bool:
    """分句合成会附加空白，只接受完整的告别。"""
    return bool(expected) and "".join(expected.split()) == "".join(spoken.split())


def sales_closing(lines: list[str], store: StoreInfo) -> str:
    """返回一句待播放的告别。空字符串让语音模型按原流程回答。"""
    turns = [re.sub(r"[\s，。！、？,…!?~.]", "", s) for s in lines if s.strip()]
    if not turns:
        return ""
    latest = turns[-1]
    if requests_no_contact(latest):
        if "投诉" in latest:
            channel = f"门店电话是{store.phone}" if store.phone else "您可通过品牌官方客服反馈"
            return f"抱歉打扰了，我们停止营销联系。{channel}，再见。"
        return "抱歉打扰您了，我会登记不再联系您，再见。"
    if re.search(
        r"(?:我是|这里是|由).{0,8}(?:智能助理|语音助手|电话助理|智能秘书|代接助手)", latest
    ):
        dealer = store.store_name or store.dealer_name or "汽车门店"
        return f"您好，这里是{dealer}，来电是想了解购车需求，麻烦转达机主，谢谢再见。"
    if _DRIVING.search(latest):
        return "您注意行车安全，等您方便时再联系，先不打扰了，再见。"
    if re.search(r"(?:修车|维修|售后|保养).{0,10}被坑|我要投诉|投诉你们", latest):
        return "很抱歉给您带来不好的体验，我会记录您的反馈，请人工客服跟进，再见。"
    if _QUESTION.search(latest):
        return ""
    if (
        len(turns) > 1
        and _BUSY.search(turns[-2])
        and re.search(r"点|周[一二三四五六日天]|明天|下午|晚上|上午", latest)
    ):
        return "好的，回访时间我记下了，您先忙，再见。"
    if _EXIT.search(latest) or re.fullmatch(r"(?:不用了|不需要|不想了解|没兴趣)(?:谢谢)?", latest):
        return "好的，不打扰您了，再见。"
    if PURCHASE_ALREADY_RE.search(latest) and not re.search(
        r"还要|再买|再看|换车|置换|但是", latest
    ):
        return "恭喜您提车，以后有售后问题欢迎咨询，祝您用车愉快，再见。"
    if len(turns) > 1 and (
        (_WEAK.search(turns[-2]) and (_WEAK.search(latest) or re.fullmatch(r"(?:不了)+", latest)))
        or (_ACK.fullmatch(turns[-2]) and _ACK.fullmatch(latest))
    ):
        return "行，那就先不打扰您了，祝您生活愉快，再见。"
    return ""
