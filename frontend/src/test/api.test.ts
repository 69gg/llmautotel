import { afterEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError, request } from '../api';

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

describe('服务请求', () => {
  it('默认通话不发送请求体，单次切换和对照只传选择的链路与原通话 ID', async () => {
    const fetch = vi.fn().mockImplementation(async () => new Response('{}'));
    vi.stubGlobal('fetch', fetch);
    await api.startCall();
    await api.startCall({ pipeline: 'gpu', compare_with: undefined });
    await api.startCall({ pipeline: 'seed_realtime', compare_with: 'previous' });
    for (const [url, init] of fetch.mock.calls) {
      expect(url).toBe('/api/calls');
      expect(init.method).toBe('POST');
    }
    expect(fetch.mock.calls[0][1]).not.toHaveProperty('body');
    expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({ pipeline: 'gpu' });
    expect(fetch.mock.calls[2][1].headers).toEqual({ 'Content-Type': 'application/json' });
    expect(JSON.parse(fetch.mock.calls[2][1].body)).toEqual({ pipeline: 'seed_realtime', compare_with: 'previous' });
  });

  it('接听监控查询正式状态接口并支持取消，不发送启用或拨号操作', async () => {
    const statuses = [{ provider: 'asterisk', state: 'disabled', error: null }];
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify(statuses)));
    vi.stubGlobal('fetch', fetch);
    const controller = new AbortController();
    await expect(api.inboundProviders(controller.signal)).resolves.toEqual(statuses);
    expect(fetch).toHaveBeenCalledWith('/api/telephony/inbound', expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(fetch.mock.calls[0][1]).not.toHaveProperty('method');
  });
  it('显示后端业务错误', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: '已有一通会话' }), { status: 409 })));
    await expect(request('/api/settings')).rejects.toThrow('已有一通会话');
  });

  it('校验错误不暴露请求中的密钥或数据', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: [{ input: 'secret-data' }] }), { status: 422 })));
    await expect(request('/api/settings')).rejects.toThrow('请检查填写内容后重试。');
  });

  it('网络故障提供可操作提示', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')));
    await expect(request('/api/settings')).rejects.toEqual(new ApiError('无法连接服务，请确认后端已启动。', 0));
  });

  it('超过配置期限的请求被取消并显示中文提示', async () => {
    vi.stubEnv('VITE_API_TIMEOUT_MS', '5');
    let aborted = false;
    vi.stubGlobal('fetch', vi.fn((_path: string, options: RequestInit) => new Promise<Response>((_resolve, reject) => {
      options.signal?.addEventListener('abort', () => { aborted = true; reject(options.signal?.reason); }, { once: true });
    })));
    await expect(request('/api/calls', { method: 'POST' })).rejects.toThrow('服务响应超时');
    expect(aborted).toBe(true);
  });

  it('外部取消用于组件卸载，不显示为网络故障', async () => {
    const controller = new AbortController();
    vi.stubGlobal('fetch', vi.fn((_path: string, options: RequestInit) => new Promise<Response>((_resolve, reject) => {
      options.signal?.addEventListener('abort', () => reject(options.signal?.reason), { once: true });
    })));
    const pending = request('/api/settings', { signal: controller.signal });
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
  });
});
