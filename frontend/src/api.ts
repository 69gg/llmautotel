import type { AccountInfo, CallRecord, CallSummary, CustomerProfileOutput, EndReason, InboundProviderStatus, KnowledgeSettings, OutboundContact, Settings, SettingsUpdate, SopWorkbench, StartCallOptions, StartCallResult, TelephonyProvider, TelephonyProviderName, UsageSummary, WeComSimulateResult, WeComStatus } from './types';

export class ApiError extends Error {
  constructor(message: string, public readonly status: number) {
    super(message);
  }
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const configuredTimeout = Number(import.meta.env.VITE_API_TIMEOUT_MS);
  const timeoutMs = Number.isFinite(configuredTimeout) && configuredTimeout >= 1 ? Math.floor(configuredTimeout) : 10_000;
  const deadline = AbortSignal.timeout(timeoutMs);
  const signal = init?.signal ? AbortSignal.any([init.signal, deadline]) : deadline;
  try {
    const response = await fetch(path, { ...init, signal });
    if (!response.ok) {
      const body: { detail?: unknown } = await response.json().catch(error => {
        if (signal.aborted) throw error;
        return {};
      });
      const detail = typeof body.detail === 'string' ? body.detail : '请检查填写内容后重试。';
      throw new ApiError(detail, response.status);
    }
    if (response.status === 204) return undefined as T;
    return await response.json() as T;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if (init?.signal?.aborted) throw error;
    if (deadline.aborted && !init?.signal?.aborted) throw new ApiError('服务响应超时，请检查服务状态后重试。', 0);
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    throw new ApiError('无法连接服务，请确认后端已启动。', 0);
  }
}

export const api = {
  me: (signal?: AbortSignal) => request<AccountInfo>('/api/me', { signal }),
  usage: (signal?: AbortSignal) => request<UsageSummary>('/api/usage', { signal }),
  settings: (signal?: AbortSignal) => request<Settings>('/api/settings', { signal }),
  saveSettings: (settings: SettingsUpdate) => request<Settings>('/api/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings),
  }),
  startCall: (options?: StartCallOptions) => request<StartCallResult>('/api/calls', {
    method: 'POST',
    ...(options && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(options) }),
  }),
  endCall: (id: string, reason: EndReason = 'user_hangup') => request<CallRecord>(`/api/calls/${encodeURIComponent(id)}/end`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reason }) }),
  activeCall: (signal?: AbortSignal) => request<CallRecord | null>('/api/calls/active', { signal }),
  telephonyProviders: (signal?: AbortSignal) => request<TelephonyProvider[]>('/api/telephony/providers', { signal }),
  inboundProviders: (signal?: AbortSignal) => request<InboundProviderStatus[]>('/api/telephony/inbound', { signal }),
  startTelephoneCall: (provider: TelephonyProviderName, destination: string) => request<{ call: CallRecord }>('/api/telephony/calls', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ provider, destination }),
  }),
  calls: (signal?: AbortSignal) => request<CallSummary[]>('/api/calls', { signal }),
  call: (id: string, signal?: AbortSignal) => request<CallRecord>(`/api/calls/${encodeURIComponent(id)}`, { signal }),
  profile: (id: string, signal?: AbortSignal) => request<CustomerProfileOutput>(`/api/calls/${encodeURIComponent(id)}/profile`, { signal }),
  outboundContacts: (signal?: AbortSignal) => request<OutboundContact[]>('/api/outbound/contacts', { signal }),
  setDoNotCall: (number: string, enabled: boolean, reason = '') => request<{ number: string; do_not_call: boolean }>(`/api/outbound/contacts/${encodeURIComponent(number)}/do-not-call`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled, reason }),
  }),
  deleteCall: (id: string) => request<void>(`/api/calls/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  previewSop: (sop: SopWorkbench) => request<{ instructions: string; opening: string }>('/api/sop/preview', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(sop),
  }),
  publishSop: (body: { sop: SopWorkbench; knowledge: KnowledgeSettings; goal: string; product_info: string }) => request<Settings>('/api/sop/publish', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }),
  uploadBrochure: (file: File) => {
    const body = new FormData();
    body.append('file', file);
    return request<Settings>('/api/knowledge/brochures', { method: 'POST', body });
  },
  deleteBrochure: (id: string) => request<Settings>(`/api/knowledge/brochures/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  wecomStatus: (signal?: AbortSignal) => request<WeComStatus>('/api/wecom/status', { signal }),
  wecomRefreshLogin: (inspectSelfProfile = false) => request<Record<string, unknown>>('/api/wecom/refresh-login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ inspect_self_profile: inspectSelfProfile }),
  }),
  wecomSend: (body: { conversation: string; text: string; conversation_id?: string; dry_run?: boolean }) => request<Record<string, unknown>>('/api/wecom/send', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }),
  wecomSimulate: (body: { conversation: string; text: string; reset?: boolean }) => request<WeComSimulateResult>('/api/wecom/simulate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }),
  wecomResetConversation: (conversation: string) => request<{ conversation: string; reset: boolean }>(`/api/wecom/conversations/${encodeURIComponent(conversation)}/reset`, { method: 'POST' }),
};
