import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { fixtureSettings } from './fixtures';

vi.mock('@pipecat-ai/small-webrtc-transport', () => ({ SmallWebRTCTransport: class {} }));

function mockFetch() {
  let current = structuredClone(fixtureSettings);
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
    const method = init?.method ?? 'GET';
    if (url.endsWith('/api/me')) return new Response(JSON.stringify({ username: 'admin' }));
    if (url.endsWith('/api/settings') && method === 'GET') return new Response(JSON.stringify(current));
    if (url.endsWith('/api/settings') && method === 'PUT') {
      const body = JSON.parse(String(init?.body ?? '{}'));
      current = {
        ...current,
        ...body,
        llm: { ...current.llm, ...body.llm, api_key_set: Boolean(body.llm?.api_key || current.llm.api_key_set) },
        wecom: { ...current.wecom, ...body.wecom, api_token_set: Boolean(body.wecom?.api_token || current.wecom?.api_token_set) },
      };
      return new Response(JSON.stringify(current));
    }
    if (url.endsWith('/api/telephony/providers')) return new Response(JSON.stringify([]));
    if (url.endsWith('/api/telephony/inbound')) return new Response(JSON.stringify([]));
    if (url.endsWith('/api/calls/active')) return new Response(JSON.stringify(null));
    if (url.endsWith('/api/wecom/status')) {
      return new Response(JSON.stringify({
        enabled: current.wecom?.enabled ?? false,
        auto_reply: current.wecom?.auto_reply ?? true,
        reply_policy: current.wecom?.reply_policy ?? 'whitelist',
        state: current.wecom?.enabled ? 'connected' : 'disabled',
        gateway_reachable: true,
        gateway_error: null,
        last_error: null,
        last_event_id: 5,
        login_info: { login_state: 'logged_in', nickname: '晨宝顾问' },
        capabilities: { outbound_enabled: true, clipboard_ready: true, readonly_ready: true },
        active_conversations: [],
        stats: { received: 2, replied: 2, skipped: 0, errors: 0 },
      }));
    }
    if (url.endsWith('/api/wecom/simulate')) {
      return new Response(JSON.stringify({
        conversation: '模拟测试客户',
        reply: '您好，宝马3系目前矿石白和碳黑有现车，欢迎周末来晨宝金港店试驾。',
        stage: 'model_discovery',
        profile: { lead_level: 'high' },
        usage: { prompt_tokens: 100, completion_tokens: 30, total_tokens: 130 },
        message_count: 2,
      }));
    }
    return new Response(JSON.stringify({}));
  });
}

describe('WeComPage', () => {
  it('可切换至企微接入页，配置白名单与 DeepSeek 文本模型并运行模拟测试', async () => {
    const fetchMock = mockFetch();
    const user = userEvent.setup();
    render(<App />);

    await user.click(await screen.findByRole('button', { name: '企微接入' }));
    expect(await screen.findByRole('heading', { name: '企微接入' })).toBeInTheDocument();

    await user.click(screen.getByLabelText('启用企微接入'));
    const whitelist = screen.getByLabelText('联系人白名单');
    await user.type(whitelist, '测试客户张三');

    const llmUrl = screen.getByLabelText('文本 LLM API 地址');
    await user.clear(llmUrl);
    await user.type(llmUrl, 'https://api.deepseek.com');
    const llmModel = screen.getByLabelText('文本 LLM 模型名称');
    await user.clear(llmModel);
    await user.type(llmModel, 'deepseek-flash');
    await user.selectOptions(screen.getByLabelText('推理强度'), 'low');

    await user.click(screen.getAllByRole('button', { name: /保存配置/ })[0]);
    expect(await screen.findByText(/企微与文本大模型配置已保存/)).toBeInTheDocument();

    const simInput = screen.getByPlaceholderText(/宝马3系现在优惠多少/);
    await user.type(simInput, '3系有现车吗');
    await user.click(screen.getByRole('button', { name: '模拟企微回复' }));
    expect(await screen.findByText(/矿石白和碳黑有现车/)).toBeInTheDocument();

    await waitFor(() => {
      const putCalls = fetchMock.mock.calls.filter(([u, init]) => String(u).endsWith('/api/settings') && init?.method === 'PUT');
      expect(putCalls.length).toBeGreaterThan(0);
      const sent = JSON.parse(String(putCalls[0][1]?.body));
      expect(sent.wecom.enabled).toBe(true);
      expect(sent.wecom.allowed_conversations).toEqual(['测试客户张三']);
      expect(sent.llm.base_url).toBe('https://api.deepseek.com');
      expect(sent.llm.model).toBe('deepseek-flash');
      expect(sent.llm.reasoning_effort).toBe('low');
    });
    fetchMock.mockRestore();
  });
});
