import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ConversationPage } from '../components/ConversationPage';
import { KnowledgePage } from '../components/KnowledgePage';
import { ModelsPage } from '../components/ModelsPage';
import { api } from '../api';
import { isRealtimePipeline, settingsUpdate, voiceModelsConfigured } from '../types';
import { fixtureSettings } from './fixtures';

afterEach(() => vi.restoreAllMocks());

describe('配置中的密钥处理', () => {
  it('空输入保留密钥，显式清除发送 null，回读标记不进入提交', () => {
    const body = settingsUpdate(fixtureSettings, { asr: '', llm: 'new-secret', tts: null });
    expect(body.asr).not.toHaveProperty('api_key');
    expect(body.asr).not.toHaveProperty('api_key_set');
    expect(body.llm.api_key).toBe('new-secret');
    expect(body.tts.api_key).toBeNull();
    expect(body.voice).toEqual(fixtureSettings.voice);
  });

  it('保存失败保留编辑内容并显示错误，允许再次保存', async () => {
    const user = userEvent.setup();
    const save = vi.spyOn(api, 'saveSettings').mockRejectedValue(new Error('连接失败'));
    render(<ConversationPage settings={fixtureSettings} onSave={vi.fn()} />);
    await user.type(screen.getByLabelText('销售目标'), '新目标');
    await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
    expect(await screen.findByRole('alert')).toHaveTextContent('连接失败');
    expect(screen.getByLabelText('销售目标')).toHaveValue('介绍订阅服务新目标');
    expect(screen.getAllByRole('button', { name: '保存配置' })[0]).toBeEnabled();
    save.mockRestore();
  });
});

