import { useEffect, useState, type FormEvent } from 'react';
import { api } from '../api';
import {
  defaultWeCom,
  leadLabels,
  settingsUpdate,
  type ReasoningEffort,
  type Settings,
  type ThinkingMode,
  type WeComReplyPolicy,
  type WeComSettings,
  type WeComSimulateResult,
  type WeComStatus,
} from '../types';
import { Icon } from './Icon';

const stateLabels: Record<WeComStatus['state'], string> = {
  disabled: '未启用',
  incomplete: '配置未完成',
  connecting: '正在连接网关',
  connected: '已连接实时事件',
  error: '连接异常',
};

const loginLabels: Record<string, string> = {
  logged_in: '已登录',
  qr_login: '等待扫码登录',
  security_challenge: '安全验证暂停',
  window_missing: '未检测到企微窗口',
  unknown: '状态未知',
};

const parseLines = (raw: string) =>
  raw
    .split(/\r?\n|,|，/)
    .map(item => item.trim())
    .filter(Boolean);

export function WeComPage({ settings, onSave }: { settings: Settings; onSave: (value: Settings) => void }) {
  const [draft, setDraft] = useState<Settings>(() => ({
    ...settings,
    wecom: { ...defaultWeCom, ...(settings.wecom ?? {}) },
  }));
  const [allowedText, setAllowedText] = useState(() => (settings.wecom?.allowed_conversations ?? []).join('\n'));
  const [blockedText, setBlockedText] = useState(() => (settings.wecom?.blocked_conversations ?? []).join('\n'));
  const [wecomToken, setWecomToken] = useState<string | null>('');
  const [llmKey, setLlmKey] = useState<string | null>('');
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');

  const [status, setStatus] = useState<WeComStatus | null>(null);
  const [statusError, setStatusError] = useState('');
  const [refreshing, setRefreshing] = useState(false);

  const [simTarget, setSimTarget] = useState('模拟测试客户');
  const [simInput, setSimInput] = useState('');
  const [simResult, setSimResult] = useState<WeComSimulateResult | null>(null);
  const [simBusy, setSimBusy] = useState(false);
  const [simError, setSimError] = useState('');

  const [sendTarget, setSendTarget] = useState('');
  const [sendText, setSendText] = useState('');
  const [sendDryRun, setSendDryRun] = useState(true);
  const [sendBusy, setSendBusy] = useState(false);
  const [sendMessage, setSendMessage] = useState('');
  const [sendError, setSendError] = useState('');

  const wecom: WeComSettings = draft.wecom ?? defaultWeCom;

  async function loadStatus(signal?: AbortSignal) {
    setRefreshing(true);
    setStatusError('');
    try {
      const result = await api.wecomStatus(signal);
      if (!signal?.aborted) setStatus(result);
    } catch (cause) {
      if (!signal?.aborted) setStatusError(cause instanceof Error ? cause.message : '企微状态读取失败。');
    } finally {
      if (!signal?.aborted) setRefreshing(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void loadStatus(controller.signal);
    return () => controller.abort();
  }, [settings.wecom]);

  function updateWeCom<K extends keyof WeComSettings>(key: K, value: WeComSettings[K]) {
    setDraft(current => ({
      ...current,
      wecom: { ...(current.wecom ?? defaultWeCom), [key]: value },
    }));
    setDirty(true);
    setMessage('');
  }

  function updateLlm<K extends keyof Settings['llm']>(key: K, value: Settings['llm'][K]) {
    setDraft(current => ({
      ...current,
      llm: { ...current.llm, [key]: value },
    }));
    setDirty(true);
    setMessage('');
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSaving(true);
    setError('');
    try {
      const next: Settings = {
        ...draft,
        wecom: {
          ...wecom,
          allowed_conversations: parseLines(allowedText),
          blocked_conversations: parseLines(blockedText),
        },
      };
      const saved = await api.saveSettings(
        settingsUpdate(next, { asr: '', llm: llmKey, tts: '' }, {}, wecomToken),
      );
      setDraft({ ...saved, wecom: { ...defaultWeCom, ...(saved.wecom ?? {}) } });
      setAllowedText((saved.wecom?.allowed_conversations ?? []).join('\n'));
      setBlockedText((saved.wecom?.blocked_conversations ?? []).join('\n'));
      setWecomToken('');
      setLlmKey('');
      setDirty(false);
      setMessage('企微与文本大模型配置已保存并立即生效。');
      onSave(saved);
      void loadStatus();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '保存失败，请重试。');
    } finally {
      setSaving(false);
    }
  }

  async function refreshLogin() {
    setRefreshing(true);
    setStatusError('');
    try {
      await api.wecomRefreshLogin(false);
      await loadStatus();
    } catch (cause) {
      setStatusError(cause instanceof Error ? cause.message : '登录状态核验失败。');
      setRefreshing(false);
    }
  }

  async function runSimulate(reset = false) {
    if (!simInput.trim() || simBusy) return;
    setSimBusy(true);
    setSimError('');
    try {
      const res = await api.wecomSimulate({
        conversation: simTarget.trim() || '模拟测试客户',
        text: simInput.trim(),
        reset,
      });
      setSimResult(res);
    } catch (cause) {
      setSimError(cause instanceof Error ? cause.message : '模拟生成失败。');
    } finally {
      setSimBusy(false);
    }
  }

  async function runManualSend() {
    if (!sendTarget.trim() || !sendText.trim() || sendBusy) return;
    setSendBusy(true);
    setSendError('');
    setSendMessage('');
    try {
      const res = await api.wecomSend({
        conversation: sendTarget.trim(),
        text: sendText.trim(),
        dry_run: sendDryRun,
      });
      const state = typeof res.state === 'string' ? res.state : 'ok';
      setSendMessage(sendDryRun ? `预演校验通过（${state}），未实际发送。` : `已提交企微发送队列（${state}）。`);
    } catch (cause) {
      setSendError(cause instanceof Error ? cause.message : '发送失败。');
    } finally {
      setSendBusy(false);
    }
  }

  const loginState = status?.login_info?.login_state ?? 'unknown';

  return <form className="settings-form" onSubmit={save}>
    <div className="page-heading">
      <div>
        <p className="eyebrow">企业微信客服</p>
        <h1>企微接入</h1>
        <p className="subtle">对接 WeComPlease 协议网关，复用当前门店知识库与泛化 SOP，支持白名单安全自动回复；原有电话外呼与语音通话不受影响。</p>
      </div>
      <div className="heading-actions">
        <button type="button" className="button secondary" disabled={refreshing} onClick={() => void loadStatus()}>
          {refreshing ? '刷新中…' : '刷新状态'}
        </button>
        <button type="button" className="button secondary" disabled={refreshing} onClick={() => void refreshLogin()}>
          核验登录
        </button>
        <button className="button primary save-top" type="submit" disabled={saving}>
          <Icon name={dirty ? 'arrow' : 'check'} size={17} />
          {saving ? '保存中…' : '保存配置'}
        </button>
      </div>
    </div>

    <section className="config-section" aria-labelledby="wecom-status-heading">
      <div className="section-heading">
        <span className="section-index">00</span>
        <div>
          <h2 id="wecom-status-heading">运行状态</h2>
          <p>实时显示 WeComPlease 网关连接、企微登录态和自动回复计数。</p>
        </div>
      </div>
      <div className="form-content">
        {statusError && <p className="error-message" role="alert">{statusError}</p>}
        <div className="record-facts">
          <div>
            <span>事件连接</span>
            <p>{status ? stateLabels[status.state] ?? status.state : '读取中…'}</p>
          </div>
          <div>
            <span>企微登录态</span>
            <p>{loginLabels[loginState] ?? loginState}{status?.login_info?.nickname ? ` · ${status.login_info.nickname}` : ''}</p>
          </div>
          <div>
            <span>外发与通道</span>
            <p>{status?.capabilities ? `${status.capabilities.outbound_enabled ? '外发已开启' : '外发已暂停'} · 交互${status.capabilities.clipboard_ready ? '在线' : '离线'} / 只读${status.capabilities.readonly_ready ? '在线' : '离线'}` : '未获取'}</p>
          </div>
          <div>
            <span>消息计数</span>
            <p>{status ? `收 ${status.stats.received} / 回 ${status.stats.replied} / 跳过 ${status.stats.skipped} / 错 ${status.stats.errors}` : '—'}</p>
          </div>
        </div>
        {(status?.gateway_error || status?.last_error) && (
          <p className="error-message" role="alert">{status.gateway_error || status.last_error}</p>
        )}
      </div>
    </section>

    <section className="config-section" aria-labelledby="wecom-gateway-heading">
      <div className="section-heading">
        <span className="section-index">01</span>
        <div>
          <h2 id="wecom-gateway-heading">网关连接与白名单</h2>
          <p>连接 WeComPlease 宿主机服务，默认仅对白名单联系人自动回复。</p>
        </div>
      </div>
      <div className="form-content">
        <div className="field-pair">
          <label className="provider-enabled">
            <input
              type="checkbox"
              aria-label="启用企微接入"
              checked={wecom.enabled}
              onChange={event => updateWeCom('enabled', event.target.checked)}
            />
            <span>启用企微接入</span>
            <small>开启后后台保持连接 WeComPlease `/v1/ws` 监听新消息。</small>
          </label>
          <label className="provider-enabled">
            <input
              type="checkbox"
              aria-label="开启自动回复"
              checked={wecom.auto_reply}
              onChange={event => updateWeCom('auto_reply', event.target.checked)}
            />
            <span>开启自动回复</span>
            <small>按下方白名单与群聊规则自动调用大模型回复客户。</small>
          </label>
        </div>

        <div className="field-pair">
          <label className="field">
            <span>WeComPlease 网关地址</span>
            <input
              aria-label="WeComPlease 网关地址"
              value={wecom.gateway_url}
              onChange={event => updateWeCom('gateway_url', event.target.value)}
              placeholder="http://127.0.0.1:8091"
            />
          </label>
          <label className="field">
            <span>网关 API 令牌</span>
            <input
              aria-label="网关 API 令牌"
              type="password"
              value={wecomToken ?? ''}
              onChange={event => { setWecomToken(event.target.value); setDirty(true); setMessage(''); }}
              placeholder={wecom.api_token_set ? '已保存（留空保持不变）' : '填写 WECOMPLEASE_API_TOKEN'}
            />
          </label>
        </div>

        <div className="field-pair">
          <label className="field">
            <span>回复策略</span>
            <select
              aria-label="回复策略"
              value={wecom.reply_policy}
              onChange={event => updateWeCom('reply_policy', event.target.value as WeComReplyPolicy)}
            >
              <option value="whitelist">仅白名单会话自动回复（推荐）</option>
              <option value="all">全部会话自动回复</option>
            </select>
            <small>白名单为空时不会自动回复任何真实客户，防止误触发。</small>
          </label>
          <div className="field-pair">
            <label className="field">
              <span>防抖合并 <em>秒</em></span>
              <input
                aria-label="防抖合并秒数"
                type="number"
                min={0}
                max={30}
                step={0.5}
                value={wecom.debounce_seconds}
                onChange={event => updateWeCom('debounce_seconds', Number(event.target.value))}
              />
            </label>
            <label className="field">
              <span>上下文消息数</span>
              <input
                aria-label="上下文消息数"
                type="number"
                min={2}
                max={100}
                step={1}
                value={wecom.max_context_messages}
                onChange={event => updateWeCom('max_context_messages', Number(event.target.value))}
              />
            </label>
          </div>
        </div>

        <div className="field-pair">
          <label className="field">
            <span>联系人/会话白名单（每行一个会话名或会话 ID）</span>
            <textarea
              aria-label="联系人白名单"
              rows={4}
              value={allowedText}
              onChange={event => { setAllowedText(event.target.value); setDirty(true); setMessage(''); }}
              placeholder={'例如：\n测试客户张三\n宝马4S测试群'}
            />
            <small>按企微左侧会话标题或原生 conversation_id 精确匹配（忽略大小写）。</small>
          </label>
          <label className="field">
            <span>忽略名单（黑名单，每行一个）</span>
            <textarea
              aria-label="会话忽略名单"
              rows={4}
              value={blockedText}
              onChange={event => { setBlockedText(event.target.value); setDirty(true); setMessage(''); }}
              placeholder={'例如：\n内部工作群\n文件传输助手'}
            />
            <small>命中忽略名单的会话永远不会自动回复。</small>
          </label>
        </div>

        <div className="field-pair">
          <label className="provider-enabled">
            <input
              type="checkbox"
              aria-label="允许群聊自动回复"
              checked={wecom.allow_groups}
              onChange={event => updateWeCom('allow_groups', event.target.checked)}
            />
            <span>允许群聊自动回复</span>
            <small>默认关闭，仅回复单聊。</small>
          </label>
          <label className="provider-enabled">
            <input
              type="checkbox"
              aria-label="群聊仅 @我 时回复"
              checked={wecom.reply_on_mention_only}
              onChange={event => updateWeCom('reply_on_mention_only', event.target.checked)}
            />
            <span>群聊仅 @我 时回复</span>
            <small>开启群聊回复时，仅被 @ 提及才触发回复。</small>
          </label>
        </div>

        <div className="field-pair">
          <label className="provider-enabled">
            <input
              type="checkbox"
              aria-label="自动通过好友申请"
              checked={wecom.auto_approve_friend_requests}
              onChange={event => updateWeCom('auto_approve_friend_requests', event.target.checked)}
            />
            <span>自动通过好友申请</span>
            <small>收到原生好友请求事件时自动点击通过。</small>
          </label>
          <label className="field">
            <span>通过好友欢迎语 <em>可选</em></span>
            <input
              aria-label="通过好友欢迎语"
              value={wecom.welcome_message}
              onChange={event => updateWeCom('welcome_message', event.target.value)}
              placeholder="您好，欢迎咨询宝马车型，请问想了解哪一款？"
            />
          </label>
        </div>
      </div>
    </section>

    <section className="config-section" aria-labelledby="wecom-llm-heading">
      <div className="section-heading">
        <span className="section-index">02</span>
        <div>
          <h2 id="wecom-llm-heading">企微文本大模型（OpenAI / DeepSeek 兼容）</h2>
          <p>用于企业微信文字对话生成；不传 max_tokens，不影响电话的火山 Seed-Realtime 语音链路。</p>
        </div>
      </div>
      <div className="form-content">
        <div className="field-pair">
          <label className="field">
            <span>API 地址</span>
            <input
              aria-label="文本 LLM API 地址"
              value={draft.llm.base_url}
              onChange={event => updateLlm('base_url', event.target.value)}
              placeholder="https://api.deepseek.com"
            />
          </label>
          <label className="field">
            <span>模型名称</span>
            <input
              aria-label="文本 LLM 模型名称"
              value={draft.llm.model}
              onChange={event => updateLlm('model', event.target.value)}
              placeholder="deepseek-flash"
            />
          </label>
        </div>
        <div className="field-pair">
          <label className="field">
            <span>API Key</span>
            <input
              aria-label="文本 LLM API Key"
              type="password"
              value={llmKey ?? ''}
              onChange={event => { setLlmKey(event.target.value); setDirty(true); setMessage(''); }}
              placeholder={draft.llm.api_key_set ? '已保存（留空保持不变）' : '填写 sk-...'}
            />
          </label>
          <label className="field">
            <span>推理强度（reasoning_effort）</span>
            <select
              aria-label="推理强度"
              value={draft.llm.reasoning_effort ?? ''}
              onChange={event => updateLlm('reasoning_effort', (event.target.value || null) as ReasoningEffort | null)}
            >
              <option value="">不传（使用模型默认）</option>
              <option value="none">none</option>
              <option value="low">low（推荐，响应快）</option>
              <option value="medium">medium</option>
              <option value="high">high</option>
              <option value="max">max</option>
            </select>
          </label>
        </div>
        <div className="field-pair">
          <label className="field">
            <span>思考模式（thinking）</span>
            <select
              aria-label="思考模式"
              value={draft.llm.thinking ?? ''}
              onChange={event => updateLlm('thinking', (event.target.value || null) as ThinkingMode | null)}
            >
              <option value="">不传（使用模型默认）</option>
              <option value="enabled">enabled</option>
              <option value="disabled">disabled</option>
            </select>
          </label>
          <label className="field">
            <span>请求超时 <em>秒</em></span>
            <input
              aria-label="文本 LLM 超时"
              type="number"
              min={5}
              max={300}
              step={1}
              value={draft.llm.timeout_seconds}
              onChange={event => updateLlm('timeout_seconds', Number(event.target.value))}
            />
          </label>
        </div>
      </div>
    </section>

    <section className="config-section" aria-labelledby="wecom-prompt-heading">
      <div className="section-heading">
        <span className="section-index">03</span>
        <div>
          <h2 id="wecom-prompt-heading">企业微信特化提示词</h2>
          <p>通用 SOP、三条一票否决合规红线与知识库已自动泛化适配企微；这里可补充企微专属规则。</p>
        </div>
      </div>
      <div className="form-content">
        <label className="field">
          <span>企业微信补充提示词 <em>可选</em></span>
          <textarea
            aria-label="企业微信补充提示词"
            rows={4}
            value={wecom.custom_instructions}
            onChange={event => updateWeCom('custom_instructions', event.target.value)}
            placeholder="例如：周末可优先邀约到晨宝金港店试驾；客户询问详细配置表时主动提醒可直接在此查看…"
          />
        </label>
      </div>
    </section>

    <section className="config-section" aria-labelledby="wecom-test-heading">
      <div className="section-heading">
        <span className="section-index">04</span>
        <div>
          <h2 id="wecom-test-heading">在线模拟测试与手动发送</h2>
          <p>先用模拟测试检验提示词、知识库和 DeepSeek 回复效果，再按需手动发消息给测试会话。</p>
        </div>
      </div>
      <div className="form-content">
        <div className="field-pair">
          <label className="field">
            <span>模拟客户名</span>
            <input value={simTarget} onChange={event => setSimTarget(event.target.value)} />
          </label>
          <label className="field">
            <span>模拟客户消息</span>
            <input
              value={simInput}
              onChange={event => setSimInput(event.target.value)}
              placeholder="例如：宝马3系现在优惠多少？和小米SU7比怎么样？"
            />
          </label>
        </div>
        <div className="heading-actions">
          <button type="button" className="button secondary" disabled={simBusy || !simInput.trim()} onClick={() => void runSimulate(false)}>
            {simBusy ? '生成中…' : '模拟企微回复'}
          </button>
          <button type="button" className="button secondary" disabled={simBusy || !simInput.trim()} onClick={() => void runSimulate(true)}>
            重置上下文并模拟
          </button>
        </div>
        {simError && <p className="error-message" role="alert">{simError}</p>}
        {simResult && (
          <div className="profile-panel">
            <div className="profile-heading">
              <strong>AI 模拟回复</strong>
              <span className={`lead-badge ${simResult.profile.lead_level}`}>{leadLabels[simResult.profile.lead_level]}</span>
            </div>
            <p>{simResult.reply}</p>
            <small>
              阶段：{simResult.stage} · 轮次：{simResult.message_count}
              {simResult.usage ? ` · Token ${simResult.usage.total_tokens}（入 ${simResult.usage.prompt_tokens} / 出 ${simResult.usage.completion_tokens}）` : ''}
            </small>
          </div>
        )}

        <hr />

        <div className="field-pair">
          <label className="field">
            <span>手动发送目标会话名</span>
            <input value={sendTarget} onChange={event => setSendTarget(event.target.value)} placeholder="企微左侧会话标题" />
          </label>
          <label className="field">
            <span>发送内容</span>
            <input value={sendText} onChange={event => setSendText(event.target.value)} placeholder="输入要发送的文字" />
          </label>
        </div>
        <div className="heading-actions">
          <label className="provider-enabled">
            <input type="checkbox" checked={sendDryRun} onChange={event => setSendDryRun(event.target.checked)} />
            <span>仅预演校验（dry_run）</span>
          </label>
          <button type="button" className="button secondary" disabled={sendBusy || !sendTarget.trim() || !sendText.trim()} onClick={() => void runManualSend()}>
            {sendBusy ? '发送中…' : sendDryRun ? '预演发送' : '发送到企微'}
          </button>
        </div>
        {sendError && <p className="error-message" role="alert">{sendError}</p>}
        {sendMessage && <p className="success-message"><Icon name="check" size={16} />{sendMessage}</p>}
      </div>
    </section>

    <div className="save-bar">
      <div aria-live="polite">
        {error ? <p className="error-message" role="alert">{error}</p>
          : message ? <p className="success-message"><Icon name="check" size={16} />{message}</p>
            : <p className="subtle">{dirty ? '有尚未保存的更改' : '保存后立即重新加载企微监听连接'}</p>}
      </div>
      <button className="button primary" type="submit" disabled={saving}>
        {saving ? '保存中…' : '保存配置'}
        <Icon name="arrow" size={17} />
      </button>
    </div>
  </form>;
}
