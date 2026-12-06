import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ConversationPage } from '../components/ConversationPage';
import { KnowledgePage } from '../components/KnowledgePage';
import { ModelsPage } from '../components/ModelsPage';
import { api } from '../api';
import { settingsUpdate } from '../types';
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
  it('固定 Seed-Realtime 并可选择目录音色、自定义音色与语音节奏参数', async () => {
    const user = userEvent.setup();
    const save = vi.spyOn(api, 'saveSettings').mockResolvedValue(fixtureSettings);
    render(<ModelsPage settings={fixtureSettings} onSave={vi.fn()} />);
    expect(screen.getByRole('combobox', { name: '处理链路' })).toBeDisabled();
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

  it('支持切换自定义音色 ID', async () => {
    const user = userEvent.setup();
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
});
