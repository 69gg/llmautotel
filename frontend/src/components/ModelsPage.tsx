import { useState, type FormEvent } from 'react';
import { api } from '../api';
import { SEED_VOICE_CATALOG } from '../seedVoices';
import { comparisonPipelines, pipelineLabels, settingsUpdate, type Settings } from '../types';
import { Icon } from './Icon';

const DEFAULT_VOICE = 'zh_female_vv_jupiter_bigtts';
const CUSTOM_OPTION = '__custom__';

export function ModelsPage({ settings, onSave, primary }: { primary?: boolean; settings: Settings; onSave: (value: Settings) => void }) {
  const [savedSettings, setSavedSettings] = useState(settings);
  const [changes, setChanges] = useState<Partial<Settings['voice']>>({});
  const draft = { voice: { ...savedSettings.voice, ...changes } };
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const dirty = Object.keys(changes).length > 0;
  const savedPipeline = savedSettings.voice.pipeline ?? 'local';
  const savedVoice = draft.voice.seed_realtime_voice ?? '';
  const voice = savedVoice || DEFAULT_VOICE;
  const known = SEED_VOICE_CATALOG.some(item => item.id === voice);
  const [customVoice, setCustomVoice] = useState(savedVoice !== '' && !SEED_VOICE_CATALOG.some(item => item.id === savedVoice));

  function updateVoice(key: keyof Settings['voice'], value: string | number | boolean) {
    setChanges(current => ({ ...current, [key]: value }));
    setMessage('');
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSaving(true);
    setError('');
    try {
      const latest = await api.settings();
      const voice = { ...latest.voice, ...changes };
      if (changes.seed_realtime_voice === '') voice.seed_realtime_voice = DEFAULT_VOICE;
      const saved = await api.saveSettings(
        settingsUpdate({ ...latest, voice }, { asr: '', llm: '', tts: '' }),
      );
      setSavedSettings(saved);
      setChanges({});
      const nextVoice = saved.voice.seed_realtime_voice;
      setCustomVoice(!!nextVoice && !SEED_VOICE_CATALOG.some(item => item.id === nextVoice));
      setMessage('已保存，下次通话将使用新配置。');
      onSave(saved);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '保存失败，请重试。');
    } finally {
      setSaving(false);
    }
  }

  return <form className="settings-form" onSubmit={save}>
    <div className="page-heading"><div><p className="eyebrow">语音设置</p><h1>模型连接</h1><p className="subtle">{primary ? '主站使用 Seed-Realtime。启智通话请从顶部链接进入。' : '设置所有账号的默认语音链路。单次试呼可在“语音通话”页切换。'}</p></div><button className="button primary save-top" type="submit" disabled={saving}><Icon name={dirty ? 'arrow' : 'check'} size={17} />{saving ? '保存中…' : '保存配置'}</button></div>
    <section className="config-section" aria-labelledby="pipeline-heading">
      <div className="section-heading"><span className="section-index">01</span><div><h2 id="pipeline-heading">处理链路</h2><p>两条链路共用知识库、销售手册、SOP 和线索。</p></div></div>
      <div className="form-content">
        {primary ? <div className="field"><span>主站语音链路</span><strong>火山 Seed-Realtime</strong><small>语速与底噪同步到启智页面。</small></div> : <label className="field"><span>默认处理链路</span>
          <select aria-label="处理链路" value={draft.voice.pipeline ?? 'local'} onChange={event => updateVoice('pipeline', event.target.value)}>
            {comparisonPipelines.map(id => <option key={id} value={id}>{pipelineLabels[id]}</option>)}
            {savedPipeline !== 'seed_realtime' && savedPipeline !== 'gpu' && <option value={savedPipeline}>{pipelineLabels[savedPipeline]}</option>}
          </select>
          <small>火山使用端到端语音模型。启智使用服务器配置的语音识别、文本模型和语音合成服务。</small>
        </label>}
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
                {SEED_VOICE_CATALOG.filter(item => item.group === group).map(item => (
                  <option value={item.id} key={item.id}>{item.name} · {item.id}</option>
                ))}
              </optgroup>
            ))}
            {!customVoice && <option value={CUSTOM_OPTION}>自定义音色 ID…</option>}
          </select>
          {customVoice && <input aria-label="自定义音色 ID" value={savedVoice} onChange={event => updateVoice('seed_realtime_voice', event.target.value)} placeholder="粘贴火山音色 ID，例如 S_xxxx" />}
          <small>仅在使用火山 Seed-Realtime 时生效。启智沿用自部署服务的参考音色。</small>
        </label>
      </div>
    </section>
    <section className="config-section" aria-labelledby="voice-heading">
      <div className="section-heading"><span className="section-index">02</span><div><h2 id="voice-heading">语音节奏与响应</h2><p>启智支持独立调整语音检测和合成断句。火山由模型处理。</p></div></div>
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
