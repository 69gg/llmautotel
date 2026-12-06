import { useState, type FormEvent } from 'react';
import { api } from '../api';
import { settingsUpdate, type Settings } from '../types';
import { Icon } from './Icon';

const SEED_VOICES = [
  { id: 'zh_female_vv_jupiter_bigtts', name: 'Vivi（默认）', group: '女声' },
  { id: 'zh_female_vv_uranus_bigtts', name: 'Vivi 2.0', group: '女声' },
  { id: 'zh_female_xiaohe_uranus_bigtts', name: '小何', group: '女声' },
  { id: 'zh_female_kefunvsheng_uranus_bigtts', name: '客服·暖阳女声', group: '女声' },
  { id: 'zh_female_tianmeitaozi_uranus_bigtts', name: '甜美桃子', group: '女声' },
  { id: 'zh_female_qingxinnvsheng_uranus_bigtts', name: '清新女声', group: '女声' },
  { id: 'zh_female_sophie_uranus_bigtts', name: '魅力苏菲', group: '女声' },
  { id: 'zh_female_linjianvhai_uranus_bigtts', name: '邻家女孩', group: '女声' },
  { id: 'zh_female_wenroushunv_uranus_bigtts', name: '温柔淑女', group: '女声' },
  { id: 'zh_female_shuangkuaisisi_uranus_bigtts', name: '爽快思思', group: '女声' },
  { id: 'zh_female_popo_uranus_bigtts', name: '婆婆', group: '女声' },
  { id: 'zh_female_gaolengyujie_uranus_bigtts', name: '高冷御姐', group: '女声' },
  { id: 'zh_female_wenjingmaomao_uranus_bigtts', name: '文静毛毛', group: '女声' },
  { id: 'zh_female_tianmeixiaoyuan_uranus_bigtts', name: '甜美小源', group: '女声' },
  { id: 'zh_female_tiexinnvsheng_uranus_bigtts', name: '贴心女声', group: '女声' },
  { id: 'zh_female_kailangjiejie_uranus_bigtts', name: '开朗姐姐', group: '女声' },
  { id: 'zh_female_qinqienv_uranus_bigtts', name: '亲切女声', group: '女声' },
  { id: 'zh_female_jitangmei_uranus_bigtts', name: '鸡汤妹妹', group: '女声' },
  { id: 'zh_female_zhixingnv_uranus_bigtts', name: '知性女声', group: '女声' },
  { id: 'zh_female_tvbnv_uranus_bigtts', name: 'TVB 女声', group: '女声' },
  { id: 'zh_female_qiaopinv_uranus_bigtts', name: '俏皮女声', group: '女声' },
  { id: 'zh_male_liufei_uranus_bigtts', name: '刘飞', group: '男声' },
  { id: 'zh_male_taocheng_uranus_bigtts', name: '小天', group: '男声' },
  { id: 'zh_male_yangguangqingnian_uranus_bigtts', name: '阳光青年', group: '男声' },
  { id: 'zh_male_cixingjieshuonan_uranus_bigtts', name: '磁性解说男声', group: '男声' },
  { id: 'zh_male_m191_uranus_bigtts', name: '云舟', group: '男声' },
  { id: 'zh_male_qingshuangnanda_uranus_bigtts', name: '清爽男大', group: '男声' },
  { id: 'zh_male_yuanboxiaoshu_uranus_bigtts', name: '渊博小叔', group: '男声' },
  { id: 'zh_male_wennuanahu_uranus_bigtts', name: '温暖阿虎', group: '男声' },
  { id: 'zh_male_ruyaqingnian_uranus_bigtts', name: '儒雅青年', group: '男声' },
  { id: 'zh_male_shenyeboke_uranus_bigtts', name: '深夜播客', group: '男声' },
  { id: 'zh_male_dongfanghaoran_uranus_bigtts', name: '东方浩然', group: '男声' },
  { id: 'zh_male_yizhipiannan_uranus_bigtts', name: '译制片男', group: '男声' },
  { id: 'zh_male_ruyayichen_uranus_bigtts', name: '儒雅逸辰', group: '男声' },
  { id: 'zh_male_jieshuoxiaoming_uranus_bigtts', name: '解说小明', group: '男声' },
  { id: 'zh_male_kuailexiaodong_uranus_bigtts', name: '快乐小东', group: '男声' },
  { id: 'zh_male_beijingxiaoye_emo_v2_mars_bigtts', name: '北京小爷（1.0 情感）', group: '男声' },
  { id: 'S_9607U0Zl2', name: '当前复刻音色', group: '复刻音色' },
];
const DEFAULT_VOICE = 'zh_female_vv_jupiter_bigtts';
const CUSTOM_OPTION = '__custom__';

