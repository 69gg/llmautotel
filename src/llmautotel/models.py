"""应用配置和公开响应；密钥从不进入公开模型。"""

from collections.abc import Mapping
from datetime import date
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    ValidationInfo,
    field_validator,
)

from llmautotel.knowledge import KnowledgeSettings
from llmautotel.lead import LeadInfo
from llmautotel.outbound import OutboundSettings
from llmautotel.phone_prompts import PhonePrompts
from llmautotel.sop import SopWorkbench, dealer_sop_graph
from llmautotel.telephony.settings import TelephonySettings
from llmautotel.wecom.settings import WeComSettings


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


SalesStyle = Literal["conversational", "direct"]


class SalesSettings(StrictModel):
    phone_prompts: PhonePrompts = Field(default_factory=PhonePrompts)
    style: SalesStyle = "conversational"
    goal: str = ""
    product_info: str = ""
    instructions: str = ""
    opening: str = ""


ConversationMode = Literal["consultation", "sales"]


class ConversationSettings(StrictModel):
    mode: ConversationMode = "consultation"


class ConsultationSettings(StrictModel):
    product_info: str = ""
    instructions: str = ""
    opening: str = ""


class ProviderSettings(StrictModel):
    base_url: str = ""
    model: str = ""
    api_key: SecretStr | None = None
    timeout_seconds: float = Field(default=30, ge=1, le=300)

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return value
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("API 地址须使用 http 或 https")
        try:
            parsed.port
        except ValueError:
            raise ValueError("API 地址中的端口须为有效数字，范围为 0 至 65535") from None
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("API 地址不能包含凭据、查询参数或片段；请单独填写密钥")
        return value


class ASRSettings(ProviderSettings):
    protocol: Literal["openai", "mimo", "deepseek"] = "openai"
    language: str = "zh"

    @field_validator("language")
    @classmethod
    def validate_language(cls, value: str, info: ValidationInfo) -> str:
        from pipecat.transcriptions.language import Language

        value = value.strip()
        if info.data.get("protocol") == "deepseek" and value == "auto":
            return value
        if info.data.get("protocol") == "mimo":
            if value not in {"auto", "zh", "en"}:
                raise ValueError("MiMo 识别语言须为 auto、zh 或 en")
            return value
        try:
            Language(value)
        except ValueError:
            raise ValueError("识别语言须为支持的语言代码，例如 zh 或 en") from None
        return value


class LLMSettings(ProviderSettings):
    thinking: Literal["enabled", "disabled"] | None = None
    reasoning_effort: Literal["none", "low", "medium", "high", "max"] | None = None


class TTSSettings(ProviderSettings):
    protocol: Literal["openai", "mimo", "deepseek"] = "openai"
    voice: str = ""
    sample_rate: int = Field(default=24000, ge=8000, le=96000)
    instructions: str = Field(default="", max_length=2000)
    streaming_input: bool = True

    @field_validator("sample_rate")
    @classmethod
    def validate_sample_rate(cls, value: int, info: ValidationInfo) -> int:
        if info.data.get("protocol") in {"mimo", "deepseek"} and value != 24000:
            raise ValueError("MiMo 和 DeepSeek PCM 输出采样率须为 24000 Hz")
        return value

    @field_validator("voice")
    @classmethod
    def validate_voice(cls, value: str, info: ValidationInfo) -> str:
        if info.data.get("protocol") == "deepseek" and value not in {"", "stella", "tide"}:
            raise ValueError("DeepSeek 音色须为 stella、tide 或留空使用服务默认")
        return value


CloudRealtimeProvider = Literal["qwen_realtime", "glm_realtime", "step_realtime", "baidu_realtime"]
ComparisonPipeline = Literal["gpu", "seed_realtime"]
VoicePipeline = CloudRealtimeProvider | Literal["local"] | ComparisonPipeline


class RealtimeModelSettings(StrictModel):
    model: str = Field(default="", max_length=128)
    voice: str = Field(default="", max_length=128)


class VoiceSettings(StrictModel):
    pipeline: VoicePipeline = "local"
    seed_realtime_voice: str = Field(default="zh_female_vv_jupiter_bigtts", min_length=1)
    realtime: dict[CloudRealtimeProvider, RealtimeModelSettings] = Field(default_factory=dict)
    playback_speed: float = Field(default=1.0, ge=0.8, le=1.5)
    ambient_noise_enabled: bool = True
    ambient_noise_level: float = Field(default=0.014, ge=0.0, le=0.2)
    vad_start_seconds: float = Field(default=0.1, ge=0.05, le=1)
    vad_stop_seconds: float = Field(default=0.3, ge=0.1, le=3)
    vad_confidence: float = Field(default=0.7, gt=0, lt=1)
    response_chunking: Literal["first_clause", "sentence"] = "first_clause"
    first_clause_min_chars: int = Field(default=8, ge=4, le=40)
    response_target_ms: int = Field(default=1000, ge=100, le=10000)
    gender_detection_enabled: bool = True
    gender_service_url: str = "http://127.0.0.1:8766"
    gender_sample_seconds: float = Field(default=2.0, ge=1.0, le=5.0)
    gender_min_confidence: float = Field(default=0.6, ge=0.5, le=1.0)


