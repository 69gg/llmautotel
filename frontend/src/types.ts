export type ProviderName = 'asr' | 'llm' | 'tts';
export type AudioProtocol = 'openai' | 'mimo' | 'deepseek';
export type ThinkingMode = 'enabled' | 'disabled';
export type ReasoningEffort = 'none' | 'low' | 'medium' | 'high' | 'max';
export type TelephonyProviderName = 'asterisk' | 'freeswitch' | 'aliyun' | 'tencent';
export type WeComReplyPolicy = 'whitelist' | 'all';
export interface WeComSettings {
  enabled: boolean;
  gateway_url: string;
  api_token_set?: boolean;
  timeout_seconds: number;
  auto_reply: boolean;
  reply_policy: WeComReplyPolicy;
  allowed_conversations: string[];
  blocked_conversations: string[];
  allow_groups: boolean;
  reply_on_mention_only: boolean;
  debounce_seconds: number;
  max_context_messages: number;
  auto_approve_friend_requests: boolean;
  welcome_message: string;
  custom_instructions: string;
}
export interface WeComStatus {
  enabled: boolean;
  auto_reply: boolean;
  reply_policy: WeComReplyPolicy;
  state: 'disabled' | 'incomplete' | 'connecting' | 'connected' | 'error';
  gateway_reachable: boolean;
  gateway_error: string | null;
  last_error: string | null;
  last_event_id: number;
  login_info: {
    login_state?: string;
    self_id?: string | null;
    nickname?: string | null;
    corp_name?: string | null;
    verified?: boolean;
    safety_paused?: boolean;
    observed_at?: string | null;
  } | null;
  capabilities: {
    outbound_enabled?: boolean;
    clipboard_ready?: boolean;
    readonly_ready?: boolean;
    console_backend?: string;
  } | null;
  active_conversations: {
    conversation: string;
    conversation_id: string | null;
    record_id: string;
    message_count: number;
    stage: string;
    lead_level: LeadLevel;
    do_not_call: boolean;
  }[];
  stats: { received: number; replied: number; skipped: number; errors: number };
}
export interface WeComSimulateResult {
  conversation: string;
  reply: string;
  stage: string;
  profile: CustomerProfileOutput;
  usage: TokenUsage | null;
  message_count: number;
}
export type ConversationMode = 'consultation' | 'sales';
export const cloudRealtimeLabels = {
  qwen_realtime: '阿里云 Qwen Realtime',
  glm_realtime: '智谱 GLM Realtime',
  step_realtime: '阶跃 StepAudio Realtime',
  baidu_realtime: '百度端到端语音 Pro',
} as const;
export type CloudRealtimeProvider = keyof typeof cloudRealtimeLabels;
export const comparisonPipelines = ['seed_realtime', 'gpu'] as const;
export type ComparisonPipeline = typeof comparisonPipelines[number];
export type VoicePipeline = 'local' | ComparisonPipeline | CloudRealtimeProvider;
export const pipelineLabels: Record<VoicePipeline, string> = {
  ...cloudRealtimeLabels,
  local: '独立模型 API',
  seed_realtime: '火山 Seed-Realtime',
  gpu: '启智 OpenI 自部署',
};
export interface RealtimeModelSettings { model: string; voice: string }

export const realtimeProviderLabels: Record<CloudRealtimeProvider, string> = cloudRealtimeLabels;

export function isCloudRealtime(pipeline: VoicePipeline | undefined): pipeline is CloudRealtimeProvider {
  return pipeline !== undefined && Object.hasOwn(cloudRealtimeLabels, pipeline);
}

export function isRealtimePipeline(value: Settings['voice']['pipeline']): value is CloudRealtimeProvider {
  return isCloudRealtime(value);
}
export type PhonePromptKey = 'listening' | 'contact' | 'needs' | 'facts' | 'objections';
export interface ConversationConfig { product_info: string; instructions: string; opening: string }
export interface TelephonyProviderSettings {
  enabled: boolean;
  [field: string]: string | number | boolean | string[] | null;
}
export interface TelephonySettings extends Record<TelephonyProviderName, TelephonyProviderSettings> {
  public_base_url: string;
}
export type TelephonySecretDrafts = Partial<Record<TelephonyProviderName, Record<string, string | null>>>;
export interface TelephonyProvider {
  id: TelephonyProviderName;
  label: string;
  mode: 'media' | 'cloud';
  description: string;
  enabled: boolean;
  fields: { name: string; label: string; type: 'secret' | 'integer' | 'number' | 'string' | 'boolean' | 'array'; nullable: boolean; minimum: number | null; maximum: number | null }[];
}

export interface InboundProviderStatus {
  provider: TelephonyProviderName;
  state: 'disabled' | 'incomplete' | 'connecting' | 'listening' | 'failed' | 'pending' | 'awaiting_callback';
  error: string | null;
}

