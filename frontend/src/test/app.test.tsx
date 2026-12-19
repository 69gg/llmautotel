import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { RTVIEventCallbacks } from '@pipecat-ai/client-js';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { api } from '../api';
import { fixtureSettings } from './fixtures';
import type { CallSummary } from '../types';

const fake = vi.hoisted(() => ({ callbacks: null as RTVIEventCallbacks | null, stop: vi.fn(), disconnect: vi.fn(), enableMic: vi.fn() }));
vi.mock('@pipecat-ai/small-webrtc-transport', () => ({ SmallWebRTCTransport: class {} }));
vi.mock('@pipecat-ai/client-js', () => ({
  LogLevel: { NONE: 0 },
  PipecatClient: class {
    constructor(options: { callbacks: RTVIEventCallbacks }) { fake.callbacks = options.callbacks; }
    setLogLevel() {}
    async initDevices() {}
    async connect() { fake.callbacks?.onBotReady?.({} as never); }
    async disconnect() { fake.disconnect(); fake.callbacks?.onDisconnected?.(); }
    tracks() { return { local: { audio: { stop: fake.stop, applyConstraints: async () => undefined } } }; }
    enableMic = fake.enableMic;
  },
}));

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(api, 'telephonyProviders').mockResolvedValue([]);
  vi.spyOn(api, 'inboundProviders').mockResolvedValue([]);
  vi.spyOn(api, 'activeCall').mockResolvedValue(null);
});
afterEach(() => vi.restoreAllMocks());

describe('工作台导航', () => {
  it('已填写目标与全部模型但产品资料为空时，开始通话不可用', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'settings').mockResolvedValue({
      ...fixtureSettings,
      sales: { ...fixtureSettings.sales, product_info: '' },
      asr: { ...fixtureSettings.asr, base_url: 'https://asr.test/v1', model: 'asr' },
      llm: { ...fixtureSettings.llm, base_url: 'https://llm.test/v1', model: 'llm' },
      tts: { ...fixtureSettings.tts, base_url: 'https://tts.test/v1', model: 'tts', voice: 'custom' },
    });
    const start = vi.spyOn(api, 'startCall');
    render(<App />);
    await user.click(await screen.findByRole('button', { name: '语音通话' }));
    const button = await screen.findByRole('button', { name: '开始通话' });
    expect(button).toBeDisabled();
    expect(screen.getByText('完整播放的文字会保留，打断前的生成内容用于下一轮背景')).toBeInTheDocument();
    await user.click(button);
    expect(start).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '语音通话' })).toHaveAttribute('aria-label', '语音通话');
  });

  it('开始后切换配置页仍维持当前通话，保存新配置不改变通话快照', async () => {
    vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => undefined);
    const user = userEvent.setup();
    const settings = {
      ...fixtureSettings,
      asr: { ...fixtureSettings.asr, base_url: 'https://asr.test/v1', model: 'asr' },
      llm: { ...fixtureSettings.llm, base_url: 'https://llm.test/v1', model: 'llm' },
      tts: { ...fixtureSettings.tts, base_url: 'https://tts.test/v1', model: 'tts', voice: 'custom' },
    };
    const record = { id: 'one', started_at: new Date().toISOString(), ended_at: null, status: 'active', end_reason: null, settings, transcript: [] };
    vi.spyOn(api, 'settings').mockResolvedValue(settings);
    vi.spyOn(api, 'startCall').mockResolvedValue({ call: record, connection: { webrtcRequestParams: { endpoint: '/api/offer?call_id=one' }, iceConfig: { iceServers: [] } } });
    vi.spyOn(api, 'endCall').mockResolvedValue({ ...record, ended_at: new Date().toISOString(), status: 'ended' });
    vi.spyOn(api, 'saveSettings').mockResolvedValue({ ...settings, sales: { ...settings.sales, goal: '新的目标' } });
    render(<App />);
    await user.click(await screen.findByRole('button', { name: '语音通话' }));
    await user.click(await screen.findByRole('button', { name: '开始通话' }));
    await screen.findByText('倾听中');
    await user.click(screen.getAllByRole('button', { name: '对话模式' })[0]);
    const goal = await screen.findByLabelText('销售目标');
    await user.clear(goal);
    await user.type(goal, '新的目标');
    await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
    await screen.findByText('已保存，下次通话将使用新配置。');
    expect(fake.disconnect).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: '语音通话' }));
    expect(await screen.findByText('倾听中')).toBeInTheDocument();
    expect(screen.getByText('介绍订阅服务')).toBeInTheDocument();
    expect(screen.queryByText('新的目标')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '挂断通话' }));
    await waitFor(() => expect(screen.getByText('通话已结束')).toBeInTheDocument());
    expect(fake.stop).toHaveBeenCalled();
    expect(fake.disconnect).toHaveBeenCalledTimes(1);
  });
});

