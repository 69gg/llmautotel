import { useEffect, useRef, useState } from 'react';
import { api } from '../api';
import { activeConversation, conversationMode, conversationTitle, callSource, pipelineLabels, leadLabels, profileFieldLabels, type CallRecord, type CallSummary, type CustomerProfileOutput } from '../types';
import { duration } from './CallPage';
import { Icon } from './Icon';
import { LatencyDetails } from './LatencyDetails';

const reasons: Record<string, string> = { user_hangup: '用户挂断', ai_hangup: 'AI 确认结束', wecom_reset: '企微会话重置', connection_lost: '连接中断', disconnected: '连接中断', connection_timeout: '连接超时', server_shutdown: '服务关闭', server_restarted: '服务重新启动', model_error: '模型请求失败', internal_error: '服务处理异常', busy: '被叫忙线', no_answer: '无人接听', rejected: '被叫拒接', call_failed: '外呼失败', provider_error: '电话接入失败', media_error: '电话音频接入失败' };
const statuses: Record<string, string> = { connecting: '连接中', active: '通话中', ended: '已结束', failed: '异常结束' };
const profileKeys = ['call_status', 'purchase_plan', 'budget', 'intended_model', 'intended_trim', 'trade_in', 'payment_method', 'customer_region', 'wechat_intent'] as const;
const isActive = (call: CallSummary | CallRecord) => ['connecting', 'active'].includes(call.status);
const time = (value: string) => new Date(value).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
const errorText = (cause: unknown) => cause instanceof Error ? cause.message : '记录加载失败，请重试。';

function DeleteDialog({ call, pending, onCancel, onDelete }: { call: CallRecord; pending: boolean; onCancel: () => void; onDelete: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => { element?.close(); };
  }, []);
  return <dialog className="delete-dialog" ref={dialog} onCancel={event => { event.preventDefault(); if (!pending) onCancel(); }} aria-labelledby="delete-title" aria-describedby="delete-description"><p className="eyebrow">本机记录</p><h2 id="delete-title">删除这通记录？</h2><p id="delete-description">{time(call.started_at)} 的对话文字与配置快照将从本机删除。</p><div className="dialog-actions"><button className="button secondary" autoFocus disabled={pending} onClick={onCancel}>取消</button><button className="button danger" disabled={pending} onClick={onDelete}>{pending ? '删除中…' : '确认删除'}</button></div></dialog>;
}