class AppSettings(StrictModel):
    # 仅浏览器试呼固定政策有效期的计算日期，不允许从设置接口改写。
    _knowledge_date: date | None = PrivateAttr(default=None)
    conversation: ConversationSettings = Field(default_factory=ConversationSettings)
    consultation: ConsultationSettings = Field(default_factory=ConsultationSettings)
    sales: SalesSettings = Field(default_factory=SalesSettings)
    asr: ASRSettings = Field(default_factory=ASRSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    tts: TTSSettings = Field(default_factory=TTSSettings)
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    telephony: TelephonySettings = Field(default_factory=TelephonySettings)
    wecom: WeComSettings = Field(default_factory=WeComSettings)
    knowledge: KnowledgeSettings = Field(default_factory=KnowledgeSettings)
    outbound: OutboundSettings = Field(default_factory=OutboundSettings)
    sop: SopWorkbench = Field(default_factory=dealer_sop_graph)
    # 仅随单通电话的配置副本传入；全局设置里始终为空，不会被保存。
    lead: LeadInfo | None = None

    @property
    def active_conversation(self) -> SalesSettings | ConsultationSettings:
        return self.sales if self.conversation.mode == "sales" else self.consultation

    def public(self) -> dict[str, Any]:
        result = self.model_dump(
            mode="json",
            exclude={
                "asr": {"api_key"},
                "llm": {"api_key"},
                "tts": {"api_key"},
                "wecom": {"api_token"},
            },
        )
        for stage in ("asr", "llm", "tts"):
            provider = getattr(self, stage)
            result[stage]["api_key_set"] = bool(
                provider.api_key and provider.api_key.get_secret_value()
            )
        result["telephony"] = self.telephony.public()
        result["wecom"] = self.wecom.public()
        return result

    def private(self) -> dict[str, Any]:
        result = self.model_dump(mode="json")
        for stage in ("asr", "llm", "tts"):
            provider = getattr(self, stage)
            result[stage]["api_key"] = (
                provider.api_key.get_secret_value() if provider.api_key else None
            )
        result["telephony"] = self.telephony.private()
        result["wecom"] = self.wecom.private()
        return result

    def missing_conversation_fields(self) -> list[str]:
        missing: list[str] = []
        if self.conversation.mode == "sales" and not self.sales.goal.strip():
            missing.append("销售目标")
        if not self.active_conversation.product_info.strip():
            missing.append("产品资料")
        return missing

    def missing_call_fields(self) -> list[str]:
        missing = self.missing_conversation_fields()
        if self.voice.pipeline not in {"local", "gpu"}:
            return missing
        for stage, label in (("asr", "ASR"), ("llm", "LLM"), ("tts", "TTS")):
            provider = getattr(self, stage)
            if not provider.base_url:
                missing.append(f"{label} API 地址")
            if getattr(provider, "protocol", None) != "deepseek" and not provider.model.strip():
                missing.append(f"{label} 模型")
        if self.tts.protocol != "deepseek" and not self.tts.voice.strip():
            missing.append("TTS 音色")
        return missing


class TranscriptEntry(StrictModel):
    role: Literal["user", "assistant"]
    text: str
    timestamp: str
    interrupted: bool = False


class LatencyPart(StrictModel):
    stage: str
    duration_ms: float = Field(ge=0)


class TurnLatency(StrictModel):
    sequence: int = Field(ge=1)
    kind: Literal["opening", "reply"]
    timestamp: str
    total_ms: float = Field(ge=0)
    target_ms: int = Field(ge=100)
    parts: list[LatencyPart] = Field(default_factory=list)
    basis: Literal["pipeline", "seed_realtime", "cloud_realtime"] = "pipeline"
    streaming_asr_ms: float | None = Field(default=None, ge=0)


class TokenUsage(StrictModel):
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    audio_input_seconds: float = Field(default=0.0, ge=0)
    audio_output_seconds: float = Field(default=0.0, ge=0)

    def add(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            audio_input_seconds=round(self.audio_input_seconds + other.audio_input_seconds, 1),
            audio_output_seconds=round(self.audio_output_seconds + other.audio_output_seconds, 1),
        )


def parse_usage_payload(payload: Mapping[str, Any] | None) -> TokenUsage | None:
    """兼容 OpenAI ChatCompletion 与 Realtime API 的用量字段。"""
    if not isinstance(payload, Mapping):
        return None

    def _non_neg_int(key: str) -> int:
        value = payload.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
        return 0

    prompt = _non_neg_int("prompt_tokens") or _non_neg_int("input_tokens")
    completion = _non_neg_int("completion_tokens") or _non_neg_int("output_tokens")
    total = _non_neg_int("total_tokens") or (prompt + completion)
    if prompt == 0 and completion == 0 and total == 0:
        return None
    return TokenUsage(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)


COMPARISON_FIELDS = ("conversation", "sales", "consultation", "knowledge", "sop", "voice", "lead")


class CallRecord(StrictModel):
    id: str
    compare_with: str | None = None
    knowledge_date: date | None = None
    started_at: str
    ended_at: str | None = None
    status: Literal["connecting", "active", "ended", "failed"] = "connecting"
    end_reason: str | None = None
    account: str = ""
    settings: dict[str, Any]
    transcript: list[TranscriptEntry] = Field(default_factory=list)
    latencies: list[TurnLatency] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    channel: Literal["browser", "telephone", "wecom"] = "browser"
    direction: Literal["inbound", "outbound"] | None = None
    caller: str | None = None
    provider: Literal["asterisk", "freeswitch", "aliyun", "tencent", "wecomplease"] | None = None
    destination: str | None = None
    remote_id: str | None = None
    state: str = "connecting"
    customer_gender: str = ""

    @property
    def can_compare(self) -> bool:
        return (
            self.channel == "browser"
            and self.status == "ended"
            and bool(self.ended_at)
            and self.settings.get("voice", {}).get("pipeline") in {"gpu", "seed_realtime"}
            and all(field in self.settings for field in COMPARISON_FIELDS)
        )
