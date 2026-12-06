import { useEffect, useState, type FormEvent } from 'react';
import { api } from '../api';
import { defaultKnowledge, defaultOutbound, settingsUpdate, type FinancePolicy, type KnowledgeSettings, type ModelInfo, type OfferInfo, type OutboundContact, type OutboundSettings, type Settings, type StoreInfo } from '../types';
import { Icon } from './Icon';

const WEEKDAYS = [
  { day: 1, label: '周一' },
  { day: 2, label: '周二' },
  { day: 3, label: '周三' },
  { day: 4, label: '周四' },
  { day: 5, label: '周五' },
  { day: 6, label: '周六' },
  { day: 7, label: '周日' },
];
const OUTCOME_LABELS: Record<string, string> = {
  dialing: '拨打中',
  connected: '已接通',
  not_connected: '未接通',
  busy: '忙线',
  rejected: '拒接',
  invalid: '号码无效',
  no_answer: '无人接听',
  unknown: '未知',
};
const splitList = (value: string) => value.split(/[,，、\s]+/).filter(Boolean);

export function KnowledgePage({ settings, onSave }: { settings: Settings; onSave: (value: Settings) => void }) {
  const [draft, setDraft] = useState<Settings>(() => ({
    ...settings,
    knowledge: settings.knowledge ?? defaultKnowledge,
    outbound: settings.outbound ?? defaultOutbound,
  }));
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [dirty, setDirty] = useState(false);
  const [contacts, setContacts] = useState<OutboundContact[]>([]);
  const [contactsError, setContactsError] = useState('');
  const [newNumber, setNewNumber] = useState('');
  const [newReason, setNewReason] = useState('');

  const knowledge: KnowledgeSettings = draft.knowledge ?? defaultKnowledge;
  const outbound: OutboundSettings = draft.outbound ?? defaultOutbound;

  async function loadContacts() {
    try {
      setContacts(await api.outboundContacts());
      setContactsError('');
    } catch (cause) {
      setContactsError(cause instanceof Error ? cause.message : '联系人加载失败。');
    }
  }

  useEffect(() => {
    void loadContacts();
  }, []);

  function markDirty() {
    setDirty(true);
    setMessage('');
  }

  function updateStore(key: keyof StoreInfo, value: string) {
    setDraft(current => ({
      ...current,
      knowledge: {
        ...(current.knowledge ?? defaultKnowledge),
        store: { ...(current.knowledge ?? defaultKnowledge).store, [key]: value },
      },
    }));
    markDirty();
  }

  function updateModel(index: number, patch: Partial<ModelInfo>) {
    setDraft(current => {
      const k = current.knowledge ?? defaultKnowledge;
      return { ...current, knowledge: { ...k, models: k.models.map((item, i) => i === index ? { ...item, ...patch } : item) } };
    });
    markDirty();
  }

  function addModel() {
    setDraft(current => {
      const k = current.knowledge ?? defaultKnowledge;
      return { ...current, knowledge: { ...k, models: [...k.models, { name: '', trims: [], guide_price: '', store_price: '', stock: '' }] } };
    });
    markDirty();
  }

  function removeModel(index: number) {
    setDraft(current => {
      const k = current.knowledge ?? defaultKnowledge;
      return { ...current, knowledge: { ...k, models: k.models.filter((_, i) => i !== index) } };
    });
    markDirty();
  }

  function updatePromotion(index: number, patch: Partial<OfferInfo>) {
    setDraft(current => {
      const k = current.knowledge ?? defaultKnowledge;
      return { ...current, knowledge: { ...k, promotions: k.promotions.map((item, i) => i === index ? { ...item, ...patch } : item) } };
    });
    markDirty();
  }

  function addPromotion() {
    setDraft(current => {
      const k = current.knowledge ?? defaultKnowledge;
      return { ...current, knowledge: { ...k, promotions: [...k.promotions, { name: '', models: [], amount: '', conditions: '', valid_from: '', valid_to: '' }] } };
    });
    markDirty();
  }

  function removePromotion(index: number) {
    setDraft(current => {
      const k = current.knowledge ?? defaultKnowledge;
      return { ...current, knowledge: { ...k, promotions: k.promotions.filter((_, i) => i !== index) } };
    });
    markDirty();
  }

  function updateFinance(index: number, patch: Partial<FinancePolicy>) {
    setDraft(current => {
      const k = current.knowledge ?? defaultKnowledge;
      return { ...current, knowledge: { ...k, finance: k.finance.map((item, i) => i === index ? { ...item, ...patch } : item) } };
    });
    markDirty();
  }

  function addFinance() {
    setDraft(current => {
      const k = current.knowledge ?? defaultKnowledge;
      return { ...current, knowledge: { ...k, finance: [...k.finance, { name: '', models: [], interest_free_months: null, down_payment: '', terms: '', fee: '', conditions: '', valid_from: '', valid_to: '' }] } };
    });
    markDirty();
  }

  function removeFinance(index: number) {
    setDraft(current => {
      const k = current.knowledge ?? defaultKnowledge;
      return { ...current, knowledge: { ...k, finance: k.finance.filter((_, i) => i !== index) } };
    });
    markDirty();
  }

  function updateOutbound(patch: Partial<OutboundSettings>) {
    setDraft(current => ({
      ...current,
      outbound: { ...(current.outbound ?? defaultOutbound), ...patch },
    }));
    markDirty();
  }

  async function addDoNotCall() {
    const number = newNumber.trim();
    if (!/^\d{3,20}$/.test(number)) {
      setContactsError('号码须为 3 至 20 位数字。');
      return;
    }
    try {
      await api.setDoNotCall(number, true, newReason.trim());
      setNewNumber('');
      setNewReason('');
      await loadContacts();
    } catch (cause) {
      setContactsError(cause instanceof Error ? cause.message : '操作失败。');
    }
  }

  async function toggleDoNotCall(contact: OutboundContact) {
    try {
      await api.setDoNotCall(contact.number, !contact.do_not_call);
      await loadContacts();
    } catch (cause) {
      setContactsError(cause instanceof Error ? cause.message : '更新失败。');
    }
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSaving(true);
    setError('');
    try {
      const saved = await api.saveSettings(settingsUpdate(draft, { asr: '', llm: '', tts: '' }));
      setDraft({
        ...saved,
        knowledge: saved.knowledge ?? defaultKnowledge,
        outbound: saved.outbound ?? defaultOutbound,
      });
      setDirty(false);
      setMessage('已保存，下一通通话生效。');
      onSave(saved);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '保存失败，请重试。');
    } finally {
      setSaving(false);
    }
  }

  return <form className="settings-form" onSubmit={save}>
    <div className="page-heading"><div><p className="eyebrow">业务配置</p><h1>知识库与外呼策略</h1><p className="subtle">门店、车型、优惠、金融政策与外呼规则；AI 只引用这里的事实，过期政策不会介绍。</p></div><button className="button primary save-top" type="submit" disabled={saving}><Icon name={dirty ? 'arrow' : 'check'} size={17} />{saving ? '保存中…' : '保存配置'}</button></div>

    <section className="config-section" aria-labelledby="store-heading">
      <div className="section-heading"><span className="section-index">01</span><div><h2 id="store-heading">门店信息</h2><p>介绍身份、地址与到店导航时使用。</p></div></div>
      <div className="form-content">
        <div className="field-pair">
          <label className="field"><span>经销商名称</span><input aria-label="经销商名称" value={knowledge.store.dealer_name} onChange={event => updateStore('dealer_name', event.target.value)} placeholder="例如：一汽丰田三元桥店" /></label>
          <label className="field"><span>品牌</span><input aria-label="品牌" value={knowledge.store.brand} onChange={event => updateStore('brand', event.target.value)} placeholder="例如：一汽丰田" /></label>
        </div>
        <div className="field-pair">
          <label className="field"><span>门店名称</span><input aria-label="门店名称" value={knowledge.store.store_name} onChange={event => updateStore('store_name', event.target.value)} placeholder="例如：三元桥店" /></label>
          <label className="field"><span>联系电话</span><input aria-label="联系电话" value={knowledge.store.phone} onChange={event => updateStore('phone', event.target.value)} placeholder="门店对外电话" /></label>
        </div>
        <label className="field"><span>门店地址</span><input aria-label="门店地址" value={knowledge.store.address} onChange={event => updateStore('address', event.target.value)} placeholder="例如：朝阳区左家庄路2号" /></label>
        <div className="field-pair">
          <label className="field"><span>营业时间</span><input aria-label="营业时间" value={knowledge.store.hours} onChange={event => updateStore('hours', event.target.value)} placeholder="例如：9:00-18:00" /></label>
          <label className="field"><span>导航关键词</span><input aria-label="导航关键词" value={knowledge.store.navigation_keyword} onChange={event => updateStore('navigation_keyword', event.target.value)} placeholder="例如：三元桥丰田" /></label>
        </div>
        <label className="field"><span>位置说明 <em>可选</em></span><input aria-label="位置说明" value={knowledge.store.location_note} onChange={event => updateStore('location_note', event.target.value)} placeholder="例如：靠近三元桥地铁站D口" /></label>
      </div>
    </section>

    <section className="config-section" aria-labelledby="models-heading">
      <div className="section-heading"><span className="section-index">02</span><div><h2 id="models-heading">在售车型</h2><p>车型、配置与价格；AI 不会介绍未填写的车型和价格。</p></div></div>
      <div className="form-content">
        {knowledge.models.length === 0 && <p className="subtle">尚未配置车型。</p>}
        {knowledge.models.map((item, index) => (
          <div className="knowledge-card" key={index}>
            <div className="knowledge-card-heading"><strong>车型 {index + 1}</strong><button type="button" className="text-button" aria-label={`删除车型 ${index + 1}`} onClick={() => removeModel(index)}>删除</button></div>
            <div className="field-pair">
              <label className="field"><span>车型名称</span><input aria-label={`车型 ${index + 1} 名称`} value={item.name} onChange={event => updateModel(index, { name: event.target.value })} placeholder="例如：亚洲龙" /></label>
              <label className="field"><span>配置 <em>逗号分隔</em></span><input aria-label={`车型 ${index + 1} 配置`} value={item.trims.join('、')} onChange={event => updateModel(index, { trims: splitList(event.target.value) })} placeholder="例如：豪华版、尊贵版" /></label>
            </div>
            <div className="field-pair">
              <label className="field"><span>指导价</span><input aria-label={`车型 ${index + 1} 指导价`} value={item.guide_price} onChange={event => updateModel(index, { guide_price: event.target.value })} placeholder="例如：20.88万" /></label>
              <label className="field"><span>门店价</span><input aria-label={`车型 ${index + 1} 门店价`} value={item.store_price} onChange={event => updateModel(index, { store_price: event.target.value })} placeholder="例如：18.5万" /></label>
            </div>
            <label className="field narrow-field"><span>现车情况 <em>可选</em></span><input aria-label={`车型 ${index + 1} 现车情况`} value={item.stock} onChange={event => updateModel(index, { stock: event.target.value })} placeholder="例如：现车充足" /></label>
          </div>
        ))}
        <button type="button" className="text-button" onClick={addModel}>+ 添加车型</button>
      </div>
    </section>

    <section className="config-section" aria-labelledby="promotions-heading">
      <div className="section-heading"><span className="section-index">03</span><div><h2 id="promotions-heading">促销与置换补贴</h2><p>只在有效期内介绍；AI 不会介绍过期或未配置的优惠。</p></div></div>
      <div className="form-content">
        {knowledge.promotions.length === 0 && <p className="subtle">尚未配置促销政策。</p>}
        {knowledge.promotions.map((item, index) => (
          <div className="knowledge-card" key={index}>
            <div className="knowledge-card-heading"><strong>政策 {index + 1}</strong><button type="button" className="text-button" aria-label={`删除政策 ${index + 1}`} onClick={() => removePromotion(index)}>删除</button></div>
            <div className="field-pair">
              <label className="field"><span>政策名称</span><input aria-label={`政策 ${index + 1} 名称`} value={item.name} onChange={event => updatePromotion(index, { name: event.target.value })} placeholder="例如：厂家限时优惠" /></label>
              <label className="field"><span>适用车型 <em>逗号分隔</em></span><input aria-label={`政策 ${index + 1} 适用车型`} value={item.models.join('、')} onChange={event => updatePromotion(index, { models: splitList(event.target.value) })} placeholder="留空表示全部车型" /></label>
            </div>
            <div className="field-pair">
              <label className="field"><span>优惠内容</span><input aria-label={`政策 ${index + 1} 优惠内容`} value={item.amount} onChange={event => updatePromotion(index, { amount: event.target.value })} placeholder="例如：现金优惠1.5万" /></label>
              <label className="field"><span>适用条件</span><input aria-label={`政策 ${index + 1} 适用条件`} value={item.conditions} onChange={event => updatePromotion(index, { conditions: event.target.value })} placeholder="例如：本店购车、本月提车" /></label>
            </div>
            <div className="field-pair">
              <label className="field"><span>生效时间</span><input aria-label={`政策 ${index + 1} 生效时间`} type="date" value={item.valid_from} onChange={event => updatePromotion(index, { valid_from: event.target.value })} /></label>
              <label className="field"><span>失效时间</span><input aria-label={`政策 ${index + 1} 失效时间`} type="date" value={item.valid_to} onChange={event => updatePromotion(index, { valid_to: event.target.value })} /></label>
            </div>
          </div>
        ))}
        <button type="button" className="text-button" onClick={addPromotion}>+ 添加促销政策</button>
      </div>
    </section>

    <section className="config-section" aria-labelledby="finance-heading">
      <div className="section-heading"><span className="section-index">04</span><div><h2 id="finance-heading">金融政策</h2><p>免息期、首付与期限；AI 不自行计算月供或编造利率。</p></div></div>
      <div className="form-content">
        {knowledge.finance.length === 0 && <p className="subtle">尚未配置金融政策。</p>}
        {knowledge.finance.map((item, index) => (
          <div className="knowledge-card" key={index}>
            <div className="knowledge-card-heading"><strong>政策 {index + 1}</strong><button type="button" className="text-button" aria-label={`删除金融政策 ${index + 1}`} onClick={() => removeFinance(index)}>删除</button></div>
            <div className="field-pair">
              <label className="field"><span>政策名称</span><input aria-label={`金融政策 ${index + 1} 名称`} value={item.name} onChange={event => updateFinance(index, { name: event.target.value })} placeholder="例如：24期免息" /></label>
              <label className="field"><span>适用车型 <em>逗号分隔</em></span><input aria-label={`金融政策 ${index + 1} 适用车型`} value={item.models.join('、')} onChange={event => updateFinance(index, { models: splitList(event.target.value) })} placeholder="留空表示全部车型" /></label>
            </div>
            <div className="field-pair">
              <label className="field"><span>免息期 <em>月</em></span><input aria-label={`金融政策 ${index + 1} 免息期`} type="number" min={1} max={120} value={item.interest_free_months ?? ''} onChange={event => updateFinance(index, { interest_free_months: event.target.value === '' ? null : Number(event.target.value) })} /></label>
              <label className="field"><span>首付</span><input aria-label={`金融政策 ${index + 1} 首付`} value={item.down_payment} onChange={event => updateFinance(index, { down_payment: event.target.value })} placeholder="例如：首付50%" /></label>
            </div>
            <div className="field-pair">
              <label className="field"><span>期限</span><input aria-label={`金融政策 ${index + 1} 期限`} value={item.terms} onChange={event => updateFinance(index, { terms: event.target.value })} placeholder="例如：12/24/36期" /></label>
              <label className="field"><span>服务费 <em>可选</em></span><input aria-label={`金融政策 ${index + 1} 服务费`} value={item.fee} onChange={event => updateFinance(index, { fee: event.target.value })} placeholder="例如：无服务费" /></label>
            </div>
            <div className="field-pair">
              <label className="field"><span>生效时间</span><input aria-label={`金融政策 ${index + 1} 生效时间`} type="date" value={item.valid_from} onChange={event => updateFinance(index, { valid_from: event.target.value })} /></label>
              <label className="field"><span>失效时间</span><input aria-label={`金融政策 ${index + 1} 失效时间`} type="date" value={item.valid_to} onChange={event => updateFinance(index, { valid_to: event.target.value })} /></label>
            </div>
            <label className="field"><span>适用条件 <em>可选</em></span><input aria-label={`金融政策 ${index + 1} 适用条件`} value={item.conditions} onChange={event => updateFinance(index, { conditions: event.target.value })} placeholder="例如：征信通过、首付50%" /></label>
          </div>
        ))}
        <button type="button" className="text-button" onClick={addFinance}>+ 添加金融政策</button>
      </div>
    </section>

    <section className="config-section" aria-labelledby="outbound-heading">
      <div className="section-heading"><span className="section-index">05</span><div><h2 id="outbound-heading">外呼策略</h2><p>拨打时间窗、次数、间隔与重试规则；关闭时保持手动外呼可用。</p></div></div>
      <div className="form-content">
        <label className="provider-enabled"><input type="checkbox" aria-label="启用外呼策略" checked={outbound.enabled} onChange={event => updateOutbound({ enabled: event.target.checked })} /><span>启用外呼策略</span><small>启用后，外呼前会校验时间窗、次数、间隔和禁呼名单。</small></label>
        <div className="field-pair">
          <label className="field"><span>拨打开始时间</span><input aria-label="拨打开始时间" type="time" value={outbound.call_window_start} onChange={event => updateOutbound({ call_window_start: event.target.value })} /></label>
          <label className="field"><span>拨打结束时间</span><input aria-label="拨打结束时间" type="time" value={outbound.call_window_end} onChange={event => updateOutbound({ call_window_end: event.target.value })} /></label>
        </div>
        <div className="field">
          <span>允许外呼的工作日</span>
          <div className="weekday-row">
            {WEEKDAYS.map(item => (
              <label className="weekday-chip" key={item.day}>
                <input
                  type="checkbox"
                  aria-label={item.label}
                  checked={outbound.weekdays.includes(item.day)}
                  onChange={() => updateOutbound({
                    weekdays: outbound.weekdays.includes(item.day)
                      ? outbound.weekdays.filter(day => day !== item.day)
                      : [...outbound.weekdays, item.day].sort((a, b) => a - b),
                  })}
                />
                <span>{item.label}</span>
              </label>
            ))}
          </div>
        </div>
        <div className="field-pair">
          <label className="field"><span>单号码累计拨打次数</span><input aria-label="单号码累计拨打次数" type="number" min={1} max={20} value={outbound.max_attempts_per_contact} onChange={event => updateOutbound({ max_attempts_per_contact: Number(event.target.value) })} /></label>
          <label className="field"><span>重拨间隔 <em>分钟</em></span><input aria-label="重拨间隔" type="number" min={0} max={10080} value={outbound.retry_interval_minutes} onChange={event => updateOutbound({ retry_interval_minutes: Number(event.target.value) })} /></label>
        </div>
        <div className="field-pair">
          <label className="provider-enabled"><input type="checkbox" aria-label="无人接听时重拨" checked={outbound.retry_on_no_answer} onChange={event => updateOutbound({ retry_on_no_answer: event.target.checked })} /><span>无人接听时允许重拨</span></label>
          <label className="provider-enabled"><input type="checkbox" aria-label="拒接后允许重拨" checked={outbound.retry_on_rejected} onChange={event => updateOutbound({ retry_on_rejected: event.target.checked })} /><span>客户拒接后仍允许重拨</span></label>
        </div>
        <label className="provider-enabled"><input type="checkbox" aria-label="号码无效后允许重拨" checked={outbound.retry_on_invalid} onChange={event => updateOutbound({ retry_on_invalid: event.target.checked })} /><span>号码无效后仍允许重拨</span></label>
      </div>
    </section>

    <section className="config-section" aria-labelledby="contacts-heading">
      <div className="section-heading"><span className="section-index">06</span><div><h2 id="contacts-heading">禁呼名单与拨打记录</h2><p>每个号码的拨打次数、最后结果与禁呼状态；可手动登记禁呼。</p></div></div>
      <div className="form-content">
        <div className="field-pair">
          <label className="field"><span>号码</span><input aria-label="禁呼号码" value={newNumber} onChange={event => setNewNumber(event.target.value)} placeholder="3 至 20 位数字" /></label>
          <label className="field"><span>原因 <em>可选</em></span><input aria-label="禁呼原因" value={newReason} onChange={event => setNewReason(event.target.value)} placeholder="例如：客户要求停止联系" /></label>
        </div>
        <button type="button" className="text-button" onClick={() => void addDoNotCall()}>+ 加入禁呼名单</button>
        {contactsError && <p className="error-message" role="alert">{contactsError}</p>}
        {contacts.length === 0 ? <p className="subtle">暂无拨打记录。</p> : (
          <div className="table-wrapper" tabIndex={0} role="region" aria-labelledby="contacts-heading">
            <table className="latency-table contacts-table">
              <thead><tr><th scope="col">号码</th><th scope="col">次数</th><th scope="col">最后结果</th><th scope="col">禁呼</th><th scope="col">操作</th></tr></thead>
              <tbody>
                {contacts.map(contact => (
                  <tr key={contact.number}>
                    <td>{contact.number}</td>
                    <td>{contact.attempts}</td>
                    <td>{OUTCOME_LABELS[contact.last_status] ?? (contact.last_status || '—')}</td>
                    <td>{contact.do_not_call ? '是' : '否'}</td>
                    <td><button type="button" className="text-button" aria-label={`${contact.do_not_call ? '移出禁呼' : '加入禁呼'} ${contact.number}`} onClick={() => void toggleDoNotCall(contact)}>{contact.do_not_call ? '移出禁呼' : '加入禁呼'}</button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </section>

    <div className="save-bar"><div aria-live="polite">{error ? <p className="error-message" role="alert">{error}</p> : message ? <p className="success-message"><Icon name="check" size={16} />{message}</p> : <p className="subtle">{dirty ? '有尚未保存的更改' : '配置在下一通通话生效'}</p>}</div><button className="button primary" type="submit" disabled={saving}>{saving ? '保存中…' : '保存配置'}<Icon name="arrow" size={17} /></button></div>
  </form>;
}
