# 本机 API

所有接口以 `/api` 为前缀。当前服务面向本机单用户，默认仅监听 `127.0.0.1`。

| 方法 | 路径 | 行为 |
| --- | --- | --- |
| GET | `/openi/launch` | Seed 主站的启智入口。可带 `compare_with`，成功返回 303，未开分站返回 404，服务未就绪返回 503 |
| GET | `/health` | 返回 `{ "status": "ok" }` |
| GET | `/settings` | 返回咨询／销售、模型、语音与电话配置，凭据只返回是否设置 |
| PUT | `/settings` | 保存完整配置，返回脱敏后的配置 |
| GET | `/telephony/providers` | 电话 provider 元数据及字段类型，不连接供应商 |
| GET | `/telephony/inbound` | 本机接听状态；云 `awaiting_callback` 不是实际线路健康检查 |
| POST | `/telephony/{aliyun或tencent}/inbound` | 正式来电路由，鉴权后检查线路和并发上限，再绑定远端通话 |
| POST | `/telephony/calls` | 显式创建电话，必填 `provider` 与 `destination`，可选 `lead`，返回 `call` |
| POST | `/telephony/aliyun/llm` | 阿里平台流式模型网关，独立授权码和本通标识验证 |
| POST | `/telephony/tencent/llm/chat/completions` | 腾讯 OpenAI 兼容模型网关，Bearer 授权码和本通标识验证 |
| POST | `/telephony/{aliyun或tencent}/events` | 官方最终回执，认证并关联已有电话 |
| POST | `/calls` | 开始浏览器试呼，可选 `pipeline`、`compare_with` 或 `lead`，返回 `call` 和 SDK `connection` 参数 |
| GET | `/calls/active` | 最近创建的活动会话或 `null` |
| GET | `/calls/active/list` | 所有活动会话 |
| GET / POST | `/leads` | 列出线索或按号码保存一条线索 |
| POST | `/leads/import` | 批量导入，返回去重后的 `imported` 数量 |
| DELETE | `/leads/{phone}` | 删除指定号码的线索，返回 `deleted` |
| GET | `/wecom/delivery` | 查询投递进度、异常及切换状态 |
| POST | `/wecom/account-switch` | 在本机发起、验证或恢复账号切换 |
| GET | `/calls` | 文字历史摘要列表，按开始时间降序 |
| GET | `/calls/{id}` | 详细记录，包含脱敏配置快照与文字 |
| POST | `/calls/{id}/end` | 结束会话；重复结束幂等返回原记录 |
| DELETE | `/calls/{id}` | 删除已结束记录，返回 204；活动通话返回 409 |
| POST | `/offer?call_id={id}` | SmallWebRTC SDP offer/answer |
| PATCH | `/offer?call_id={id}` | SmallWebRTC trickle ICE 候选 |

配置包含 `conversation.mode`（`consultation` 默认或 `sales`）、`consultation`（`product_info`、`instructions`、`opening`）、旧 `sales`（`style`、`goal`、`product_info`、`instructions`、`opening`）、`asr`、`llm`、`tts`、`voice` 和 `telephony`。两组对话资料独立保留。旧无模式的保存配置升级为咨询，复制产品资料，销售原组不变；省略对话分组保存时保留当前值。模型公共字段为 `base_url`、`model`、`timeout_seconds`。ASR 增加 `language`；TTS 增加 `voice`、`sample_rate`、可选语气 `instructions`，以及 `streaming_input`（默认 `true`，仅 DeepSeek 使用）。销售 `style` 为 `conversational`（默认）或 `direct`。语音配置为 `vad_start_seconds`、`vad_stop_seconds`、`vad_confidence`、`response_chunking`（`first_clause` 默认或 `sentence`）、`first_clause_min_chars`（4–40，默认 8）、`response_target_ms`（100–10000，默认 1000）。新配置静音默认 0.3 秒，已存阈值保留。
ASR / TTS 还可设置 `protocol` 为 `openai`（默认）、`mimo` 或 `deepseek`；MiMo ASR 语言为 `auto/zh/en`，MiMo 和 DeepSeek TTS 采样率须为 24000。DeepSeek 工具接口不需要模型名，ASR 不发送语言；TTS 音色只接受 `stella/tide` 或空值（服务默认），不发送 `instructions`。DeepSeek TTS 默认双向 WebSocket，关闭 `streaming_input` 时走 HTTP；ASR 官方不支持流式，仍停口后上传 WAV，详见 [DeepSeek 语音](deepseek-audio.md)。LLM 的可选 `thinking` 为 `enabled/disabled/null`，`reasoning_effort` 为 `none/low/medium/high/max/null`；`null` 表示省略参数并使用服务默认。按线索生成开场白的独立请求设置 `max_tokens=160`，企微回复请求不传该参数。

