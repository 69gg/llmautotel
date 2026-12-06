import { useEffect, useState } from 'react';
import { api } from '../api';
import type { UsageSummary } from '../types';
import { Icon } from './Icon';

function formatSeconds(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  const hours = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hours > 0) return `${hours} 小时 ${mins} 分 ${secs} 秒`;
  if (mins > 0) return `${mins} 分 ${secs} 秒`;
  return `${secs} 秒`;
}

function formatTokens(count: number): string {
  return count.toLocaleString('zh-CN');
}

function formatAudioSeconds(seconds: number | undefined): string {
  const val = Math.max(0, seconds ?? 0);
  return `${val.toFixed(1)} 秒`;
}

function formatTime(value: string | null): string {
  if (!value) return '—';
  return new Date(value).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false });
}

export function UsagePage({ currentUser }: { currentUser: string | null }) {
  const [summary, setSummary] = useState<UsageSummary | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setError('');
    setLoading(true);
    api.usage(controller.signal).then(data => {
      if (!controller.signal.aborted) setSummary(data);
    }).catch(cause => {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : '用量统计加载失败，请重试。');
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [revision]);

  return <div className="usage-page">
    <div className="page-heading">
      <div>
        <p className="eyebrow">账号用量</p>
        <h1>全账号用量统计</h1>
        <p className="subtle">所有账号权限一致，均可查看全部账号的通话次数、通话时长与 Token 用量。</p>
      </div>
      <button className="button secondary" disabled={loading} onClick={() => setRevision(v => v + 1)}>
        <Icon name="history" size={16} />{loading ? '刷新中…' : '刷新统计'}
      </button>
    </div>

    {error && <div className="history-alert" role="alert"><p>{error}</p><button className="text-button" onClick={() => setRevision(v => v + 1)}>重试</button></div>}

    {!summary ? !error && <div className="history-loading" role="status"><span className="loading-ring" /><p>正在统计用量数据…</p></div> : <>
      <div className="usage-cards" aria-label="汇总指标">
        <div className="usage-card"><span>总通话次数</span><strong>{summary.totals.call_count}</strong><small>进行中 {summary.totals.active_count} 通</small></div>
        <div className="usage-card"><span>总通话时长</span><strong>{formatSeconds(summary.totals.total_duration_seconds)}</strong><small>累计 {summary.totals.total_duration_seconds.toFixed(1)} 秒</small></div>
        <div className="usage-card"><span>实时模型按时长计费</span><strong>{summary.totals.billable_minutes ?? 0} 分钟</strong><small>共 {summary.totals.duration_call_count ?? 0} 通 · 实际 {formatSeconds(summary.totals.realtime_duration_seconds ?? 0)} · 音频入 {formatAudioSeconds(summary.totals.audio_input_seconds)} / 出 {formatAudioSeconds(summary.totals.audio_output_seconds)}</small></div>
        <div className="usage-card"><span>Token 模型用量</span><strong>{formatTokens(summary.totals.total_tokens)}</strong><small>按 Token 计费 {summary.totals.token_call_count ?? 0} 通 · 输入 {formatTokens(summary.totals.prompt_tokens)} · 输出 {formatTokens(summary.totals.completion_tokens)}</small></div>
      </div>

      <section className="config-section" aria-labelledby="accounts-usage-heading">
        <div className="section-heading"><span className="section-index">01</span><div><h2 id="accounts-usage-heading">按账号统计</h2><p>按操作账号汇总通话次数、时长、实时语音计费分钟与模型 Token。</p></div></div>
        <div className="form-content">
          <div className="table-wrapper" tabIndex={0} role="region" aria-labelledby="accounts-usage-caption">
            <table className="latency-table usage-table">
              <caption id="accounts-usage-caption">各账号通话与 Token 用量汇总</caption>
              <thead>
                <tr>
                  <th scope="col">账号</th>
                  <th scope="col">通话次数</th>
                  <th scope="col">通话时长</th>
                  <th scope="col">按时长计费</th>
                  <th scope="col">输入 / 输出音频</th>
                  <th scope="col">输入 Token</th>
                  <th scope="col">输出 Token</th>
                  <th scope="col">总 Token</th>
                  <th scope="col">最近通话</th>
                </tr>
              </thead>
              <tbody>
                {summary.accounts.map(item => {
                  const durationOnly = item.total_tokens === 0 && (item.duration_call_count ?? 0) > 0 && (item.token_call_count ?? 0) === 0;
                  return (
                    <tr key={item.account}>
                      <th scope="row">
                        <span>{item.account}</span>
                        {currentUser && item.account === currentUser && <span className="account-badge">当前账号</span>}
                      </th>
                      <td>{item.call_count}</td>
                      <td>{formatSeconds(item.total_duration_seconds)}</td>
                      <td>{(item.billable_minutes ?? 0) > 0 ? `${item.billable_minutes} 分钟` : '—'}</td>
                      <td>{`${formatAudioSeconds(item.audio_input_seconds)} / ${formatAudioSeconds(item.audio_output_seconds)}`}</td>
                      <td>{durationOnly ? '—（按时长）' : formatTokens(item.prompt_tokens)}</td>
                      <td>{durationOnly ? '—（按时长）' : formatTokens(item.completion_tokens)}</td>
                      <td>{durationOnly ? '—（按时长）' : formatTokens(item.total_tokens)}</td>
                      <td>{formatTime(item.last_call_at)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className="privacy-note">注：豆包端到端实时语音（Seed-Realtime）由火山引擎按通话分钟计费，服务端不返回 Token 明细；级联管线与返回 usage 的模型按实际输入/输出 Token 累计。</p>
        </div>
      </section>

      <section className="config-section" aria-labelledby="recent-usage-heading">
        <div className="section-heading"><span className="section-index">02</span><div><h2 id="recent-usage-heading">近期通话明细</h2><p>最近 30 通通话的账号归属、计费方式与用量。</p></div></div>
        <div className="form-content">
          {summary.recent_calls.length === 0 ? <p className="subtle">暂无通话记录。</p> : (
            <div className="table-wrapper" tabIndex={0} role="region" aria-labelledby="recent-usage-caption">
              <table className="latency-table usage-table">
                <caption id="recent-usage-caption">近期通话账号与用量明细</caption>
                <thead>
                  <tr>
                    <th scope="col">开始时间</th>
                    <th scope="col">账号</th>
                    <th scope="col">通道</th>
                    <th scope="col">链路</th>
                    <th scope="col">时长</th>
                    <th scope="col">计费方式</th>
                    <th scope="col">用量统计</th>
                  </tr>
                </thead>
                <tbody>
                  {summary.recent_calls.map(call => {
                    const isDuration = call.billing_mode === 'duration' || (call.usage.total_tokens === 0 && call.pipeline === 'seed_realtime');
                    const audioIn = call.usage.audio_input_seconds ?? 0;
                    const audioOut = call.usage.audio_output_seconds ?? 0;
                    const audioLabel = audioIn > 0 || audioOut > 0 ? `（音频入 ${audioIn.toFixed(1)}s / 出 ${audioOut.toFixed(1)}s）` : '';
                    return (
                      <tr key={call.id}>
                        <th scope="row">{formatTime(call.started_at)}</th>
                        <td>{call.account}</td>
                        <td>{call.channel === 'telephone' ? '电话' : '浏览器'}</td>
                        <td>{call.pipeline}</td>
                        <td>{formatSeconds(call.duration_seconds)}</td>
                        <td>{isDuration ? '按时长（分钟）' : '按 Token'}</td>
                        <td>
                          {isDuration
                            ? `${call.billable_minutes ?? Math.max(call.duration_seconds > 0 ? 1 : 0, Math.ceil(call.duration_seconds / 60))} 分钟${audioLabel}`
                            : `${formatTokens(call.usage.total_tokens)} Token${audioLabel}`}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </section>
    </>}
  </div>;
}