export function HistoryPage() {
  const [calls, setCalls] = useState<CallSummary[] | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<CallRecord | null>(null);
  const [profile, setProfile] = useState<CustomerProfileOutput | null>(null);
  const [listError, setListError] = useState('');
  const [detailError, setDetailError] = useState('');
  const [deleteError, setDeleteError] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [revision, setRevision] = useState(0);
  const [confirmation, setConfirmation] = useState<CallRecord | null>(null);
  const [deleting, setDeleting] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setListError('');
    setRefreshing(true);
    api.calls(controller.signal).then(records => {
      if (controller.signal.aborted) return;
      setCalls(records);
      setSelected(previous => records.some(record => record.id === previous) ? previous : records[0]?.id ?? null);
    }).catch(cause => {
      if (!controller.signal.aborted) setListError(errorText(cause));
    }).finally(() => {
      if (!controller.signal.aborted) setRefreshing(false);
    });
    return () => controller.abort();
  }, [revision]);

  useEffect(() => {
    const controller = new AbortController();
    setDetail(null);
    setProfile(null);
    setDetailError('');
    setDeleteError('');
    if (!selected) { setLoadingDetail(false); return () => controller.abort(); }
    setLoadingDetail(true);
    api.call(selected, controller.signal).then(record => {
      if (!controller.signal.aborted) setDetail(record);
    }).catch(cause => {
      if (!controller.signal.aborted) setDetailError(errorText(cause));
    }).finally(() => {
      if (!controller.signal.aborted) setLoadingDetail(false);
    });
    api.profile(selected, controller.signal).then(value => {
      if (!controller.signal.aborted) setProfile(value);
    }).catch(() => {
      if (!controller.signal.aborted) setProfile(null);
    });
    return () => controller.abort();
  }, [selected, revision]);

  const source = detail?.compare_with ? calls?.find(call => call.id === detail.compare_with) : undefined;
  const usesVoice = detail && detail.channel !== 'wecom' && detail.provider !== 'aliyun' && detail.provider !== 'tencent';

  function refresh() { setRevision(value => value + 1); }

  async function remove() {
    if (!confirmation || deleting) return;
    const id = confirmation.id;
    setDeleting(true);
    setDeleteError('');
    try {
      await api.deleteCall(id);
      setConfirmation(null);
      setCalls(previous => previous?.filter(call => call.id !== id) ?? []);
      setSelected(previous => previous === id ? null : previous);
      refresh();
    } catch (cause) {
      setDeleteError(errorText(cause));
      setConfirmation(null);
    } finally {
      setDeleting(false);
    }
  }

  return <div className="history-page">
    <div className="page-heading"><div><p className="eyebrow">文字历史</p><h1>回看你的对话</h1><p className="subtle">查看本机保存的来电、外呼与对话配置快照。</p></div><div className="heading-actions"><a className="button secondary" href="/api/crm/exports?format=csv" download>导出档案 CSV</a><a className="button secondary" href="/api/crm/exports?format=jsonl" download>JSONL</a><button className="button secondary" disabled={refreshing || deleting} onClick={refresh}><Icon name="history" size={16} />{refreshing ? '刷新中…' : '刷新记录'}</button></div></div>
    {listError && <div className="history-alert" role="alert"><p>{listError}</p><button className="text-button" onClick={refresh}>重试</button></div>}
    {calls === null ? !listError && <div className="history-loading" role="status"><span className="loading-ring" /><p>正在读取通话记录…</p></div> : calls.length === 0 ? <div className="empty-state history-empty"><div className="empty-symbol"><Icon name="history" size={30} /></div><h2>还没有通话记录</h2><p>开始一次语音通话后，文字记录会保存在这里。</p></div> : <div className="history-layout"><section className="history-list" aria-label="通话列表"><div className="history-list-heading"><span>全部通话</span><span>{calls.length} 通</span></div>{calls.map(call => <button className={`history-row ${selected === call.id ? 'selected' : ''}`} key={call.id} onClick={() => setSelected(call.id)} aria-pressed={selected === call.id} aria-label={`查看 ${time(call.started_at)} ${call.goal || '未填写目标'} 的通话`}><div className="history-row-meta"><time>{time(call.started_at)}</time><span className={`record-status ${isActive(call) ? 'active' : call.status === 'failed' ? 'failed' : ''}`}>{statuses[call.status] ?? call.status}</span></div><p>{call.goal || '未填写目标'}</p><div className="history-row-bottom"><span>{call.message_count} 条对话 · {call.channel === 'wecom' ? '企业微信' : call.channel === 'telephone' ? call.direction === 'inbound' ? '电话来电' : '电话外呼' : call.pipeline ? pipelineLabels[call.pipeline] : '浏览器语音'}{call.compare_with && ' · 对照'}</span><span>{call.ended_at ? duration(call.started_at, call.ended_at) : '进行中'}<Icon name="arrow" size={13} /></span></div></button>)}</section><section className="history-detail" aria-label="记录详情">{loadingDetail ? <div className="history-loading" role="status"><span className="loading-ring" /><p>正在读取对话文字…</p></div> : detailError ? <div className="history-detail-error"><p className="error-message" role="alert">{detailError}</p><button className="button secondary" onClick={refresh}>重新读取</button></div> : detail ? <>
      <div className="record-heading"><div><p className="eyebrow">{new Date(detail.started_at).getFullYear()} · {time(detail.started_at)}</p><h2>对话详情</h2></div><button className="text-button delete-record" disabled={isActive(detail) || deleting} onClick={() => setConfirmation(detail)} title={isActive(detail) ? '通话进行中，结束后可以删除' : undefined}>删除记录</button></div>
      {deleteError && <div className="history-alert" role="alert"><p>{deleteError}</p><button className="text-button" onClick={refresh}>刷新状态</button></div>}
      <div className="record-facts"><div><span>通话时长</span><p>{detail.ended_at ? duration(detail.started_at, detail.ended_at) : '进行中'}</p></div><div><span>结束原因</span><p>{detail.end_reason ? reasons[detail.end_reason] ?? detail.end_reason : '尚未结束'}</p></div>{detail.usage && detail.usage.total_tokens > 0 && <div><span>Token 用量</span><p>{detail.usage.total_tokens.toLocaleString('zh-CN')}（输入 {detail.usage.prompt_tokens} / 输出 {detail.usage.completion_tokens}）</p></div>}</div>
      <div className="record-source"><span>通话来源</span><p>{callSource(detail)}{detail.account ? ` · 账号 ${detail.account}` : ''}</p></div>
      {usesVoice && <div className="record-source">
        <span>处理链路</span>
        <p>{pipelineLabels[detail.settings.voice?.pipeline ?? 'local']}{detail.compare_with && <>{' · '}
          {source ? <button type="button" className="text-button" onClick={() => setSelected(source.id)}>
            查看对照原通话 · {time(source.started_at)}{source.pipeline && ` · ${pipelineLabels[source.pipeline]}`}
          </button> : `对照原通话 #${detail.compare_with.slice(0, 8)} 已不在列表中`}
        </>}</p>
      </div>}
      <div className="record-goal"><span>{conversationMode(detail.settings) === 'sales' ? '本次目标' : '本次模式'}</span><p>{conversationTitle(detail.settings)}</p></div>
      {profile && <section className="profile-panel" aria-label="客户档案"><div className="profile-heading"><strong>客户档案</strong><span className={`lead-badge ${profile.lead_level}`}>{leadLabels[profile.lead_level]}</span></div><dl className="profile-fields">{profileKeys.map(key => profile[key] ? <div key={key}><dt>{profileFieldLabels[key]}</dt><dd>{String(profile[key])}</dd></div> : null)}</dl>{profile.conversation_summary && <p className="profile-summary">{profile.conversation_summary}</p>}<div className="profile-flags">{profile.needs_human && <span className="flag-warn">需要人工跟进</span>}{profile.do_not_call && <span className="flag-danger">已登记禁止联系</span>}{profile.follow_up_action === 'wechat_follow_up' && <span className="flag-info">微信跟进</span>}{profile.follow_up_action === 'schedule_store_visit' && <span className="flag-info">邀约到店</span>}</div></section>}
      <LatencyDetails entries={detail.latencies ?? []} /><div className="record-transcript">{detail.transcript.length ? detail.transcript.map((entry, index) => <div className={`transcript-entry ${entry.role}`} key={`${entry.timestamp}-${index}`}><div className="transcript-meta"><span>{entry.role === 'assistant' ? 'AI 助手' : '你'}</span><time>{new Date(entry.timestamp).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })}</time></div><p>{entry.text}</p>{entry.interrupted && <span className="interrupted-label">已打断 · 播放未完成</span>}</div>) : <p className="record-no-text">这通对话没有产生文字记录。</p>}</div>
      <details className="snapshot-details"><summary>查看本次配置快照<Icon name="arrow" size={13} /></summary><dl><dt>对话模式</dt><dd>{conversationMode(detail.settings) === 'sales' ? '销售推介' : '产品咨询'}</dd><dt>产品资料</dt><dd>{activeConversation(detail.settings).product_info || '未填写'}</dd><dt>话术要求</dt><dd>{activeConversation(detail.settings).instructions || '未填写'}</dd><dt>本次开场白</dt><dd>{activeConversation(detail.settings).opening || '自动生成'}</dd>
        {usesVoice && detail.settings.voice?.pipeline === 'seed_realtime' ? <>
          <dt>Seed-Realtime 音色</dt><dd>{detail.settings.voice.seed_realtime_voice || '服务默认音色'}</dd>
        </> : <>{(['asr', 'llm', 'tts'] as const).map(provider => <div className="snapshot-provider" key={provider}><dt>{provider.toUpperCase()} 模型</dt><dd>{provider !== 'llm' && detail.settings[provider].protocol === 'deepseek' ? 'DeepSeek 工具（无需模型名）' : detail.settings[provider].model || '未填写'}<small>{detail.settings[provider].base_url || '未填写 API 地址'}</small></dd></div>)}<dt>音色与采样率</dt><dd>{detail.settings.tts.voice || (detail.settings.tts.protocol === 'deepseek' ? '服务默认音色' : '未填写音色')} · {detail.settings.tts.sample_rate} Hz</dd>{detail.settings.tts.protocol === 'deepseek' && <><dt>TTS 文字输入</dt><dd>{(detail.settings.tts.streaming_input ?? true) ? '双向流式' : 'HTTP 分句'}</dd></>}</>}
      </dl></details>
    </> : <div className="history-detail-error"><p className="subtle">选择一通记录，查看对话文字。</p></div>}</section></div>}
    {confirmation && <DeleteDialog call={confirmation} pending={deleting} onCancel={() => setConfirmation(null)} onDelete={() => void remove()} />}
  </div>;
}