保存模型密钥时：省略 `api_key` 表示保持原值，字符串表示替换，`null` 表示清除。保存时不要携带只读字段 `api_key_set`。配置允许暂存空字段；开始通话前检查必要配置。

校验错误返回 HTTP 422，`detail` 列表仅包含字段位置、错误类型与说明，不回显输入值。
API 根地址必须使用 HTTP / HTTPS、有效端口，不包含 URL 凭据、查询参数或片段；ASR 语言使用 Pipecat 支持的语言代码。

独立模型 API 模式要求当前模式的产品资料（销售额外要求目标）、三个服务地址、非 DeepSeek 音频接口的模型名，以及非 DeepSeek TTS 的音色。云托管模式只要求本机 LLM 及当前模式资料，平台负责 ASR／TTS。密钥允许留空以接入无鉴权的本机服务。网页和电话可并发，同一电话线路互斥。达到并发上限时返回 HTTP 409；原生来电忙线拒接，云拒接格式见下文。新配置只影响下一通。POST `/calls` 返回的 `connection` 可交给 Pipecat SDK `connect()`；默认无外部 ICE 服务器。运行环境的 `LLMAUTOTEL_ICE_SERVERS` 可设置 STUN／TURN，后端及 `connection.iceConfig.iceServers` 使用同一配置。中继密码仅用于本次协商，不写入 `call`、历史或配置回读；浏览器建立连接需要收到该密码。详情见 [服务器部署](server-deployment.md)。

结束接口可省略 body，默认原因为 `user_hangup`；也可发送 `{ "reason": "connection_lost" }`。已有结束原因不被后到请求覆盖。SDK 状态与已提交文字通过 RTVI 数据通道同步，见 [语音管线](voice.md)。

独立模型 API 模式下，咨询模式只提供咨询结束工具，不执行销售挽留：仅在明确要求结束或明确表示答疑结束时告别。销售模式保留 `retain_once`、最多一次挽留及后续拒绝／直接结束时的 `hang_up`；次数仅属于本通，打断不恢复。原生语音告别播放确认后结束；网页发出 RTVI `{ "type": "call-ended", "reason": "ai_hangup" }`，客户端等待断连后释放麦克风并获取最终记录。`ai_hangup` 由服务端生成，后到断连不覆盖它。含糊时继续当前模式对话，不猜测或询问是否挂断；云托管工具和播放限制见云文档。

会话状态为 `connecting`、`active`、`ended` 或 `failed`。详细记录包含时间、原因、`state`、`channel`、`provider`、`direction`、`caller`、`destination`、`remote_id`、`settings`、`transcript`。`channel` 为 `browser`（旧记录默认）或 `telephone`；电话 `direction` 为 `inbound/outbound`，来电主叫保存在 `caller`、接听号码在 `destination`。旧电话无方向时视为外呼。摘要增加 `conversation_mode`，旧历史默认销售。云来电路由发生于振铃时，不代表已经接听。文字项包含 `role`、`text`、`timestamp`、`interrupted`；中断项可能无正文，被打断生成稿以未完整播放的内部背景保留，不冒充已说内容。内部标记在 TTS 前过滤。旧文字保持原样，不保存录音或密钥。

