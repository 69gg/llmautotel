import { useState, type FormEvent } from 'react';
import { api } from '../api';
import { activeConversation, conversationMode, settingsUpdate, type ConversationMode, type PhonePromptKey, type Settings } from '../types';
import { Icon } from './Icon';

const phoneSections: [PhonePromptKey, string][] = [
  ['listening', '听辨与打断'], ['contact', '身份、拒绝与回访'], ['needs', '需求与邀约'],
  ['facts', '报价、库存与手续'], ['objections', '竞品、口碑与观望'],
];

export function ConversationPage({ settings, onSave, onOpenWorkbench }: { settings: Settings; onSave: (value: Settings) => void; onOpenWorkbench?: () => void }) {
  const [draft, setDraft] = useState(settings);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [dirty, setDirty] = useState(false);

  const mode = conversationMode(draft);
  const conversation = activeConversation(draft);

  function updateMode(value: ConversationMode) {
    setDraft(current => ({ ...current, conversation: { mode: value } }));
    setDirty(true);
    setMessage('');
  }

  function updateConversation(key: keyof Settings['sales'], value: string) {
    const section = mode === 'sales' ? 'sales' : 'consultation';
    setDraft(current => ({ ...current, [section]: { ...current[section], [key]: value } }));
    setDirty(true);
    setMessage('');
  }

  function updatePrompt(key: PhonePromptKey, value: string) {
    setDraft(current => ({
      ...current,
      sales: {
        ...current.sales,
        phone_prompts: { ...current.sales.phone_prompts, [key]: value },
      },
    }));
    setDirty(true);
    setMessage('');
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSaving(true);
    setError('');
    try {
      const saved = await api.saveSettings(settingsUpdate(draft, { asr: '', llm: '', tts: '' }));
      setDraft(saved);
      setDirty(false);
      setMessage('已保存，下次通话将使用新配置。');
      onSave(saved);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '保存失败，请重试。');
    } finally {
      setSaving(false);
    }
  }

  return <form className="settings-form" onSubmit={save}>
    <div className="page-heading"><div><p className="eyebrow">对话设置</p><h1>配置你的下一通对话</h1><p className="subtle">选择咨询或销售，配置资料和提示词。</p></div><button className="button primary save-top" type="submit" disabled={saving}><Icon name={dirty ? 'arrow' : 'check'} size={17} />{saving ? '保存中…' : '保存配置'}</button></div>
    <section className="config-section" aria-labelledby="sales-heading">
      <div className="section-heading"><span className="section-index">01</span><div><h2 id="sales-heading">对话模式</h2><p>告诉 AI 要做什么，以及可以依据哪些信息。</p></div></div>
      <div className="form-content">
        <label className="field"><span>对话模式</span><select aria-label="对话模式" value={mode} onChange={event => updateMode(event.target.value as ConversationMode)}><option value="consultation">产品咨询</option><option value="sales">销售推介</option></select><small>两种模式的资料和提示词分别保存，切换不会删除原配置。</small></label>
        {mode === 'sales' && <label className="field"><span>销售风格</span><select aria-label="销售风格" value={draft.sales.style ?? 'conversational'} onChange={event => updateConversation('style', event.target.value)}><option value="conversational">口语自然推进</option><option value="direct">直接推销（旧版）</option></select><small>自然回应当前问题，只在合适时机推进；预算等提问需要明确配置。</small></label>}
        {mode === 'sales' && <label className="field"><span>销售目标</span><textarea rows={2} value={draft.sales.goal} onChange={event => updateConversation('goal', event.target.value)} placeholder="例如：介绍产品，邀请用户订阅" /></label>}
        <label className="field"><span>产品资料</span><textarea rows={5} value={conversation.product_info} onChange={event => updateConversation('product_info', event.target.value)} placeholder={mode === 'sales' ? '填写产品功能、价格和购买方式…' : '填写产品功能、使用步骤、费用、服务范围和常见问题…'} /><small>AI 将依据这些资料回答，请提供准确的信息。</small></label>
        <div className="field-pair">{mode === 'sales' ? <div className="field"><span>经销商 SOP</span><p className="subtle">在搭建工作台里用节点编排流程。上传到服务器后，通话按生成的话术执行。</p>{onOpenWorkbench && <button type="button" className="button secondary" onClick={onOpenWorkbench}>打开搭建工作台</button>}{conversation.instructions.trim() ? <pre className="sop-preview">{conversation.instructions}</pre> : <small>尚未从工作台上传。</small>}</div> : <label className="field"><span>咨询提示词 <em>可选</em></span><textarea rows={3} value={conversation.instructions} onChange={event => updateConversation('instructions', event.target.value)} placeholder="例如：先直接回答功能问题；资料不足时说明无法确认" /></label>}<label className="field"><span>{mode === 'sales' ? '固定开场白' : '固定欢迎语'} <em>可选</em></span><textarea rows={3} value={conversation.opening} onChange={event => updateConversation('opening', event.target.value)} placeholder={mode === 'sales' ? '上传工作台后，这里会改成开场节点的话术' : '留空时，AI 接通后先说一句简短欢迎语'} /></label></div>
      </div>
    </section>
    {mode === 'sales' && <section className="config-section" aria-labelledby="phone-prompts">
      <div className="section-heading">
        <span className="section-index">02</span>
        <div><h2 id="phone-prompts">电话销售提示词</h2>
          <p>Seed 和启智共用。清空某一项并保存可恢复该项默认值。修改不会覆盖经销商 SOP。</p>
        </div>
      </div>
      <div className="form-content">
        {phoneSections.map(([key, label]) => <label className="field" key={key}>
          <span>{label}</span>
          <textarea rows={4} maxLength={1200} value={draft.sales.phone_prompts?.[key] ?? ''}
            placeholder="使用默认提示词" onChange={event => updatePrompt(key, event.target.value)} />
        </label>)}
      </div>
    </section>}
    <div className="save-bar"><div aria-live="polite">{error ? <p className="error-message" role="alert">{error}</p> : message ? <p className="success-message"><Icon name="check" size={16} />{message}</p> : <p className="subtle">{dirty ? '有尚未保存的更改' : '通话使用开始时的配置'}</p>}</div><button className="button primary" type="submit" disabled={saving}>{saving ? '保存中…' : '保存配置'}<Icon name="arrow" size={17} /></button></div>
  </form>;
}