export interface ProviderSettings {
  base_url: string;
  model: string;
  timeout_seconds: number;
  api_key_set: boolean;
}

export interface StoreInfo {
  dealer_name: string;
  brand: string;
  store_name: string;
  address: string;
  phone: string;
  hours: string;
  navigation_keyword: string;
  location_note: string;
}

export interface KnowledgeOffer {
  name: string;
  models: string[];
  amount: string;
  conditions: string;
  valid_from: string;
  valid_to: string;
  source?: string;
  updated_at?: string;
}
export type OfferInfo = KnowledgeOffer;

export interface KnowledgeModel {
  name: string;
  trims: string[];
  guide_price: string;
  store_price: string;
  stock: string;
  offers?: KnowledgeOffer[];
}
export type ModelInfo = KnowledgeModel;

export interface FinancePolicy {
  name: string;
  models: string[];
  interest_free_months: number | null;
  down_payment: string;
  terms: string;
  fee: string;
  conditions: string;
  valid_from: string;
  valid_to: string;
  source?: string;
  updated_at?: string;
}

export interface Brochure {
  id: string;
  filename: string;
  text: string;
  uploaded_at: string;
}

export interface KnowledgeSettings {
  store: StoreInfo;
  models: KnowledgeModel[];
  promotions: KnowledgeOffer[];
  finance: FinancePolicy[];
  brochures?: Brochure[];
  updated_at?: string;
}

export type SopNodeKind = 'start' | 'speak' | 'branch' | 'end';

export interface SopPort {
  id: string;
  label: string;
}

export interface SopNode {
  id: string;
  kind: SopNodeKind;
  x: number;
  y: number;
  title: string;
  script: string;
  field: string;
  outputs: SopPort[];
}

export interface SopEdge {
  id: string;
  source: string;
  source_port: string;
  target: string;
}

export interface SopWorkbench {
  nodes: SopNode[];
  edges: SopEdge[];
}

export interface OutboundSettings {
  enabled: boolean;
  timezone: string;
  call_window_start: string;
  call_window_end: string;
  weekdays: number[];
  max_attempts_per_contact: number;
  retry_interval_minutes: number;
  retry_on_no_answer: boolean;
  retry_on_rejected: boolean;
  retry_on_invalid: boolean;
}

export interface OutboundContact {
  number: string;
  attempts: number;
  last_status: string;
  last_attempt_at: string;
  do_not_call: boolean;
  do_not_call_reason: string;
  updated_at: string;
}

export const outboundStatusLabels: Record<string, string> = {
  dialing: '拨打中',
  connected: '已接通',
  not_connected: '未接通',
  busy: '忙线',
  rejected: '拒接',
  invalid: '号码无效',
  no_answer: '无人接听',
  unknown: '未知',
};

export interface ProfileFieldOutput {
  value: string | null;
  source: string;
  confirmed: boolean;
  updated_at: string;
}

export type LeadLevel = 'unconfirmed' | 'potential' | 'high' | 'very_high' | 'invalid';

export interface CustomerProfile {
  lead_level: LeadLevel;
  call_status?: string | null;
  purchase_plan?: string | null;
  budget?: string | null;
  intended_model?: string | null;
  intended_trim?: string | null;
  trade_in?: string | null;
  trade_in_model?: string | null;
  payment_method?: string | null;
  customer_region?: string | null;
  wechat_intent?: string | null;
  customer_sentiment?: string;
  conversation_summary?: string;
  follow_up_action?: string;
  needs_human?: boolean;
  do_not_call?: boolean;
  field_meta?: Record<string, ProfileFieldOutput>;
}
export type CustomerProfileOutput = CustomerProfile;

export const leadLabels: Record<LeadLevel, string> = {
  unconfirmed: '待确认',
  potential: '潜在客户',
  high: '高意向',
  very_high: '超高意向',
  invalid: '无效线索',
};

export const profileFieldLabels: Record<string, string> = {
  call_status: '通话状态',
  purchase_plan: '购车计划',
  budget: '预算',
  intended_model: '意向车型',
  intended_trim: '意向配置',
  trade_in: '旧车置换',
  payment_method: '付款方式',
  customer_region: '所在区域',
  wechat_intent: '微信意向',
  trade_in_model: '旧车车型',
};

export interface TokenUsage {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  audio_input_seconds?: number;
  audio_output_seconds?: number;
}

export interface AccountInfo {
  site?: 'seed';
  username: string;
}

export interface AccountUsageBucket {
  account: string;
  call_count: number;
  active_count: number;
  total_duration_seconds: number;
  duration_call_count?: number;
  token_call_count?: number;
  realtime_duration_seconds?: number;
  billable_minutes?: number;
  audio_input_seconds?: number;
  audio_output_seconds?: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  last_call_at: string | null;
}