it('仅对照当前账号已结束的浏览器试呼，自动换路且不影响下一通默认链路', async () => {
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => undefined);
  const user = userEvent.setup();
  const settings = { ...fixtureSettings, voice: { ...fixtureSettings.voice, pipeline: 'seed_realtime' as const } };
  const source: CallSummary = {
    id: 'origin', started_at: '2026-11-15T10:00:00Z', ended_at: '2026-11-15T10:01:00Z',
    status: 'ended', end_reason: 'user_hangup', account: 'demo', channel: 'browser',
    message_count: 2, goal: settings.sales.goal, pipeline: 'seed_realtime',
  };
  const record = {
    id: 'new', started_at: new Date().toISOString(), ended_at: null, status: 'active', end_reason: null,
    settings: { ...settings, voice: { ...settings.voice, pipeline: 'gpu' as const } },
    transcript: [], compare_with: source.id,
  };
  vi.spyOn(api, 'me').mockResolvedValue({ username: 'demo' });
  vi.spyOn(api, 'settings').mockResolvedValue(settings);
  vi.spyOn(api, 'calls').mockResolvedValue([
    { ...source, id: 'phone', channel: 'telephone' },
    { ...source, id: 'other', account: 'other' },
    { ...source, id: 'active', ended_at: null, status: 'active' },
    { ...source, id: 'local', pipeline: 'local' },
    { ...source, id: 'incomplete', can_compare: false },
    { ...source, can_compare: true, knowledge_date: '2026-11-15' },
    { ...source, id: 'older', pipeline: 'gpu' },
  ]);
  const save = vi.spyOn(api, 'saveSettings');
  const start = vi.spyOn(api, 'startCall').mockResolvedValue({
    call: record, connection: { webrtcRequestParams: { endpoint: '/api/offer?call_id=new' }, iceConfig: { iceServers: [] } },
  });
  vi.spyOn(api, 'endCall').mockResolvedValue({ ...record, ended_at: new Date().toISOString(), status: 'ended' });
  render(<App />);
  await user.click(await screen.findByRole('button', { name: '语音通话' }));
  const pipeline = await screen.findByLabelText('本次链路');
  const comparison = screen.getByLabelText('对照通话');
  await waitFor(() => expect(comparison).toBeEnabled());
  expect(within(comparison).getAllByRole('option').map(option => (option as HTMLOptionElement).value)).toEqual(['', 'origin', 'older']);
  await user.selectOptions(comparison, 'older');
  expect(pipeline).toHaveValue('seed_realtime');
  await user.selectOptions(comparison, 'origin');
  expect(pipeline).toHaveValue('gpu');
  expect(screen.getByText(/优惠按原通话的资料日期（2026-11-15）判断是否有效/)).toBeVisible();
  expect(pipeline).toBeDisabled();
  await user.click(screen.getByRole('button', { name: '开始对照通话' }));
  await screen.findByText('倾听中');
  expect(start).toHaveBeenCalledWith({ pipeline: 'gpu', compare_with: 'origin' });
  expect(screen.getByText('启智 OpenI 自部署 · 对照 #origin')).toBeInTheDocument();
  expect(screen.queryByLabelText('本次链路')).not.toBeInTheDocument();
  await user.click(screen.getByRole('button', { name: '挂断通话' }));
  expect(await screen.findByLabelText('本次链路')).toHaveValue('');
  expect(screen.getByLabelText('对照通话')).toHaveValue('');
  await user.click(screen.getByRole('button', { name: '再次通话' }));
  await screen.findByText('倾听中');
  expect(start).toHaveBeenLastCalledWith(undefined);
  expect(save).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button', { name: '挂断通话' }));
  await screen.findByText('通话已结束');
});

