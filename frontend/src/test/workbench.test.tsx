import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { SopWorkbenchPage } from '../components/SopWorkbenchPage';
import { api } from '../api';
import { fixtureSettings } from './fixtures';

afterEach(() => vi.restoreAllMocks());

describe('SOP 搭建工作台', () => {
  it('用示例流程编辑开场并上传到服务器', async () => {
    const user = userEvent.setup();
    const save = vi.fn();
    const publish = vi.spyOn(api, 'publishSop').mockResolvedValue({
      ...fixtureSettings,
      sales: { ...fixtureSettings.sales, instructions: '已生成话术', opening: '测试开场', goal: '争取到店' },
    });
    render(<SopWorkbenchPage settings={fixtureSettings} onSave={save} />);
    expect(screen.getAllByText('开场问购车计划').length).toBeGreaterThan(0);
    expect(screen.getAllByText('问旧车置换').length).toBeGreaterThan(0);
    const script = screen.getByLabelText('参考话术');
    await user.clear(script);
    await user.type(script, '测试开场');
    await user.clear(screen.getByLabelText('销售目标'));
    await user.type(screen.getByLabelText('销售目标'), '争取到店');
    await user.click(screen.getByRole('button', { name: '上传到服务器' }));
    await waitFor(() => expect(publish).toHaveBeenCalledOnce());
    const body = publish.mock.calls[0][0];
    expect(body.goal).toBe('争取到店');
    expect(body.sop.nodes.find(node => node.id === 'start')?.script).toBe('测试开场');
    expect(body.sop.edges.some(edge => edge.source === 'start' && edge.target === 'reply')).toBe(true);
    expect(body.sop.nodes.some(item => item.title === '问预算')).toBe(true);
    expect(await screen.findByText(/已上传到服务器/)).toBeInTheDocument();
    expect(save).toHaveBeenCalledOnce();
  });

  it('上传产品销售册后显示在知识库', async () => {
    const user = userEvent.setup();
    vi.spyOn(api, 'uploadBrochure').mockResolvedValue({
      ...fixtureSettings,
      knowledge: {
        ...fixtureSettings.knowledge,
        brochures: [{ id: 'b1', filename: '活动.txt', text: '亚洲龙优惠', uploaded_at: '2026-12-11T12:00:00' }],
      },
    });
    render(<SopWorkbenchPage settings={fixtureSettings} onSave={vi.fn()} />);
    await user.click(screen.getByRole('tab', { name: '知识库' }));
    const file = new File(['亚洲龙优惠'], '活动.txt', { type: 'text/plain' });
    await user.upload(screen.getByLabelText('上传产品销售册'), file);
    expect(await screen.findByRole('button', { name: '删除销售册 活动.txt' })).toBeInTheDocument();
  });
});