describe('模型连接与音色配置', () => {
  it('修改默认链路前重读最新资料，保留其他账号刚改的知识库、话术和语音参数', async () => {
    const user = userEvent.setup();
    const latest = {
      ...fixtureSettings,
      knowledge: { ...fixtureSettings.knowledge!, store: { ...fixtureSettings.knowledge!.store, dealer_name: '更新后的门店' } },
      sales: { ...fixtureSettings.sales, instructions: '按刚发布的流程介绍' },
      voice: { ...fixtureSettings.voice, playback_speed: 1.2, seed_realtime_voice: 'S_new' },
    };
    vi.spyOn(api, 'settings').mockResolvedValue(latest);
    const save = vi.spyOn(api, 'saveSettings').mockResolvedValue(latest);
    render(<ModelsPage settings={fixtureSettings} onSave={vi.fn()} />);
    await user.selectOptions(screen.getByRole('combobox', { name: '处理链路' }), 'gpu');
    await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
    await waitFor(() => expect(save).toHaveBeenCalledOnce());
    const body = save.mock.calls[0][0];
    expect(body.knowledge).toEqual(latest.knowledge);
    expect(body.sales).toEqual(latest.sales);
    expect(body.voice).toEqual({ ...latest.voice, pipeline: 'gpu' });
  });

  it('可切换到 Seed-Realtime 并调整目录音色与语音节奏', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'settings').mockResolvedValue(fixtureSettings);
    const save = vi.spyOn(api, 'saveSettings').mockResolvedValue(fixtureSettings);
    render(<ModelsPage settings={fixtureSettings} onSave={vi.fn()} />);
    await user.selectOptions(screen.getByRole('combobox', { name: '处理链路' }), 'seed_realtime');
    await user.selectOptions(screen.getByLabelText('Seed-Realtime 音色'), 'zh_male_liufei_uranus_bigtts');
    await user.clear(screen.getByLabelText('播放语速'));
    await user.type(screen.getByLabelText('播放语速'), '1.15');
    await user.selectOptions(screen.getByLabelText('合成断句'), 'sentence');
    await user.clear(screen.getByLabelText('停口确认'));
    await user.type(screen.getByLabelText('停口确认'), '0.25');
    await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
    await waitFor(() => expect(save).toHaveBeenCalledOnce());
    expect(save.mock.calls[0][0].voice).toMatchObject({
      pipeline: 'seed_realtime',
      seed_realtime_voice: 'zh_male_liufei_uranus_bigtts',
      playback_speed: 1.15,
      response_chunking: 'sentence',
      vad_stop_seconds: 0.25,
    });
  });

  it('启智和 Seed 来回切换保留音色、业务资料和文本模型，保存时不覆盖密钥', async () => {
    const user = userEvent.setup();
    const settings = {
      ...fixtureSettings,
      voice: { ...fixtureSettings.voice, pipeline: 'seed_realtime' as const, seed_realtime_voice: 'S_demo' },
      llm: { ...fixtureSettings.llm, base_url: 'https://text.test/v1', model: 'text', api_key_set: true },
    };
    vi.spyOn(api, 'settings').mockResolvedValue(settings);
    const save = vi.spyOn(api, 'saveSettings').mockImplementation(async body => ({ ...settings, voice: body.voice }));
    render(<ModelsPage settings={settings} onSave={vi.fn()} />);
    const pipeline = screen.getByRole('combobox', { name: '处理链路' });
    for (const choice of ['gpu', 'seed_realtime']) {
      await user.selectOptions(pipeline, choice);
      await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
      const body = save.mock.calls.at(-1)![0];
      expect(body.voice).toEqual({ ...settings.voice, pipeline: choice });
      expect(body.llm).toMatchObject({ base_url: settings.llm.base_url, model: settings.llm.model });
      expect(body.knowledge).toEqual(settings.knowledge);
      expect(body.sop).toEqual(settings.sop);
      for (const provider of [body.asr, body.llm, body.tts]) {
        expect(provider).not.toHaveProperty('api_key');
        expect(provider).not.toHaveProperty('api_key_set');
      }
    }
  });

  it.each(['local', 'qwen_realtime', 'gpu'] as const)('只调整语速会保留原有 %s 链路', async pipeline => {
    const user = userEvent.setup();
    const settings = { ...fixtureSettings, voice: { ...fixtureSettings.voice, pipeline } };
    vi.spyOn(api, 'settings').mockResolvedValue(settings);
    const save = vi.spyOn(api, 'saveSettings').mockResolvedValue(settings);
    render(<ModelsPage settings={settings} onSave={vi.fn()} />);
    expect(screen.getByRole('combobox', { name: '处理链路' })).toHaveValue(pipeline);
    await user.clear(screen.getByLabelText('播放语速'));
    await user.type(screen.getByLabelText('播放语速'), '1.1');
    await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
    expect(save.mock.calls[0][0].voice).toMatchObject({ pipeline, playback_speed: 1.1 });
  });

  it('支持切换自定义音色 ID', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'settings').mockResolvedValue(fixtureSettings);
    const save = vi.spyOn(api, 'saveSettings').mockResolvedValue(fixtureSettings);
    render(<ModelsPage settings={fixtureSettings} onSave={vi.fn()} />);
    await user.selectOptions(screen.getByLabelText('Seed-Realtime 音色'), '__custom__');
    const customInput = screen.getByLabelText('自定义音色 ID');
    await user.clear(customInput);
    await user.type(customInput, 'S_custom_voice');
    await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
    await waitFor(() => expect(save).toHaveBeenCalledOnce());
    expect(save.mock.calls[0][0].voice.seed_realtime_voice).toBe('S_custom_voice');
  });
});

