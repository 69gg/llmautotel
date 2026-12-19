import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { api } from '../api';
import { ModelsPage } from '../components/ModelsPage';
import { UsagePage } from '../components/UsagePage';
import { fixtureSettings } from './fixtures';

vi.mock('@pipecat-ai/small-webrtc-transport', () => ({ SmallWebRTCTransport: class {} }));

afterEach(() => vi.restoreAllMocks());

describe('账号区分、底噪设置与全账号用量统计', () => {
  it('ModelsPage 支持开关和调节拟真背景嘈杂声音量', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'settings').mockResolvedValue(fixtureSettings);
    const save = vi.spyOn(api, 'saveSettings').mockResolvedValue(fixtureSettings);
    render(<ModelsPage settings={fixtureSettings} onSave={vi.fn()} />);

    const toggle = screen.getByLabelText('启用拟真背景嘈杂声');
    expect(toggle).toBeChecked();
    await user.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(screen.getByLabelText('背景音量')).toBeDisabled();

    await user.click(toggle);
    expect(screen.getByLabelText('背景音量')).toBeEnabled();
    await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
    await waitFor(() => expect(save).toHaveBeenCalledOnce());
    expect(save.mock.calls[0][0].voice.ambient_noise_enabled).toBe(true);
  });

  it('UsagePage 展示全账号统计与当前账号标识，任何账号均可查看所有账号', async () => {
    vi.spyOn(api, 'usage').mockResolvedValue({
      totals: {
        account: 'all',
        call_count: 5,
        active_count: 0,
        total_duration_seconds: 185,
        duration_call_count: 2,
        token_call_count: 3,
        realtime_duration_seconds: 60,
        billable_minutes: 1,
        audio_input_seconds: 5.5,
        audio_output_seconds: 12.0,
        prompt_tokens: 1200,
        completion_tokens: 450,
        total_tokens: 1650,
        last_call_at: '2026-12-06T12:00:00Z',
      },
      accounts: [
        {
          account: 'llmautotel',
          call_count: 3,
          active_count: 0,
          total_duration_seconds: 125,
          duration_call_count: 0,
          token_call_count: 3,
          realtime_duration_seconds: 0,
          billable_minutes: 0,
          audio_input_seconds: 0,
          audio_output_seconds: 0,
          prompt_tokens: 1200,
          completion_tokens: 450,
          total_tokens: 1650,
          last_call_at: '2026-12-06T12:00:00Z',
        },
        {
          account: 'showcase',
          call_count: 2,
          active_count: 0,
          total_duration_seconds: 60,
          duration_call_count: 2,
          token_call_count: 0,
          realtime_duration_seconds: 60,
          billable_minutes: 1,
          audio_input_seconds: 5.5,
          audio_output_seconds: 12.0,
          prompt_tokens: 0,
          completion_tokens: 0,
          total_tokens: 0,
          last_call_at: '2026-12-06T11:30:00Z',
        },
      ],
      recent_calls: [
        {
          id: 'call-1',
          account: 'showcase',
          started_at: '2026-12-06T11:30:00Z',
          ended_at: '2026-12-06T11:31:00Z',
          status: 'ended',
          channel: 'browser',
          pipeline: 'seed_realtime',
          billing_mode: 'duration',
          duration_seconds: 60,
          billable_minutes: 1,
          usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, audio_input_seconds: 5.5, audio_output_seconds: 12.0 },
        },
      ],
    });

    render(<UsagePage currentUser="showcase" />);
    expect(await screen.findByText('全账号用量统计')).toBeInTheDocument();
    expect(screen.getAllByText('1,650').length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText('1 分钟').length).toBeGreaterThanOrEqual(2);
    expect(screen.getAllByText('—（按时长）').length).toBe(3);
    const accountsRegion = screen.getByRole('region', { name: '各账号通话与 Token 用量汇总' });
    expect(within(accountsRegion).getByText('llmautotel')).toBeInTheDocument();
    expect(within(accountsRegion).getByText('showcase')).toBeInTheDocument();
    expect(within(accountsRegion).getByText('当前账号')).toBeInTheDocument();
  });

  it('App 显示当前登录账号并可切换到用量统计页面', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'settings').mockResolvedValue(fixtureSettings);
    vi.spyOn(api, 'me').mockResolvedValue({ username: 'showcase' });
    vi.spyOn(api, 'telephonyProviders').mockResolvedValue([]);
    vi.spyOn(api, 'inboundProviders').mockResolvedValue([]);
    vi.spyOn(api, 'activeCall').mockResolvedValue(null);
    vi.spyOn(api, 'usage').mockResolvedValue({
      totals: {
        account: 'all',
        call_count: 0,
        active_count: 0,
        total_duration_seconds: 0,
        prompt_tokens: 0,
        completion_tokens: 0,
        total_tokens: 0,
        last_call_at: null,
      },
      accounts: [],
      recent_calls: [],
    });

    render(<App />);
    expect(await screen.findByText('当前账号 · showcase')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '搭建工作台' }));
    expect(await screen.findByRole('heading', { name: '搭建销售流程' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '用量统计' }));
    expect(await screen.findByRole('heading', { name: '全账号用量统计' })).toBeInTheDocument();
  });
});