it('模型 API 未配置时可单次选择启智，历史加载失败仍能正常开始', async () => {
  vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => undefined);
  const user = userEvent.setup();
  vi.spyOn(api, 'me').mockResolvedValue({ username: 'demo' });
  vi.spyOn(api, 'settings').mockResolvedValue(fixtureSettings);
  vi.spyOn(api, 'calls').mockRejectedValue(new Error('读取失败'));
  const start = vi.spyOn(api, 'startCall').mockRejectedValue(new Error('服务不可用'));
  render(<App />);
  await user.click(await screen.findByRole('button', { name: '语音通话' }));
  const button = await screen.findByRole('button', { name: '开始通话' });
  expect(button).toBeDisabled();
  await user.selectOptions(screen.getByLabelText('本次链路'), 'gpu');
  expect(button).toBeEnabled();
  await user.click(button);
  await screen.findByRole('alert');
  expect(start).toHaveBeenCalledWith({ pipeline: 'gpu' });
});

it('DeepSeek 语音不要求模型和音色，网页开始按钮可用', async () => {
  const user = userEvent.setup();
  vi.spyOn(api, 'settings').mockResolvedValue({
    ...fixtureSettings,
    asr: { ...fixtureSettings.asr, protocol: 'deepseek', base_url: 'https://asr.test/v1' },
    llm: { ...fixtureSettings.llm, base_url: 'https://llm.test/v1', model: 'llm' },
    tts: { ...fixtureSettings.tts, protocol: 'deepseek', base_url: 'https://tts.test/v1' },
  });
  const start = vi.spyOn(api, 'startCall');
  render(<App />);
  await user.click(await screen.findByRole('button', { name: '语音通话' }));
  expect(await screen.findByRole('button', { name: '开始通话' })).toBeEnabled();
  expect(start).not.toHaveBeenCalled();
});

it('Seed 主站只在本页接入 Seed，选中 Seed 历史后转到启智对照', async () => {
  const user = userEvent.setup();
  vi.spyOn(api, 'me').mockResolvedValue({ username: 'demo', site: 'seed' });
  vi.spyOn(api, 'settings').mockResolvedValue({
    ...fixtureSettings, voice: { ...fixtureSettings.voice, pipeline: 'seed_realtime' },
  });
  vi.spyOn(api, 'calls').mockResolvedValue([{
    id: 'first', started_at: '2026-12-19T09:00:00Z', ended_at: '2026-12-19T09:01:00Z',
    status: 'ended', account: 'demo', channel: 'browser', pipeline: 'seed_realtime',
    message_count: 2, goal: '试呼', end_reason: 'user_hangup',
  }]);
  render(<App />);
  expect(screen.getByRole('button', { name: '语音通话' })).toHaveAttribute('aria-current', 'page');
  expect(await screen.findByRole('link', { name: '启智 GPU 直连' })).toHaveAttribute('href', '/api/openi/launch');
  expect(screen.queryByLabelText('本次链路')).toBeNull();
  await user.selectOptions(await screen.findByLabelText('对照通话'), 'first');
  expect(screen.getByRole('link', { name: '去启智对照' })).toHaveAttribute('href', '/api/openi/launch?compare_with=first');
});