export interface UsageCallItem {
  id: string;
  account: string;
  started_at: string;
  ended_at: string | null;
  status: string;
  channel: 'browser' | 'telephone' | 'wecom';
  pipeline: string;
  billing_mode?: 'tokens' | 'duration';
  duration_seconds: number;
  billable_minutes?: number;
  usage: TokenUsage;
}

export interface UsageSummary {
  totals: AccountUsageBucket;
  accounts: AccountUsageBucket[];
  recent_calls: UsageCallItem[];
}

export interface Settings {
  conversation: { mode: ConversationMode };
  consultation: ConversationConfig;
  sales: { phone_prompts?: Partial<Record<PhonePromptKey, string>>; style: 'conversational' | 'direct'; goal: string; product_info: string; instructions: string; opening: string };
  asr: ProviderSettings & { protocol: AudioProtocol; language: string };
  llm: ProviderSettings & { thinking: ThinkingMode | null; reasoning_effort: ReasoningEffort | null };
  tts: ProviderSettings & { protocol: AudioProtocol; voice: string; sample_rate: number; instructions: string; streaming_input: boolean };
  voice: {
    pipeline?: VoicePipeline;
    seed_realtime_voice?: string;
    realtime?: Partial<Record<CloudRealtimeProvider, RealtimeModelSettings>>;
    playback_speed?: number;
    ambient_noise_enabled?: boolean;
    ambient_noise_level?: number;
    vad_start_seconds: number;
    vad_stop_seconds: number;
    vad_confidence: number;
    response_chunking: 'first_clause' | 'sentence';
    first_clause_min_chars: number;
    response_target_ms: number;
  };
  telephony: TelephonySettings;
  wecom?: WeComSettings;
  knowledge: KnowledgeSettings;
  outbound: OutboundSettings;
  sop: SopWorkbench;
}

export type SettingsUpdate = Omit<Settings, ProviderName | 'wecom'> & {
  asr: Omit<Settings['asr'], 'api_key_set'> & { api_key?: string | null };
  llm: Omit<Settings['llm'], 'api_key_set'> & { api_key?: string | null };
  tts: Omit<Settings['tts'], 'api_key_set'> & { api_key?: string | null };
  wecom?: Omit<WeComSettings, 'api_token_set'> & { api_token?: string | null };
};

export type SecretDrafts = Record<ProviderName, string | null>;

export interface TranscriptEntry {
  role: 'user' | 'assistant';
  text: string;
  timestamp: string;
  interrupted: boolean;
}

export interface TurnLatency {
  sequence: number;
  kind: 'opening' | 'reply';
  timestamp: string;
  total_ms: number;
  target_ms: number;
  parts: { stage: string; duration_ms: number }[];
  basis?: 'pipeline' | 'seed_realtime' | 'cloud_realtime';
  streaming_asr_ms?: number | null;
}

export interface CallRecord {
  id: string;
  compare_with?: string | null;
  knowledge_date?: string | null;
  started_at: string;
  ended_at: string | null;
  status: string;
  end_reason: string | null;
  settings: Settings;
  transcript: TranscriptEntry[];
  latencies?: TurnLatency[];
  channel?: 'browser' | 'telephone' | 'wecom';
  provider?: TelephonyProviderName | 'wecomplease' | null;
  destination?: string | null;
  direction?: 'inbound' | 'outbound' | null;
  caller?: string | null;
  state?: string;
  account?: string;
  usage?: TokenUsage;
}

export interface CallSummary extends Omit<CallRecord, 'settings' | 'transcript'> {
  pipeline?: VoicePipeline;
  can_compare?: boolean;
  goal: string;
  conversation_mode?: ConversationMode;
  message_count: number;
}

export interface CallConnection {
  webrtcRequestParams: { endpoint: string };
  iceConfig: { iceServers: RTCIceServer[] };
}

export interface StartCallOptions {
  pipeline?: ComparisonPipeline;
  compare_with?: string;
}

export interface StartCallResult {
  call: CallRecord;
  connection: CallConnection;
}

export type EndReason = 'user_hangup' | 'connection_lost';

export const defaultKnowledge: KnowledgeSettings = {
  store: {
    dealer_name: '',
    brand: '',
    store_name: '',
    address: '',
    phone: '',
    hours: '',
    navigation_keyword: '',
    location_note: '',
  },
  models: [],
  promotions: [],
  finance: [],
  brochures: [],
  updated_at: '',
};

export const defaultOutbound: OutboundSettings = {
  enabled: false,
  timezone: 'Asia/Shanghai',
  call_window_start: '09:00',
  call_window_end: '20:00',
  weekdays: [1, 2, 3, 4, 5, 6, 7],
  max_attempts_per_contact: 3,
  retry_interval_minutes: 240,
  retry_on_no_answer: true,
  retry_on_rejected: false,
  retry_on_invalid: false,
};

