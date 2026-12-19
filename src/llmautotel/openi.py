"""为自部署语音单独装配模型，保留业务文本服务和旧版三接口配置。"""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from llmautotel.models import AppSettings, ASRSettings, LLMSettings, TTSSettings


class OpenIVoice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    base_url: str = Field(min_length=1)
    api_key: SecretStr = Field(min_length=1)
    asr_model: str = Field(min_length=1)
    llm_model: str = Field(min_length=1)
    service_tts_model: str = Field(min_length=1)
    service_voice: str = Field(min_length=1)

    def apply(self, settings: AppSettings) -> AppSettings:
        # 只有业务端的 WebSocket 连接使用令牌。GPU 内部直接调用内存模型。
        return settings.model_copy(
            update={
                "asr": ASRSettings(base_url=self.base_url, model=self.asr_model),
                "llm": LLMSettings(
                    base_url=self.base_url,
                    model=self.llm_model,
                    api_key=self.api_key,
                    thinking="disabled",
                ),
                "tts": TTSSettings(
                    base_url=self.base_url,
                    model=self.service_tts_model,
                    voice=self.service_voice,
                ),
            }
        )


def resolve_voice_settings(settings: AppSettings, data_dir: Path) -> AppSettings:
    if settings.voice.pipeline != "gpu":
        return settings
    try:
        profile = OpenIVoice.model_validate_json((data_dir / "openi.json").read_bytes())
        return profile.apply(settings)
    except FileNotFoundError:
        # 旧部署把三个服务指向同一个根地址。混合配置不能把语音误发给文本服务。
        if (
            settings.asr.base_url == settings.llm.base_url == settings.tts.base_url
            and settings.llm.base_url
            and settings.llm.api_key
        ):
            return settings
        raise ValueError("请先配置启智 OpenI 语音服务。") from None
    except (OSError, ValueError):
        raise ValueError("无法读取启智 OpenI 语音配置，请检查 openi.json。") from None