export function ModelsPage({ settings, onSave }: { settings: Settings; onSave: (value: Settings) => void }) {
  const [draft, setDraft] = useState(settings);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [dirty, setDirty] = useState(false);
  const voice = draft.voice.seed_realtime_voice ?? DEFAULT_VOICE;
  const known = SEED_VOICES.some(item => item.id === voice);
  const [customVoice, setCustomVoice] = useState(!known);

  function updateVoice(key: keyof Settings['voice'], value: string | number | boolean) {
    setDraft(current => ({ ...current, voice: { ...current.voice, [key]: value } }));
    setDirty(true);
    setMessage('');
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSaving(true);
    setError('');
    try {
      const saved = await api.saveSettings(
        settingsUpdate(
          {
            ...draft,
            voice: {
              ...draft.voice,
              pipeline: 'seed_realtime',
              seed_realtime_voice: draft.voice.seed_realtime_voice || DEFAULT_VOICE,
            },
          },
          { asr: '', llm: '', tts: '' },
        ),
      );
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
    <div className="page-heading"><div><p className="eyebrow">语音设置</p><h1>模型连接</h1><p className="subtle">固定使用火山 Seed-Realtime，选择音色并调整停口确认和首段合成；耗时目标作为测试参照。</p></div><button className="button primary save-top" type="submit" disabled={saving}><Icon name={dirty ? 'arrow' : 'check'} size={17} />{saving ? '保存中…' : '保存配置'}</button></div>
    <section className="config-section" aria-labelledby="pipeline-heading">
      <div className="section-heading"><span className="section-index">01</span><div><h2 id="pipeline-heading">处理链路</h2><p>端到端语音，固定使用火山引擎 Seed-Realtime。</p></div></div>
      <div className="form-content">
        <label className="field"><span>处理链路</span><select aria-label="处理链路" value="seed_realtime" disabled><option value="seed_realtime">火山 Seed-Realtime</option></select><small>已确认固定为火山 Seed-Realtime（端到端语音）；其它链路暂不启用。</small></label>
        <label className="field">
          <span>Seed-Realtime 音色</span>
          <select
            aria-label="Seed-Realtime 音色"
            value={customVoice ? CUSTOM_OPTION : voice}
            onChange={event => {
              const selected = event.target.value;
              if (selected === CUSTOM_OPTION) {
                setCustomVoice(true);
                return;
              }
              setCustomVoice(false);
              updateVoice('seed_realtime_voice', selected);
            }}
          >
            {customVoice && <option value={CUSTOM_OPTION}>{known ? '自定义音色 ID…' : `${voice}（自定义）`}</option>}
            {(['女声', '男声', '复刻音色'] as const).map(group => (
              <optgroup label={group} key={group}>
                {SEED_VOICES.filter(item => item.group === group).map(item => (
                  <option value={item.id} key={item.id}>{item.name} · {item.id}</option>
                ))}
              </optgroup>
            ))}
            {!customVoice && <option value={CUSTOM_OPTION}>自定义音色 ID…</option>}
          </select>
          {customVoice && <input aria-label="自定义音色 ID" value={voice} onChange={event => updateVoice('seed_realtime_voice', event.target.value)} placeholder="粘贴火山音色 ID，例如 S_xxxx" />}
          <small>目录音色均已用当前账号实测可用；换音色保存后下一通生效。完整目录见 docs/seed-voices.md。</small>
        </label>
      </div>
    </section>
    <section className="config-section" aria-labelledby="voice-heading">
      <div className="section-heading"><span className="section-index">02</span><div><h2 id="voice-heading">语音节奏与响应</h2><p>调整停口确认和首段合成；耗时目标作为测试参照。</p></div></div>
      <div className="form-content">
        <label className="field"><span>播放语速 <em>倍</em></span><input aria-label="播放语速" type="number" min={0.8} max={1.5} step={0.05} value={draft.voice.playback_speed ?? 1} onChange={event => updateVoice('playback_speed', Number(event.target.value))} /><small>保留原音调；1 为原速，1.15 为稍快。保存后下一通生效。</small></label>
        <div className="field-pair"><label className="field"><span>合成断句</span><select aria-label="合成断句" value={draft.voice.response_chunking ?? 'first_clause'} onChange={event => updateVoice('response_chunking', event.target.value)}><option value="first_clause">首段短句（低延迟）</option><option value="sentence">完整句子（旧版）</option></select></label><label className="field"><span>首段最少字数</span><input aria-label="首段最少字数" type="number" min={4} max={40} step={1} value={draft.voice.first_clause_min_chars ?? 8} onChange={event => updateVoice('first_clause_min_chars', Number(event.target.value))} /><small>达到字数且遇到中文分句边界后合成，不在金额或型号中间截断。</small></label></div>
        <div className="field-pair"><label className="field"><span>停口确认 <em>秒</em></span><input aria-label="停口确认" type="number" min={0.1} max={3} step={0.05} value={draft.voice.vad_stop_seconds} onChange={event => updateVoice('vad_stop_seconds', Number(event.target.value))} /><small>较短的等待更灵敏，也可能拆开自然停顿。已有值会保留。</small></label><label className="field"><span>响应目标 <em>毫秒</em></span><input aria-label="响应目标" type="number" min={100} max={10000} step={100} value={draft.voice.response_target_ms ?? 1000} onChange={event => updateVoice('response_target_ms', Number(event.target.value))} /><small>最终按停口到终端首段有效语音测量。实际速度取决于模型、网络与设备。</small></label></div>
        <div className="field-pair"><label className="field"><span>开口确认 <em>秒</em></span><input aria-label="开口确认" type="number" min={0.05} max={1} step={0.05} value={draft.voice.vad_start_seconds} onChange={event => updateVoice('vad_start_seconds', Number(event.target.value))} /></label><label className="field"><span>语音检测置信度</span><input aria-label="语音检测置信度" type="number" min={0.01} max={0.99} step={0.01} value={draft.voice.vad_confidence} onChange={event => updateVoice('vad_confidence', Number(event.target.value))} /></label></div>
      </div>
    </section>
    <section className="config-section" aria-labelledby="ambience-heading">
      <div className="section-heading"><span className="section-index">03</span><div><h2 id="ambience-heading">环境底噪</h2><p>在通话下行混入轻度远场室内交谈底噪，兼顾自然听感与回声稳定。</p></div></div>
      <div className="form-content">
        <label className="provider-enabled">
          <input
            type="checkbox"
            aria-label="启用拟真背景嘈杂声"
            checked={draft.voice.ambient_noise_enabled ?? true}
            onChange={event => updateVoice('ambient_noise_enabled', event.target.checked)}
          />
          <span>启用拟真背景嘈杂声</span>
          <small>持续混入轻柔远场室内人群交谈底噪，打断或停顿时不中断。</small>
        </label>
        <label className="field range-field">
          <span>背景音量 <em>{Math.round((draft.voice.ambient_noise_level ?? 0.014) * 1000) / 10}%</em></span>
          <div className="range-row">
            <input
              aria-label="背景音量"
              type="range"
              min={0}
              max={0.06}
              step={0.002}
              disabled={!(draft.voice.ambient_noise_enabled ?? true)}
              value={draft.voice.ambient_noise_level ?? 0.014}
              onChange={event => updateVoice('ambient_noise_level', Number(event.target.value))}
            />
            <span className="range-value">{(draft.voice.ambient_noise_level ?? 0.014).toFixed(3)}</span>
          </div>
          <small>
            推荐 0.008–0.025（默认 0.014 / 1.4%）；
            {dirty ? '当前有未保存修改，请点击页面底部「保存配置」，将在下一通通话生效。' : '保存后下一通生效。'}
          </small>
        </label>
      </div>
    </section>
    <div className="save-bar"><div aria-live="polite">{error ? <p className="error-message" role="alert">{error}</p> : message ? <p className="success-message"><Icon name="check" size={16} />{message}</p> : <p className="subtle">{dirty ? '有尚未保存的更改' : '通话使用开始时的配置'}</p>}</div><button className="button primary" type="submit" disabled={saving}>{saving ? '保存中…' : '保存配置'}<Icon name="arrow" size={17} /></button></div>
  </form>;
}