网页语音未完成连接的预留槽位默认 30 秒后释放，可通过 `LLMAUTOTEL_CONNECTION_TIMEOUT_SECONDS` 配置。电话使用各 provider 的拨号、媒体或回执超时，该环境变量不控制电话。正常退出会结束活动会话；意外终止后再次启动会将未结束的历史标为 `failed` / `server_restarted`。

## 浏览器对照试呼

启用 `LLMAUTOTEL_SEED_PRIMARY=1` 后，`GET /api/me` 增加 `site: "seed"`。主站的 `POST /api/calls` 只接受 Seed 链路，旧页面请求 GPU 返回 409。保存其他默认链路返回 422。选取一通 Seed 记录时，导航至 `GET /api/openi/launch?compare_with=原通话ID`。选取一通启智记录时，主站用 `POST /api/calls` 提交该 `compare_with`。进入 GPU 页面不会建立通话，开始时再校验同一账号的记录。只有最终的通话配置能传到 GPU 模型进程。不要记录或分享跳转地址中的一次性凭证。

普通单站的 `POST /api/calls` 空请求沿用全局设置。传 `{"pipeline":"gpu"}` 或 `{"pipeline":"seed_realtime"}` 只影响本通。结束后传 `{"compare_with":"原通话 ID"}` 自动换到另一路，也可明确指定 `pipeline`。服务端复用原通话的业务快照、语音参数、线索、开场和政策日期，不复制历史消息。密钥、模型端点、分类服务地址和电话配置取当前环境。全局配置、企微回复和其他已接通会话保持不变。

`GET /api/calls` 的摘要包含 `pipeline`、`can_compare`、`compare_with`、`knowledge_date`。选取时同时检查当前账号、已结束的浏览器通话和完整快照。跨账号或找不到来源返回 404，通话未正常结束或 GPU 已占用返回 409。资料不完整、配置无效或对照时另传 `lead` 返回 422。历史记录保留原样。

## 线索与开场白

`POST /api/leads/import` 接收 `{"leads":[{"手机号码":"13800000001","意向车型":"示例车","购车预算":"20万"}]}`。系统清理号码中的分隔符和中国区号，跳过空号码，同批同号码保留最后一条。单条保存缺少号码时返回 422。

`POST /api/calls` 和 `POST /api/telephony/calls` 可传 `lead` 对象。省略时，普通浏览器试呼随机取一条，电话按目标号码查询。无匹配记录时使用通用开场。模型未配置或生成失败时由门店资料与线索拼接开场。SOP 发布会清空销售固定开场白。

## 企微投递与账号切换

自动回复先匹配会话、发送者和消息中的别名。白名单未命中时补查网关缓存名片。队列保存匹配标识，恢复任务和提交前按当前名单复查。系统按网关及登录账号保存进度，逐段确认回复。回执不明确时先查询原任务，避免重复发送。

用 `python -m llmautotel.wecom.delivery_admin --database /path/to/wecom-delivery.sqlite3 list` 查看待处理任务。可用 `--outbox` 指定网关数据库。人工接管、完成和核对未送达分别使用 `handoff`、`done`、`verified-missing`。

账号切换仅接受本机请求。按 `begin`、`verify`、`resume` 顺序提交 `action` 和最新 `revision`，初始版本从投递状态的 `account_switch` 读取。请求头 `X-Switch-Signature` 使用企微网关令牌作为密钥，对 `switch-v1`、一个零字节与原始请求体拼接后的字节计算 HMAC-SHA256，使用小写十六进制。存在未处理任务、身份变化或版本过期时返回 409。

## 端到端实时语音配置

