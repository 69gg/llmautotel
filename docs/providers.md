# 模型接入与协议边界

火山 Seed-Realtime 通过服务端环境变量接入。启智自部署使用[独立配置](openi-model-service.md#双链路配置)的鉴权 WebSocket。两者支持[按通话切换与对照](api.md#浏览器对照试呼)。以下三接口参数适用于 `local` 模式。

ASR、文本 LLM 和 TTS 使用各自独立的地址、模型、密钥和请求超时。
ASR / TTS 可以分别选择 `openai` 兼容协议、`mimo` 或 `deepseek` 协议；不按地址或模型名猜测协议。旧配置默认继续使用 `openai`。DeepSeek 工具接口与限制见 [DeepSeek 语音接入](deepseek-audio.md)。
API 地址填写服务商兼容接口的根地址，例如服务部署在 `/v1` 下时保留该路径；
不要填写完整的 `/audio/speech` 或 `/chat/completions` 路径。
应用不预填服务商地址、模型或密钥。无鉴权的本机服务可留空密钥，
不会读取 `OPENAI_API_KEY` 环境变量来替代配置。

| 阶段 | HTTP 请求 | 首版协议 |
| --- | --- | --- |
| ASR | `POST {base_url}/audio/transcriptions` | multipart `file=audio.wav`、`model`、`language`；返回含 `text` 的 JSON |
| 文本 LLM | `POST {base_url}/chat/completions` | `model`、`messages`、`stream=true`；返回标准 SSE chat completion chunks |
| TTS | `POST {base_url}/audio/speech` | `model`、`voice`、`input`、`response_format=pcm`；返回流式原始音频 |

以上为 OpenAI 兼容音频协议。MiMo 的语音协议如下：

| 阶段 | HTTP 请求 | 格式 |
| --- | --- | --- |
| MiMo ASR | `POST {base_url}/chat/completions` | `user` 消息中的 `input_audio.data` 为 WAV Base64 Data URL，`asr_options.language` 为 `auto/zh/en`；读取 `choices[0].message.content` |
| MiMo TTS | `POST {base_url}/chat/completions` | 合成文字放 `assistant.content`，`audio={format:pcm16,voice:...}`、`stream=true`；解码 SSE `delta.audio.data` 的 Base64 |

MiMo 复用同一 Pipecat WAV 分段、FIFO 最终转写、音频排队、句级提交和打断清理逻辑。ASR 使用非流式单段识别，编码后的音频不能超过 10 MB；TTS 使用流式 PCM16LE 单声道，固定为 **24000 Hz**，配置中其他采样率会被拒绝。空 ASR 结果不会生成用户发言；空 TTS、非法 Base64 或不完整 PCM 采样会结束会话并提示合成失败。SDK 音频流在取消或生成器关闭时释放。

DeepSeek 工具协议独立选择，不能按普通 OpenAI 音频路径调用：

| 阶段 | 请求 | 格式 |
| --- | --- | --- |
| DeepSeek ASR | `POST {base_url}/tools/asr` | 仅 multipart `file`，不发模型／语言；整段识别，不支持流式 |
| DeepSeek TTS | WebSocket `{base_url}/tools/tts`（自动转换 ws/wss） | 发送增量 `text` 与 `finish_text` 事件，接收 PCM 和 `finish/success`；默认启用 |
| DeepSeek TTS 兼容 | `POST {base_url}/tools/tts` | `streaming_input=false`，发送 `text/format=pcm/voice_id`，流式接收 PCM |

DeepSeek TTS 固定 24 kHz 单声道 PCM16LE，不发送模型名或语气参数；默认音色留空，或选 `stella/tide`。双向流在完整句子生成前启动合成，中文句段独立连接以保留播放检查点；打断丢弃旧结果并释放旧连接。详见 [限制与接入](deepseek-audio.md)。

文本 LLM 的 `thinking` 与 `reasoning_effort` 可单独配置，留空时省略。思考模式通过 `extra_body.thinking.type` 传给兼容接口，推理强度通过 `reasoning_effort` 传入。服务商须支持这些可选参数。应用不发送 `max_tokens` 或 `max_completion_tokens`；`reasoning_content` 不朗读，只将最终回答 `content` 送入 TTS。

本机当前所选服务的配置说明见 [MiMo 与 DeepSeek 接入](model-setup.md)，其中不包含密钥。

ASR 复用 Pipecat `OpenAISTTService` 的分段识别，麦克风输入为 16 kHz 单声道，
由框架封装成 WAV。空识别文字会传给会话层，让界面恢复倾听，不生成虚构用户消息。
识别语言使用 Pipecat 支持的语言代码，例如 `zh`、`en`；首版默认 `zh`。

文本 LLM 复用 `OpenAILLMService`，使用其流式输出和上下文适配器。
SDK 自动重试和 Pipecat 的超时重试都关闭，每次模型请求失败由会话层结束当前会话。
请求超时是单次连接或读写等待的上限，不是整通会话的时限。

咨询模式和销售模式共用同一文本模型接口，系统提示由开始时的模式与资料快照组装。咨询模式只提供 `hang_up(intent=direct_exit, confirmed, evidence, goodbye)`，不暴露销售挽留工具，也不接受拒绝购买作为挂断理由；按当前产品资料回答，必要时澄清问题，明确结束后播放礼貌告别再挂断。详细行为见 [对话模式](voice.md#对话模式)。

销售模式通话请求还发送标准 `tools`，提供 `retain_once(evidence, reply)` 和 `hang_up(intent, confirmed, evidence, goodbye)`，文本服务需支持流式 `delta.tool_calls`。模型明确区分 `purchase_refusal`（沿用旧名称，表示拒绝配置的目标行动，涵盖购买、订阅等）和 `direct_exit`（直接要求结束），服务端校验当前原文证据及回合，证据不包含请求中的管理标记。首次目标拒绝只允许一次挽留；接受时消耗本通次数并通过公开 `context.set_tools()` 更新工具说明，打断不恢复次数。挽留后的新用户回合再次拒绝，或直接要求结束时，才允许挂断。首次目标拒绝误调挂断会返回拒绝结果并让模型选择挽留；同一回合的重复调用不会当作再次拒绝。挽留文本按配置的销售风格简短说明相关价值，口语风格不要求固定意向问句，旧版保持原结尾。两种风格均不调查用途或承诺未提供工具的动作。

官方 Pipecat / SDK 解析参数并调用已注册处理器，工具结果写回上下文。成功挽留或挂断不再发起额外 LLM 请求，由工具通过现有 TTS 合成回复，先过滤内部标签再检查非空。挽留播放后排官方聚合帧提交文字并等待用户；挂断则等待告别音频完成后结束。没有工具调用的回复继续按原文本流处理；不增加思考参数或 token 上限。意图由模型判断，服务端不通过关键词猜测或询问是否挂断；证据校验、一次预算与播放收尾见 [语音管线](voice.md)。

语音会话会在请求前将被打断的 AI 生成稿以“尚未完整播放”的内部系统背景提交，帮助理解用户指代；完整播放内容仍正常保留。控制说明不属于助手正文。LLM 流到 TTS 之前使用官方 `PatternPairAggregator` TOKEN 模式移除模型误复述的内部背景标签，过滤后的文字才用于合成、记录和新草稿；不是仅在网页隐藏。

通过 Pipecat 1.12.0 的公开 `build_chat_completion_params` 钩子，在 SDK 编码前区分当前任务：末尾连续两条以上纯文本用户消息合为历史背景与当前发言；当前发言紧邻未播放草稿时，给末条标明当前任务，把最近的上一条纯文本用户问题转换为历史系统引用。完整助手句和工具调用/结果的顺序不变；历史多模态消息不转换，也不跳过它去改写更早发言。背景提示允许用户明确要求继续或同时回答。只创建请求副本，不改原始 `LLMContext`、用户回合计数、工具证据或文字历史。单独换背景角色和强化提示仍可能让真实模型补答旧问题，因此同时约束请求中的旧问题和当前任务。

TTS 是继承 Pipecat `TTSService` 的薄适配器，沿用框架的分句、打断和文本同步。
`voice` 是服务商的任意音色字符串，不限制为 OpenAI 的预置音色。
音频必须是**单声道、16 位小端 PCM**；`sample_rate` 说明服务实际输出采样率，
默认 24000 Hz。标准 `/audio/speech` 请求不发送非标准 `sample_rate` 字段，
也不要求服务为该字段切换输出。应根据服务文档设置实际采样率，否则播放速度会错误。
HTTP 分块切开采样时会缓存单字节并与下一块拼接；流末尾不完整的采样会报错。
OpenAI 兼容 TTS 不接收 WAV/MP3/Opus 或多声道音频。仅允许 PCM、octet-stream 或未声明的内容类型，
明确声明为 MP3、WAV 或 JSON 的响应会被拒绝。裸 PCM 不含格式元数据，
无法自动推断采样率或声道数，服务商必须与配置一致。

错误仅输出 `asr:`、`llm:`、`tts:` 阶段和必要的 HTTP 状态或超时概括，
不回传原始异常和服务商响应正文，避免错误页面或日志暴露密钥。
取消 TTS 请求会退出 HTTP 流上下文并关闭响应；下一轮使用新的音频上下文。
每句 HTTP 音频返回完毕后，在框架排入对应文字帧之后立即结束该句音频上下文，
让下一句继续播放，不等待框架 3 秒的空闲检测超时。
MiMo TTS 使用锁定 SDK 的 SSE 解析与音频 Base64 解码。会话结束时框架 `cleanup()` 关闭服务客户端，连接准备失败时可调用
`ProviderServices.aclose()` 清理尚未进入管线的客户端。

## 锁定接口版本与验证

实现依据 Pipecat 1.12.0、OpenAI Python SDK 3.24.0 的实际源码，
并使用 Context7 查验服务构造、流式音频和 HTTP 取消方法。
该 SDK 使用 `httpx2` 客户端，TTS 的直接 HTTP 适配器使用 `httpx`；
两套测试运输层分别匹配各自的客户端。

执行 `uv run pytest tests/test_providers.py` 验证真实 SDK 请求编码：
WAV multipart、独立接口路径和鉴权、SSE 文本、任意音色、分块 PCM、
错误信息去敏感化、零重试、无密钥服务及取消后没有旧流音频进入下一轮。
测试也覆盖 LLM 在管线中的 SSE 取消、流中途超时后的响应关闭，以及非 PCM 类型拒绝。
真实 Pipecat 管线测试检查连续两句的音频、文字、停止帧顺序，并要求在 1 秒内完成。
这些是可控 HTTP 协议测试，不代表已经连接真实服务商或完成真实设备语音验收。
`tests/test_mimo.py` 验证 MiMo 的 JSON/WAV/Base64/SSE 请求与取消；`tests/test_llm_options.py` 验证思考参数、实际省略 token 上限，以及思考内容不进入 TTS。`tests/test_interruption_context.py` 检查打断后真实 SDK 序列化的当前问题、背景保留、上下文不变与重复请求，以及三阶段旧流取消和下一轮音频输出。真实服务结果单独记录在 [验收记录](acceptance.md)。

参考：

- [Pipecat 1.12.0 ASR 实现](https://github.com/pipecat-ai/pipecat/blob/v1.12.0/src/pipecat/services/openai/stt.py)
- [Pipecat 1.12.0 文本 LLM 实现](https://github.com/pipecat-ai/pipecat/blob/v1.12.0/src/pipecat/services/openai/base_llm.py)
- [Pipecat 1.12.0 TTSService](https://github.com/pipecat-ai/pipecat/blob/v1.12.0/src/pipecat/services/tts_service.py)
- [HTTPX 异步流文档](https://www.python-httpx.org/async/)
- [MiMo ASR](https://mimo.mi.com/docs/zh-CN/quick-start/usage-guide/audio/Speech-Recognition)
- [MiMo TTS](https://mimo.mi.com/docs/zh-CN/quick-start/usage-guide/audio/speech-synthesis-v2.5)
- [DeepSeek 首次调用](https://api-docs.deepseek.com/zh-cn/)

## 端到端实时语音

应用服务器为每通网页或原生电话建立一条厂商 WebSocket，发送当前咨询或销售模式的业务提示词和通话 PCM，接收转写与回复音频。四家共用原有播放、打断和通话记录。设置页的“处理链路”决定本通使用的厂商，“实时模型”和“实时音色”按厂商保存，留空时使用下表默认值。

| 厂商 | `voice.pipeline` | 默认模型 | 默认音色 | 服务进程环境变量 |
| --- | --- | --- | --- | --- |
| [阿里云 Qwen](https://help.aliyun.com/zh/model-studio/realtime) | `qwen_realtime` | `qwen3.8-omni-flash-realtime` | `Tina` | `DASHSCOPE_API_KEY`、`QWEN_REALTIME_WORKSPACE_ID` |
| [智谱 GLM](https://docs.bigmodel.cn/cn/guide/models/sound-and-video/glm-realtime) | `glm_realtime` | `glm-realtime-flash` | `tongtong` | `ZHIPUAI_API_KEY` |
| [阶跃 StepAudio](https://platform.stepfun.com/docs/zh/api-reference/realtime/chat) | `step_realtime` | `stepaudio-3-realtime-preview` | `linjiajiejie` | `STEPFUN_API_KEY` |
| [百度端到端语音 Pro](https://ai.baidu.com/ai-doc/SPEECH/nmcytnwei) | `baidu_realtime` | `audio-realtime-near` | `8003` | `BAIDU_SPEECH_API_KEY` |

Qwen 使用北京地域百炼工作空间域名，填写工作空间 ID 和对应的 API Key。智谱的固定开场白上限为 1024 字符。百度 Pro 也可选远场 `audio-realtime-far`，由用户先开口，产品资料、话术和应用生成的规则合计最多 2500 字符。

Qwen 和阶跃在接通后先向模型发送开场指令，再请求首段语音。工作台设置了固定开场白时，模型收到朗读该句的指令。Qwen 会拒绝在空会话中直接生成首段语音。

原生电话和网页共用这些模型选项。服务密钥从运行环境读取，不进入工作台配置和通话记录。systemd 部署使用 `/etc/llmautotel/service.env`，本机运行可通过 shell 导出变量。音频流及耗时口径见 [语音管线](voice.md#qwen-glm-stepaudio-和百度端到端语音)。

## 电话 provider 与模型 provider

模型配置和电话线路配置独立。Asterisk／FreeSWITCH 的双向 PCM 使用本章同一组 ASR、文本模型和 TTS，MiMo／DeepSeek 等接入无需按线路重写；电话编解码与采样率转换由 PBX 和公共传输处理。阿里云／腾讯云首版托管语音只复用文本模型，不能据此声称三组本机语音服务均在云平台运行。云模型网关继续沿用当前 LLM 配置、零重试、思考开关及不设置 token 上限，平台提供的模型名和 system 提示不能覆盖本机当前咨询或销售模式的快照。入口与认证见 [云电话 provider](telephony-cloud.md)。
