"""企业微信文本对话的 OpenAI / DeepSeek 兼容大模型调用。

严格遵循约定：
- 绝不传递 max_tokens / max_completion_tokens（不截断输出长度）。
- 兼容 DeepSeek 思考/推理参数（reasoning_effort、extra_body.thinking），
  并忽略 reasoning_content，仅将正式回复正文发给客户。
- 清理意外输出的 <think> 标签或 Markdown 符号，保证企业微信聊天体验自然。
"""

from __future__ import annotations

import re
from typing import Any

from openai import APITimeoutError, AsyncOpenAI, BadRequestError, DefaultAsyncHttpxClient, omit
from openai._models import FinalRequestOptions

from llmautotel.models import AppSettings, LLMSettings, TokenUsage, parse_usage_payload

_THINK_TAG_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_MD_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")


class WeComLLMError(RuntimeError):
    """对外脱敏的文本大模型调用异常，不包含 API Key 或上游敏感体。"""


class _WeComOpenAIClient(AsyncOpenAI):
    async def _prepare_options(self, options: FinalRequestOptions) -> FinalRequestOptions:
        options = await super()._prepare_options(options)
        if not self.api_key:
            options.headers = {**(options.headers or {}), "Authorization": omit}
        return options


def sanitize_wecom_reply(text: str) -> str:
    """去除思考标签与企微不渲染的 Markdown 粗体/标题标记，保留清晰纯文本。"""
    cleaned = _THINK_TAG_RE.sub("", text or "").strip()
    cleaned = _MD_HEADING_RE.sub("", cleaned)
    cleaned = _MD_BOLD_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _is_deepseek_endpoint(llm: LLMSettings) -> bool:
    host = llm.base_url.lower()
    model = llm.model.lower()
    return "deepseek" in host or model.startswith("deepseek")


def build_wecom_chat_kwargs(
    llm: LLMSettings,
    messages: list[dict[str, str]],
) -> dict[str, Any]:
    """构造 OpenAI / DeepSeek 兼容请求参数；绝不设置 max_tokens。"""
    kwargs: dict[str, Any] = {
        "model": llm.model.strip(),
        "messages": messages,
        "stream": False,
    }
    extra_body: dict[str, Any] = {}
    if llm.reasoning_effort is not None:
        kwargs["reasoning_effort"] = llm.reasoning_effort
    if llm.thinking is not None:
        extra_body["thinking"] = {"type": llm.thinking}
    if extra_body:
        kwargs["extra_body"] = extra_body
    return kwargs


async def generate_wecom_reply(
    settings: AppSettings,
    messages: list[dict[str, str]],
    *,
    client: AsyncOpenAI | None = None,
) -> tuple[str, TokenUsage | None]:
    """调用文本 LLM 生成单轮企业微信回复，返回 (正文, TokenUsage)。"""
    llm = settings.llm
    if not llm.base_url.strip() or not llm.model.strip():
        raise WeComLLMError("未配置文本大模型 API 地址或模型名称")
    api_key = llm.api_key.get_secret_value().strip() if llm.api_key is not None else ""
    owns_client = client is None
    http_client = DefaultAsyncHttpxClient(timeout=llm.timeout_seconds) if owns_client else None
    sdk_client = client or _WeComOpenAIClient(
        api_key=api_key or "no-key",
        base_url=llm.base_url.strip(),
        http_client=http_client,
        timeout=llm.timeout_seconds,
        max_retries=0,
    )
    if owns_client and not api_key:
        sdk_client.api_key = ""

    kwargs = build_wecom_chat_kwargs(llm, messages)
    try:
        try:
            completion = await sdk_client.chat.completions.create(**kwargs)
        except BadRequestError as exc:
            # 兼容部分 DeepSeek / OpenAI 兼容模型不接受 reasoning_effort 或 extra_body.thinking
            has_extra = "reasoning_effort" in kwargs or "extra_body" in kwargs
            if _is_deepseek_endpoint(llm) and has_extra:
                fallback_kwargs = {
                    "model": kwargs["model"],
                    "messages": kwargs["messages"],
                    "stream": False,
                }
                if "reasoning_effort" in kwargs and "extra_body" in kwargs:
                    fallback_kwargs["reasoning_effort"] = kwargs["reasoning_effort"]
                completion = await sdk_client.chat.completions.create(**fallback_kwargs)
            else:
                raise exc
    except APITimeoutError as exc:
        raise WeComLLMError("文本大模型请求超时") from exc
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        detail = f"（HTTP {status}）" if isinstance(status, int) else ""
        raise WeComLLMError(f"文本大模型请求失败{detail}") from exc
    finally:
        if owns_client:
            await sdk_client.close()

    choice = completion.choices[0] if getattr(completion, "choices", None) else None
    raw_content = getattr(getattr(choice, "message", None), "content", None) or ""
    reply = sanitize_wecom_reply(str(raw_content))
    usage_obj = getattr(completion, "usage", None)
    usage_dict = usage_obj.model_dump() if hasattr(usage_obj, "model_dump") else usage_obj
    usage = parse_usage_payload(usage_dict if isinstance(usage_dict, dict) else None)
    return reply, usage