export const defaultWeCom: WeComSettings = {
  enabled: false,
  gateway_url: 'http://127.0.0.1:8091',
  api_token_set: false,
  timeout_seconds: 15,
  auto_reply: true,
  reply_policy: 'whitelist',
  allowed_conversations: [],
  blocked_conversations: [],
  allow_groups: false,
  reply_on_mention_only: true,
  debounce_seconds: 2,
  max_context_messages: 20,
  auto_approve_friend_requests: false,
  welcome_message: '',
  custom_instructions: '',
};

export function settingsUpdate(
  settings: Settings,
  secrets: SecretDrafts,
  phoneSecrets: TelephonySecretDrafts = {},
  wecomToken: string | null = '',
): SettingsUpdate {
  const provider = <T extends ProviderSettings>(value: T, secret: string | null) => {
    const { api_key_set: _isSet, ...publicValue } = value;
    return { ...publicValue, ...(secret === null ? { api_key: null } : secret ? { api_key: secret } : {}) };
  };
  const knowledge = settings.knowledge ?? defaultKnowledge;
  const outbound = settings.outbound ?? defaultOutbound;
  const { api_token_set: _wecomTokenSet, ...wecomPublic } = settings.wecom ?? defaultWeCom;
  return {
    conversation: settings.conversation,
    consultation: settings.consultation,
    sales: settings.sales,
    asr: provider(settings.asr, secrets.asr),
    llm: provider(settings.llm, secrets.llm),
    tts: provider(settings.tts, secrets.tts),
    voice: settings.voice,
    telephony: telephonyUpdate(settings.telephony, phoneSecrets),
    wecom: {
      ...wecomPublic,
      ...(wecomToken === null ? { api_token: null } : wecomToken ? { api_token: wecomToken } : {}),
    },
    knowledge: { ...knowledge, brochures: knowledge.brochures ?? [] },
    outbound,
    sop: settings.sop ?? { nodes: [], edges: [] },
  };
}

export function telephonyUpdate(settings: TelephonySettings, secrets: TelephonySecretDrafts): TelephonySettings {
  const providers = Object.fromEntries(Object.entries(settings).filter(([name]) => name !== 'public_base_url').map(([name, value]) => {
    const publicValue = Object.fromEntries(Object.entries(value as TelephonyProviderSettings).filter(([key]) => !key.endsWith('_set')));
    const changes = Object.fromEntries(Object.entries(secrets[name as TelephonyProviderName] ?? {}).filter(([, value]) => value !== ''));
    return [name, { ...publicValue, ...changes }];
  }));
  return { public_base_url: settings.public_base_url, ...providers } as TelephonySettings;
}

export const phoneProviderLabels: Record<TelephonyProviderName, string> = {
  asterisk: 'Asterisk', freeswitch: 'FreeSWITCH', aliyun: '阿里云 AICCS', tencent: '腾讯云 TCCC',
};

export function callSource(call: Pick<CallRecord, 'channel' | 'provider' | 'destination' | 'direction' | 'caller'>): string {
  if (call.channel === 'wecom') return ['企业微信', call.caller ?? ''].filter(Boolean).join(' · ');
  if (call.channel !== 'telephone') return '浏览器语音';
  return [call.direction === 'inbound' ? '电话来电' : '电话外呼', call.provider ? phoneProviderLabels[call.provider as TelephonyProviderName] ?? call.provider : '', call.direction === 'inbound' ? call.caller ?? '' : call.destination ?? ''].filter(Boolean).join(' · ');
}

export function conversationMode(settings: Settings): ConversationMode {
  return settings.conversation?.mode ?? 'sales';
}

export function activeConversation(settings: Settings): ConversationConfig {
  return conversationMode(settings) === 'sales' ? settings.sales : settings.consultation;
}

export function conversationTitle(settings: Settings): string {
  return conversationMode(settings) === 'sales' ? settings.sales.goal || '尚未配置目标' : '产品咨询';
}

export function conversationConfigured(settings: Settings): boolean {
  return Boolean(activeConversation(settings).product_info.trim()) && (conversationMode(settings) !== 'sales' || Boolean(settings.sales.goal.trim()));
}

export function voiceModelsConfigured(settings: Settings, pipeline = settings.voice.pipeline): boolean {
  if (pipeline && pipeline !== 'local') return true;
  const required = [settings.asr.base_url, settings.llm.base_url, settings.llm.model, settings.tts.base_url];
  if (settings.asr.protocol !== 'deepseek') required.push(settings.asr.model);
  if (settings.tts.protocol !== 'deepseek') required.push(settings.tts.model, settings.tts.voice);
  return required.every(value => Boolean(value.trim()));
}