`voice.pipeline` 除 `local`、`gpu` 和 `seed_realtime` 外，还可选 `qwen_realtime`、`glm_realtime`、`step_realtime`、`baidu_realtime`。`voice.realtime` 可按这些键配置 `{ "model": "...", "voice": "..." }`，每个字段最多 128 字符，省略或留空使用厂商默认值。网页与原生电话仍要求当前模式的产品资料和适用的销售目标，使用厂商实时连接时可留空独立 ASR、LLM、TTS。密钥由服务端环境提供。 [供应商配置](providers.md#端到端实时语音)

## 电话 provider 配置

`settings.telephony` 包含 `public_base_url` 和四组独立 provider。全部默认 `enabled=false`、`inbound_enabled=false`。总开关开启且启用接听后，原生后台开始监听；云接收认证路由回调，不自动外呼。读取配置不发起连接。`inbound_numbers` 是接听号码字符串数组，原生允许空、云必须填写。密码、云凭据及各 token 回读均只提供 `字段名_set`；省略凭据保留，`null` 清除，省略整个 telephony 或 provider 保留已存配置。

媒体模式沿用本机的 ASR／LLM／TTS；云模式使用平台托管 ASR／TTS 和本机 LLM 网关。字段由 `/telephony/providers` 返回的元数据描述，填写凭据和号码时不会把它们放入浏览器持久存储。Asterisk endpoint 模板仅允许 `PJSIP/` 前缀和一个 `{number}`，不接受格式说明、额外变量或换行。FreeSWITCH unicast 的远端地址要求 IPv4，并预留端口；云服务需要可访问的模型网关与事件回调。详细前置配置见 [电话 provider](telephony.md)。

电话开始请求例如 `{"provider":"asterisk","destination":"<被叫号码>"}`。provider 只接受 `asterisk/freeswitch/aliyun/tencent`；被叫号码只接受 7–15 位数字及可选开头加号。启用但配置不完整或未启用返回 422；已有网页或电话通话返回 409。返回 201 表示本机预留槽位并调度拨号，不代表供应商已接受或被叫已接听。之后通过现有 `/calls/{id}` 查询 `state/status/end_reason`，使用现有结束接口手动挂断。电话不会返回 SmallWebRTC 参数，也不允许使用 `/offer`。

云通话网关验证当前已接纳会话。阿里使用 `out_id/BizParam.call_id`，腾讯外呼使用 `LLMExtraBody.call_id`，腾讯来电使用正式提示词变量注入的 system 标记；平台 system 在本机转为实际咨询／销售提示词，绑定标记不进入回复。认证及本通标识检查先于 SSE。外部请求不能覆盖快照、模型、密钥或思考设置。新请求取消旧流，HTTP 断开仅取消本轮；真实模型失败请求挂断本通。模型生成稿不直接写为已播放历史。

无任何活动通话时，已开启接听且正确认证的无绑定模型请求可作控制台协议探测：阿里按官方调测格式返回 SSE；腾讯兼容标准 SSE 或非流式 `chat.completion` JSON。响应是固定的网关连通性文字，不调用 LLM、不建通话，也不代表电话或模型验收通过。只要带任意会话标识／绑定标记就拒绝探测；有活动通话时缺标识仍拒绝，不能绕过当前会话校验。腾讯控制台实际校验请求尚未真实捕获，完整创建流程需云账户验收。

## 云来电路由

`POST /telephony/{provider}/inbound?token=<回调鉴权码>` 只允许 `aliyun/tencent`，两开关开启、号码白名单与应用标识匹配后才接纳。阿里额外校验正式 `timestamp` 与 `auth` 头，腾讯使用能力 token。鉴权失败／关闭为 401，不调用云 SDK。会话按 provider 与远端 ID 幂等，已结束回调重试不会新建通话；配置在鉴权和接纳间变化会拒绝，避免混用两份配置。

阿里 body 为 `caller/callee/callId/applicationCode`，成功回 `{"code":"OK","bizParam":"<包含call_id的JSON>"}`。已启用并认证的忙线／配置缺失来电用 `HangupOperate` 请求挂断，返回 409；控制请求失败返回 503。腾讯 body 为 `Event=callInBound`、`SessionId`、`SdkAppId`、`CallInBound`，成功返回智能体号及本通提示词变量；忙线／缺配置返回正式空 `{"CallInBound":{}}`。云平台的默认变量／静态路由兜底仍需在控制台配置，不能据本机拒绝假定所有平台兜底均已关闭。完整协议和系统提示词模板见 [云电话](telephony-cloud.md)。

接听状态为 `disabled/incomplete/connecting/listening/failed/pending/awaiting_callback`；仅原生 `listening` 代表本机事件连接已建立，`awaiting_callback` 不探测云线路。详情见 [来电接入](telephony-inbound.md)。

云最终回执使用独立鉴权码，腾讯支持官方电话 BasicAuth；具体配置和原始请求格式见 [云电话文档](telephony-cloud.md)。未知会话不会新建记录，供应商通话标识必须匹配。批量阿里回执逐条处理，当前和历史通话可在同批上报；重复回执替换正式文字而不追加重复项。手动挂断后的回执仍可更新已有记录，保留已确定结束原因和结束时间。回执可在 provider 禁用后认证接收，但不启用连接或云查询；回执送达前轮换鉴权码会使旧回执失效。腾讯 CDR 的应用标识按记录快照核对，公开凭据不会写入历史。

本机管理接口没有账号系统，云平台的公共入口只将上述认证模型网关、入呼路由及回执入口交给公网 HTTPS 反向代理，配置、控制、接听状态、历史和 WebRTC 留在本机或受保护的管理入口。不要将整个 `/api` 无鉴权公开转发。默认仍监听 `127.0.0.1`。

管理员需要公网网页入口时，可使用独立 IP HTTPS 站点，对所有网页、静态资源和整个 `/api` 加 Nginx Basic Auth；匿名／错误凭据返回 401，其他浏览器 Origin 返回 403。入口 Authorization 不转发给应用，管理密码与模型及云网关凭据独立。浏览器登录后可正常同源调用 REST 和 WebRTC 信令；该站点不作为云平台的回调入口。配置见 [服务器部署](server-deployment.md)。

## 服务端逐轮耗时

详细记录和摘要的 `latencies` 默认为空数组，旧历史可直接读取。每项包含 `sequence`、`kind`（`opening/reply`）、`timestamp`、`total_ms`、`target_ms` 和 `parts`（`stage/duration_ms`）。浏览器实时事件为 `{type:"latency",entry:...}`。阶段使用 Pipecat 的稳定键，如 `endpointing_wait`、`transcription`、`llm_inference`、`speech_synthesis`、`output_transport`、`pipeline`；可能包含工具、回合判断或分句耗时。只写耗时，不写模型上下文或密钥。

`basis` 默认为 `pipeline`。`seed_realtime` 条目使用 `seed_first_text`、`seed_synthesis_started`、`seed_first_pcm` 标记相邻火山事件的间隔。`streaming_asr_ms` 为同一回合的识别首字至最终转写，独立于 `total_ms`，缺少匹配的事件时为空。火山的首 PCM 合计起点为发送开场请求或收到 `response.created`。

`basis=cloud_realtime` 的 `parts` 使用 `realtime_first_pcm`，从发送开场请求或接收厂商停口事件计至收到首个 PCM。没有停口事件时使用 `response.created`。这四家的 `streaming_asr_ms` 为空。

开场与回复分开，未输出的回合不记录零耗时。范围仅到服务端开始输出；正常回复目标最终按用户停口到终端首段有效语音验收，不能把这个统计当作设备已达标。云托管平台没有相同媒体事件，保持空数组。配置和测量边界见 [语音管线](voice.md)。
