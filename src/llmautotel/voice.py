"""每通会话独立的 Pipecat 语音管线和已播放文字提交。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pipecat.adapters.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    EndFrame,
    Frame,
    LLMRunFrame,
    MetricsFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import LLMUsageMetricsData
from pipecat.observers.error_observer import ErrorEvent, ErrorObserver
from pipecat.observers.speaking_observer import SpeakingObserver, SpeechEvent, SpeechEventKind
from pipecat.observers.user_bot_latency_observer import LatencyBreakdown, UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    AssistantTurnStoppedMessage,
    LLMContextAggregatorPair,
    LLMUserAggregator,
    LLMUserAggregatorParams,
    UserTurnStoppedMessage,
)
from pipecat.processors.aggregators.llm_text_processor import LLMTextProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.processors.frameworks.rtvi import RTVIObserverParams, RTVIProcessor
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.turns.types import ProcessFrameResult
from pipecat.turns.user_start import BaseUserTurnStartStrategy
from pipecat.turns.user_stop import BaseUserTurnStopStrategy, SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_turn_controller import UserTurnController
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.workers.runner import WorkerRunner

from llmautotel.ambient import AmbientNoiseProcessor, attach_continuous_ambience
from llmautotel.conversation import InterruptedResponseContext
from llmautotel.dialogue import DialogueGuidance, DialogueManager
from llmautotel.gender import GenderResult, GenderServiceClient, GenderTap, gender_note
from llmautotel.hangup import HangupController
from llmautotel.latency import turn_latency
from llmautotel.models import AppSettings, TokenUsage, TurnLatency
from llmautotel.playback import SpeechPlaybackSpeed
from llmautotel.prompts import consultation_system_prompt, sales_system_prompt
from llmautotel.providers import ProviderServices, create_services
from llmautotel.sales_turn import played_closing
from llmautotel.speech import FirstClauseTextAggregator, SpeechTextGuard

if TYPE_CHECKING:
    from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

    from llmautotel.remote_voice import RemoteVoiceSession

TranscriptRole = Literal["user", "assistant"]

@dataclass
class VoiceCallbacks:
    """存储和会话管理由调用方负责，语音管线只提交事件。"""

    on_state: Callable[[str], Awaitable[None]]
    on_message: Callable[[TranscriptRole, str, bool, str], Awaitable[None]]
    on_error: Callable[[str], Awaitable[None]]
    on_latency: Callable[[TurnLatency], Awaitable[None]] | None = None
    on_usage: Callable[[TokenUsage], Awaitable[None]] | None = None
    on_gender: Callable[[str, float], Awaitable[None]] | None = None


class _UsageCapture(FrameProcessor):
    """捕获 Pipecat LLM 指标帧并汇总 token 用量。"""

    def __init__(self, on_usage: Callable[[TokenUsage], Awaitable[None]] | None) -> None:
        super().__init__()
        self._on_usage = on_usage

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if (
            self._on_usage is not None
            and direction == FrameDirection.DOWNSTREAM
            and isinstance(frame, MetricsFrame)
        ):
            for metric in frame.data:
                if isinstance(metric, LLMUsageMetricsData):
                    usage = TokenUsage(
                        prompt_tokens=max(0, metric.value.prompt_tokens),
                        completion_tokens=max(0, metric.value.completion_tokens),
                        total_tokens=max(0, metric.value.total_tokens),
                    )
                    if usage.prompt_tokens or usage.completion_tokens or usage.total_tokens:
                        await self._on_usage(usage)
        await self.push_frame(frame, direction)


class FinalTranscriptUserTurnStopStrategy(SpeechTimeoutUserTurnStopStrategy):
    """保留官方停顿计时，等待所有分段 HTTP ASR 最终结果（包括空结果）。"""

    def __init__(self) -> None:
        # VAD 已等待配置停顿，不再叠加官方默认 0.6 秒策略等待。
        super().__init__(user_speech_timeout=0.0, wait_for_transcript=True)
        self._pending_segments = 0

    async def process_frame(self, frame: Frame) -> ProcessFrameResult:
        # CompatibleSTTService 每个 VAD stop 恰有一个 final，且按 FIFO 返回。
        # 续说时保留计数，避免上一段迟到 final 提前结束尚在识别的后一段。
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            self._pending_segments += 1
        elif isinstance(frame, TranscriptionFrame) and frame.finalized:
            self._pending_segments = max(0, self._pending_segments - 1)
        return await super().process_frame(frame)

    async def _maybe_trigger_user_turn_stopped(self) -> None:
        # Pipecat 1.12.0 私有状态：P99 safety timer 不等于 HTTP final 到达。
        if self._pending_segments or not self._transcript_finalized:
            return
        if self._text:
            await super()._maybe_trigger_user_turn_stopped()
        elif not self._vad_user_speaking and self._user_speech_wait_done and self._stt_wait_done:
            # 官方 wait_for_transcript 会阻止空文本收尾；真实 empty final 可结束。
            await self.trigger_user_turn_stopped()


def sales_prompt(settings: AppSettings, *, auto_hangup: bool = True) -> str:
    """销售外呼提示词：由 prompts 模块按经销商 SOP 生成。"""
    return sales_system_prompt(settings, auto_hangup=auto_hangup, today=settings._knowledge_date)


def consultation_prompt(settings: AppSettings, *, auto_hangup: bool = True) -> str:
    """来电咨询提示词：答疑，不主动推销。"""
    return consultation_system_prompt(
        settings, auto_hangup=auto_hangup, today=settings._knowledge_date
    )


def conversation_prompt(settings: AppSettings, *, auto_hangup: bool = True) -> str:
    return (
        sales_prompt(settings, auto_hangup=auto_hangup)
        if settings.conversation.mode == "sales"
        else consultation_prompt(settings, auto_hangup=auto_hangup)
    )


def realtime_prompt(settings: AppSettings) -> str:
    """业务端为自部署与 Seed 编译同一份通话指令。"""
    return (
        conversation_prompt(settings, auto_hangup=False)
        + "\n仅在资料中有明确价格依据时，才可以确认车型符合客户预算。"
    )


class VoiceSession:
    """一通会话对应一份上下文、一组模型和一个管线，传输可注入。"""

    def __init__(
        self,
        connection: SmallWebRTCConnection | None,
        settings: AppSettings,
        callbacks: VoiceCallbacks,
        *,
        transport: BaseTransport | None = None,
        services_factory: Callable[[AppSettings], ProviderServices] | None = None,
        realtime_instructions: str | None = None,
        gender_client: GenderServiceClient | None = None,
    ) -> None:
        self._connection = connection
        self._transport = transport
        self._services_factory = services_factory or create_services
        self._remote_runtime: RemoteVoiceSession | None = None
        self._settings = settings.model_copy(deep=True)
        self._realtime_instructions = realtime_instructions
        self._callbacks = callbacks
        self._dialogue = DialogueManager(self._settings)
        self._worker: PipelineWorker | None = None
        self._user_aggregator: LLMUserAggregator | None = None
        self._services: ProviderServices | None = None
        self._conversation: InterruptedResponseContext | None = None
        self._reason: str | None = None
        self._state: str | None = None
        self._opened = False
        self._user_spoken = False
        self._error_reported = False
        self._customer_gender = ""
        self._gender = GenderTap(self._settings.voice, self._handle_gender, client=gender_client)

    async def _state_changed(self, state: str) -> None:
        if self._state == state or self._reason is not None:
            return
        self._state = state
        await self._callbacks.on_state(state)
        if self._worker is not None:
            await self._worker.rtvi.send_server_message({"type": "state", "state": state})

    async def _commit_message(
        self, role: TranscriptRole, text: str, interrupted: bool, timestamp: str
    ) -> None:
        if not text.strip() and not interrupted:
            return
        # 在向网页发送提交事件之前落库。空文本中断也保留，方便解释半句被舍弃。
        await self._callbacks.on_message(role, text, interrupted, timestamp)
        if self._worker is not None:
            await self._worker.rtvi.send_server_message(
                {
                    "type": "transcript",
                    "entry": {
                        "role": role,
                        "text": text,
                        "timestamp": timestamp,
                        "interrupted": interrupted,
                    },
                }
            )

    async def _fail(self, message: str, *, reason: str = "model_error") -> None:
        if self._error_reported or self._reason is not None:
            return
        self._error_reported = True
        self._reason = reason
        if self._user_aggregator is not None:
            # Pipecat 1.12.0 cancel 会运行用户缓存；故障时丢弃未完整识别回合。
            await self._user_aggregator.reset()
        await self._callbacks.on_error(message)
        if self._worker is not None:
            await self._worker.rtvi.send_server_message({"type": "error", "message": message})
            await self._worker.cancel(reason=reason)

    async def _open_conversation(self, source: RTVIProcessor | BaseTransport) -> None:
        if self._opened or self._reason is not None:
            return
        self._opened = True
        # ready 和音频事件可能交错；用户已经说话时直接响应用户，避免随后插入开场。
        if self._user_spoken or self._reason is not None or self._worker is None:
            return
        await self._state_changed("listening")
        if self._user_spoken or self._reason is not None:
            return
        opening = self._settings.active_conversation.opening.strip()
        if opening:
            await self._worker.queue_frame(TTSSpeakFrame(text=opening, append_to_context=True))
        elif self._realtime_instructions is None:
            await self._worker.queue_frame(LLMRunFrame())

    async def _handle_gender(self, result: GenderResult) -> None:
        """首次性别识别完成：上报结果，并把性别作为系统信息发给下一轮模型请求。"""
        if self._customer_gender or not gender_note(result.gender):
            return
        if self._callbacks.on_gender is not None:
            await self._callbacks.on_gender(result.gender, result.confidence)
        self.apply_customer_gender(result.gender)

    def apply_customer_gender(self, gender: str) -> None:
        """接收本机或中继的首个有效结果，不接收外部传入的提示词。"""
        note = gender_note(gender)
        if not note or self._customer_gender or self._reason is not None:
            return
        self._customer_gender = gender
        if self._conversation is not None:
            self._apply_gender_note()

    def _apply_gender_note(self) -> None:
        assert self._conversation is not None
        context = self._conversation.context
        messages = list(context.get_messages())
        note = gender_note(self._customer_gender)
        if self._realtime_instructions is not None and self._settings.conversation.mode == "sales":
            note = self._dialogue.guidance() + "\n" + note
        # 保留消息顺序，避免性别说明插进被打断的草稿和客户最新发言之间。
        system = messages[0]
        messages[0] = {**system, "content": f"{system['content']}\n{note}"}
        context.set_messages(messages)

    async def _hang_up_after_goodbye(self) -> None:
        if self._reason is not None or self._worker is None:
            return
        self._reason = "ai_hangup"
        # 先让会话管理器锁定原因，避免客户端断连的 REST 收尾覆盖 AI 正常结束。
        await self._callbacks.on_state("ending")
        await self._worker.rtvi.send_server_message({"type": "call-ended", "reason": "ai_hangup"})
        await self._worker.queue_frame(EndFrame(reason="ai_hangup"))

    async def run(self) -> str:
        """运行到挂断、断开或模型失败，始终释放模型客户端。"""
        if self._reason is not None:
            return self._reason
        pipeline = self._settings.voice.pipeline
        if pipeline != "local":
            if pipeline == "seed_realtime":
                from llmautotel.seed_realtime import SeedRealtimeSession as remote_session
            elif pipeline == "gpu":
                from llmautotel.remote_voice import RemoteVoiceSession as remote_session
            else:
                from llmautotel.cloud_realtime import CloudRealtimeSession as remote_session
            self._remote_runtime = remote_session(
                self._connection, self._settings, self._callbacks, transport=self._transport
            )
            return await self._remote_runtime.run()
        try:
            self._services = self._services_factory(self._settings)
            if self._transport is not None:
                transport = self._transport
            else:
                if self._connection is None:
                    raise ValueError("语音会话缺少传输连接")
                from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

                transport = SmallWebRTCTransport(
                    webrtc_connection=self._connection,
                    params=TransportParams(audio_in_enabled=True, audio_out_enabled=True),
                )
                attach_continuous_ambience(
                    transport,
                    enabled=self._settings.voice.ambient_noise_enabled,
                    level=self._settings.voice.ambient_noise_level,
                )
            instructions = self._realtime_instructions or conversation_prompt(self._settings)
            context = LLMContext([{"role": "system", "content": instructions}])
            conversation = InterruptedResponseContext(context)
            self._conversation = conversation
            if self._customer_gender:
                self._apply_gender_note()
            # 自部署实时链路与 Seed 都由用户挂断，业务端统一根据已提交的转写建档。
            hangup = None
            if self._realtime_instructions is None:
                hangup = HangupController(
                    context,
                    conversation,
                    self._hang_up_after_goodbye,
                    mode=self._settings.conversation.mode,
                    sales_style=self._settings.sales.style,
                )
                tools = list(hangup.tools().standard_tools)
                if self._settings.conversation.mode == "sales":
                    tools.extend(self._dialogue.tools())
                context.set_tools(ToolsSchema(standard_tools=tools))
            user, assistant = LLMContextAggregatorPair(
                context,
                user_params=LLMUserAggregatorParams(
                    vad_analyzer=SileroVADAnalyzer(
                        params=VADParams(
                            start_secs=self._settings.voice.vad_start_seconds,
                            stop_secs=self._settings.voice.vad_stop_seconds,
                            confidence=self._settings.voice.vad_confidence,
                        )
                    ),
                    user_turn_strategies=UserTurnStrategies(
                        stop=[FinalTranscriptUserTurnStopStrategy()]
                    ),
                    # 分段 ASR 可比官方默认 5 秒回合 watchdog 更慢。
                    user_turn_stop_timeout=(
                        self._settings.asr.timeout_seconds + self._settings.voice.vad_stop_seconds
                    ),
                    # emptyfinal 同样结束识别回合，噪声 / 空转写不触发新模型回复。
                    empty_user_turn=None,
                ),
            )
            self._user_aggregator = user
            errors = ErrorObserver()
            speaking = SpeakingObserver()
            latency = UserBotLatencyObserver()
            latency_sequence = 0
            text_processors = (
                [
                    LLMTextProcessor(
                        text_aggregator=FirstClauseTextAggregator(
                            self._settings.voice.first_clause_min_chars
                        )
                    )
                ]
                if self._settings.voice.response_chunking == "first_clause"
                and not (
                    self._settings.tts.protocol == "deepseek" and self._settings.tts.streaming_input
                )
                else []
            )
            pipeline_stages = [
                transport.input(),
                self._gender,
                self._services.stt,
                user,
            ]
            if self._realtime_instructions is None and self._settings.conversation.mode == "sales":
                # 先注入内部状态，再让上下文阶段插入"被打断草稿"背景，
                # 保证背景消息紧邻最新用户发言（模型优先看到最新用户消息）。
                pipeline_stages.append(DialogueGuidance(self._dialogue))
            pipeline_stages.append(conversation.input())
            phone_ambient = (
                [
                    AmbientNoiseProcessor(
                        enabled=self._settings.voice.ambient_noise_enabled,
                        level=self._settings.voice.ambient_noise_level,
                    )
                ]
                if self._transport is not None
                and self._settings.voice.ambient_noise_enabled
                and self._settings.voice.ambient_noise_level > 0
                else []
            )
            pipeline_stages.extend(
                [
                    self._services.llm,
                    _UsageCapture(self._callbacks.on_usage),
                    SpeechTextGuard(),
                    conversation.generated(),
                    *text_processors,
                    self._services.tts,
                    SpeechPlaybackSpeed(self._settings.voice.playback_speed),
                    *phone_ambient,
                    transport.output(),
                    conversation.output(),
                    *([hangup] if hangup is not None else []),
                    assistant,
                ]
            )
            pipeline = Pipeline(pipeline_stages)
            worker = PipelineWorker(
                pipeline,
                params=PipelineParams(
                    audio_in_sample_rate=16000,
                    audio_out_sample_rate=self._settings.tts.sample_rate,
                    enable_metrics=True,
                ),
                observers=[errors, speaking, latency],
                # 不向客户端输出模型收到的上下文或内部日志。
                rtvi_observer_params=RTVIObserverParams(
                    user_llm_enabled=False, system_logs_enabled=False, metrics_enabled=False
                ),
                idle_timeout_secs=None,
            )
            self._worker = worker

            @latency.event_handler("on_latency_breakdown")
            async def on_latency_breakdown(
                observer: UserBotLatencyObserver, breakdown: LatencyBreakdown
            ) -> None:
                nonlocal latency_sequence
                entry = turn_latency(
                    breakdown,
                    sequence=latency_sequence + 1,
                    target_ms=self._settings.voice.response_target_ms,
                )
                if entry is None:
                    return
                latency_sequence += 1
                if self._callbacks.on_latency is not None:
                    await self._callbacks.on_latency(entry)
                await worker.rtvi.send_server_message(
                    {"type": "latency", "entry": entry.model_dump(mode="json")}
                )

            if self._transport is None:
                worker.rtvi.add_event_handler("on_client_ready", self._open_conversation)
            else:
                transport.add_event_handler("on_client_connected", self._open_conversation)

                @transport.event_handler("on_error")
                async def on_transport_error(transport: BaseTransport, message: str) -> None:
                    if self._reason is not None:
                        # 清理失败仍需可见，但不覆盖已确认的用户/AI挂断原因。
                        await self._callbacks.on_error(message)
                    else:
                        await self._fail(message, reason="transport_error")

            @user.event_handler("on_user_turn_started")
            async def on_user_started(
                aggregator: LLMUserAggregator, strategy: BaseUserTurnStartStrategy
            ) -> None:
                self._user_spoken = True

            @user.event_handler("on_user_turn_stopped")
            async def on_user_stopped(
                aggregator: LLMUserAggregator,
                strategy: BaseUserTurnStopStrategy,
                message: UserTurnStoppedMessage,
            ) -> None:
                if message.content:
                    await self._commit_message("user", message.content, False, message.timestamp)
                    self._dialogue.observe("user", message.content)
                    await self._state_changed("thinking")
                else:
                    await self._state_changed("listening")

            # aggregator 的同名公开事件异步排队，会晚于 watchdog 强制提交。
            # 直接使用 1.12.0 controller 同步事件，先取消再允许兜底路径继续。
            @user._user_turn_controller.event_handler("on_user_turn_stop_timeout")
            async def on_user_turn_timeout(controller: UserTurnController) -> None:
                await self._fail("语音识别等待超时，请检查识别服务和超时设置后重试。")

            @assistant.event_handler("on_assistant_turn_started")
            async def on_assistant_started(aggregator: object) -> None:
                await self._state_changed("thinking")

            @assistant.event_handler("on_assistant_turn_stopped")
            async def on_assistant_stopped(
                aggregator: object, message: AssistantTurnStoppedMessage
            ) -> None:
                await self._commit_message(
                    "assistant", message.content, message.interrupted, message.timestamp
                )
                self._dialogue.observe("assistant", message.content)
                if (
                    self._services
                    and not message.interrupted
                    and self._realtime_instructions is not None
                    and played_closing(self._services.llm.closing, message.content)
                ):
                    await self._hang_up_after_goodbye()

            @speaking.event_handler("on_speech_event")
            async def on_speech_event(observer: SpeakingObserver, event: SpeechEvent) -> None:
                if event.kind == SpeechEventKind.USER_SPEECH_STARTED:
                    self._user_spoken = True
                    await self._state_changed("listening")
                elif event.kind == SpeechEventKind.BOT_SPEECH_STARTED:
                    await self._state_changed("speaking")
                elif event.kind == SpeechEventKind.USER_SPEECH_STOPPED:
                    await self._state_changed("recognizing")
                elif event.kind == SpeechEventKind.BOT_SPEECH_STOPPED and self._state == "speaking":
                    # 已发生新的用户停口 / 模型回复时，不让迟到的旧音频结束覆盖状态。
                    await self._state_changed("listening")

            @errors.event_handler("on_error")
            async def on_pipeline_error(observer: ErrorObserver, event: ErrorEvent) -> None:
                stage_labels = {"asr": "语音识别", "llm": "文本模型", "tts": "语音合成"}
                stage = next(
                    (label for code, label in stage_labels.items() if f"{code}:" in event.message),
                    "语音模型",
                )
                await self._fail(f"{stage}请求失败，请检查服务地址、模型、密钥和超时设置。")

            @transport.event_handler("on_client_disconnected")
            async def on_disconnected(
                transport: BaseTransport, connection: SmallWebRTCConnection | str | None = None
            ) -> None:
                if self._reason is None:
                    reason = connection if isinstance(connection, str) else "disconnected"
                    await self.stop(reason)

            runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
            await runner.add_workers(worker)
            if self._reason is not None:
                await worker.cancel(reason=self._reason)
            await runner.run()
        except Exception:
            # 不将异常对象、上游响应或 traceback 交给日志 / 网页。
            await self._fail("语音会话启动或运行失败，请检查模型配置后重试。")
        finally:
            try:
                if self._transport is not None:
                    await self._transport.cleanup()
            finally:
                if self._services is not None:
                    await self._services.aclose()
        return self._reason or "disconnected"

    async def stop(self, reason: str = "hangup") -> None:
        """取消而非等待排队语音播完，结束原因保持第一次请求的值。"""
        if self._reason is None:
            self._reason = reason
        if self._remote_runtime is not None:
            await self._remote_runtime.stop(reason)
            return
        if self._user_aggregator is not None:
            # cancel() 前清掉尚未提交的用户文本，避免挂断反而触发新模型请求。
            await self._user_aggregator.reset()
        if self._worker is not None:
            await self._worker.cancel(reason=self._reason)
        elif self._transport is not None:
            await self._transport.cleanup()
        elif self._connection is not None:
            await self._connection.disconnect()