describe('知识库与外呼策略配置', () => {
  it('可新增门店信息、车型与外呼禁呼号码', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'outboundContacts').mockResolvedValue([]);
    const setDnc = vi.spyOn(api, 'setDoNotCall').mockResolvedValue({ number: '13800000000', do_not_call: true });
    const save = vi.spyOn(api, 'saveSettings').mockResolvedValue(fixtureSettings);
    render(<KnowledgePage settings={fixtureSettings} onSave={vi.fn()} />);
    await user.type(screen.getByLabelText('经销商名称'), '三元桥测试店');
    await user.click(screen.getByRole('button', { name: '+ 添加车型' }));
    await user.type(screen.getByLabelText('车型 1 名称'), '亚洲龙');
    await user.type(screen.getByLabelText('禁呼号码'), '13800000000');
    await user.click(screen.getByRole('button', { name: '+ 加入禁呼名单' }));
    await waitFor(() => expect(setDnc).toHaveBeenCalledWith('13800000000', true, ''));
    await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
    await waitFor(() => expect(save).toHaveBeenCalledOnce());
    expect(save.mock.calls[0][0].knowledge?.store.dealer_name).toBe('三元桥测试店');
    expect(save.mock.calls[0][0].knowledge?.models[0].name).toBe('亚洲龙');
  });

  it('外呼策略开关与次数上限保存', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'outboundContacts').mockResolvedValue([]);
    const save = vi.spyOn(api, 'saveSettings').mockResolvedValue(fixtureSettings);
    render(<KnowledgePage settings={fixtureSettings} onSave={vi.fn()} />);
    await user.click(screen.getByLabelText('启用外呼策略'));
    await user.clear(screen.getByLabelText('单号码累计拨打次数'));
    await user.type(screen.getByLabelText('单号码累计拨打次数'), '5');
    await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
    await waitFor(() => expect(save).toHaveBeenCalledOnce());
    expect(save.mock.calls[0][0].outbound).toMatchObject({ enabled: true, max_attempts_per_contact: 5 });
  });

  it('展示拨打记录并可切换禁呼状态', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'outboundContacts').mockResolvedValue([
      { number: '13800000000', attempts: 2, last_status: 'no_answer', last_attempt_at: '2026-12-02T04:00:00+00:00', do_not_call: false, do_not_call_reason: '', updated_at: '' },
    ]);
    const setDoNotCall = vi.spyOn(api, 'setDoNotCall').mockResolvedValue({ number: '13800000000', do_not_call: true });
    render(<KnowledgePage settings={fixtureSettings} onSave={vi.fn()} />);
    expect(await screen.findByText('13800000000')).toBeInTheDocument();
    expect(screen.getByText('无人接听')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '加入禁呼 13800000000' }));
    expect(setDoNotCall).toHaveBeenCalledWith('13800000000', true);
  });
});

describe('实时链路配置校验', () => {
  it('端到端实时语音不再要求三组本机模型', () => {
    const realtime = { ...fixtureSettings, voice: { ...fixtureSettings.voice, pipeline: 'qwen_realtime' as const } };
    const seed = { ...fixtureSettings, voice: { ...fixtureSettings.voice, pipeline: 'seed_realtime' as const } };
    expect(isRealtimePipeline(realtime.voice.pipeline)).toBe(true);
    expect(voiceModelsConfigured(realtime)).toBe(true);
    expect(voiceModelsConfigured(seed)).toBe(true);
    expect(voiceModelsConfigured(fixtureSettings, 'gpu')).toBe(true);
    expect(voiceModelsConfigured(fixtureSettings)).toBe(false);
  });

  it('已保存 Seed-Realtime 时可选择启智，并展示火山目录音色', () => {
    render(<ModelsPage settings={{ ...fixtureSettings, voice: { ...fixtureSettings.voice, pipeline: 'seed_realtime' } }} onSave={vi.fn()} />);
    const pipeline = screen.getByRole('combobox', { name: '处理链路' });
    expect(pipeline).toHaveValue('seed_realtime');
    expect(within(pipeline).getByRole('option', { name: /启智 OpenI/ })).toHaveValue('gpu');
    const voice = screen.getByLabelText('Seed-Realtime 音色');
    expect(within(voice).getByRole('option', { name: /客服·暖阳女声/ })).toBeInTheDocument();
  });
});

it('销售场景提示词独立保存，保留已经发布的 SOP', async () => {
  const user = userEvent.setup();
  const settings = { ...fixtureSettings, sales: { ...fixtureSettings.sales, instructions: '现有流程' } };
  const save = vi.spyOn(api, 'saveSettings').mockResolvedValue(settings);
  render(<ConversationPage settings={settings} onSave={vi.fn()} />);
  await user.type(screen.getByLabelText('听辨与打断'), '先确认车型');
  await user.click(screen.getAllByRole('button', { name: '保存配置' })[0]);
  expect(save.mock.calls[0][0].sales).toMatchObject({
    instructions: '现有流程', phone_prompts: { listening: '先确认车型' },
  });
});
