import { useEffect, useRef, useState, type CSSProperties } from 'react';
import { createRoot } from 'react-dom/client';
import { TranscriptPanel, duration } from '../src/components/CallPage';
import { Icon } from '../src/components/Icon';
import type { TranscriptEntry, TurnLatency } from '../src/types';
import { DirectAudio, type GPUEvent } from './audio';
import '../src/styles.css';

const ticket = location.hash.slice(1);
history.replaceState(null, '', location.pathname + location.search);
const comparison = new URLSearchParams(location.search).get('compare_with');
const labels: Record<string, string> = {
  idle: '准备开始', connecting: '连接中', listening: '倾听中', recognizing: '识别中',
  thinking: '思考中', speaking: '说话中', ended: '通话已结束',
};

function OpenI({ primary, llm }: { primary: string; llm: string }) {
  const audio = useRef<DirectAudio | null>(null);
  const [state, setState] = useState('idle');
  const [error, setError] = useState('');
  const [muted, setMuted] = useState(false);
  const [id, setId] = useState('');
  const [tts, setTts] = useState('');
  const [transcript, setTranscript] = useState<TranscriptEntry[]>([]);
  const [latencies, setLatencies] = useState<TurnLatency[]>([]);
  const [started, setStarted] = useState('');
  const [now, setNow] = useState(Date.now());
  const running = state !== 'idle' && state !== 'ended';
  const home = new URL('/?page=call', primary);
  const launch = new URL('/api/openi/launch', primary);
  if (comparison) launch.searchParams.set('compare_with', comparison);
  const compare = new URL(home);
  if (id) compare.searchParams.set('compare_with', id);

  useEffect(() => {
    if (!running) return;
    const interval = setInterval(() => setNow(Date.now()), 1000);
    const close = () => audio.current?.close();
    window.addEventListener('pagehide', close);
    return () => { clearInterval(interval); window.removeEventListener('pagehide', close); };
  }, [running]);

  function receive(event: GPUEvent) {
    switch (event.type) {
      case 'ready':
        setId(event.call_id);
        setTts(event.tts_model?.split('/').at(-1) ?? '');
        setStarted(new Date().toISOString());
        setNow(Date.now());
        setState('listening');
        break;
      case 'state': if (event.state in labels && event.state !== 'ended') setState(event.state); break;
      case 'transcript': setTranscript(rows => [...rows, event.entry]); break;
      case 'latency': setLatencies(rows => [...rows, event.entry]); break;
      case 'error': setError(event.message); setState('ended'); break;
      case 'ended': setState('ended'); break;
    }
  }

  async function start() {
    setState('connecting');
    try {
      audio.current = new DirectAudio(receive);
      await audio.current.start(ticket);
    } catch {
      const message = '无法启用麦克风，请检查浏览器权限后重试。';
      if (audio.current) audio.current.close(message);
      else receive({ type: 'error', message });
    }
  }

  return <>
    <header className="topbar">
      <span className="brand"><span className="brand-symbol"><i /><i /><i /><i /></span>llmautotel</span>
      <a className="button secondary" href={home.href} target={running ? '_blank' : '_self'} rel="noreferrer">返回 Seed 主站 <Icon name="arrow" size={15} /></a>
    </header>
    <main className="main-content call-page">
      <div className="page-heading"><div><p className="eyebrow">语音通话 · 自部署</p><h1>启智 OpenI</h1>
        <p className="subtle">{comparison ? '对照通话 · 沿用主站原通话的资料、线索和开场白' : '与 Seed 共用主站的知识库、销售册、话术和 SOP。'}</p>
      </div></div>
      <div className="call-layout">
        <section className="call-surface" aria-label="通话控制">
          <div className="call-meta"><span className="call-mode"><i className={'status-dot' + (error ? ' offline' : '')} />GPU 直连</span><time className="call-time">{started ? duration(started, null, now) : '00:00'}</time></div>
          <div className={'voice-orb ' + (running ? 'connected ' : '') + state} style={{ '--voice-level': state === 'speaking' ? 1 : 0 } as CSSProperties}>
            <div className="orb-halo" /><div className="orb-core"><span /><span /><span /><span /><span /></div>
          </div>
          <div className="voice-status" role="status"><h2>{labels[state]}</h2><p>{muted && running ? '麦克风已静音' : ['SenseVoice', llm, tts].filter(Boolean).join(' · ')}</p></div>
          {error && <p role="alert" className="call-error">{error}</p>}
          {running ? <div className="call-controls">
            <button className="control-button" disabled={!id} onClick={() => { audio.current?.mute(!muted); setMuted(!muted); }}><Icon name={muted ? 'muted' : 'mic'} /><span>{muted ? '取消静音' : '静音'}</span></button>
            <button className="control-button end-call" onClick={() => audio.current?.close()}><Icon name="end" /><span>挂断</span></button>
          </div> : state === 'idle' && ticket ?
            <button className="button primary start-call" onClick={start}><Icon name="phone" />{comparison ? '开始对照通话' : '开始通话'}</button> :
            <a className="button primary" href={launch.href}>{state === 'ended' ? '再次进入通话' : '通过主站登录'}</a>}
          {id && !running && !error && <a className="text-button complete-config" href={compare.href}>用 Seed 对照这通电话 <Icon name="arrow" /></a>}
        </section>
        <TranscriptPanel transcript={transcript} latencies={latencies} />
      </div>
      <div className="call-goal"><span>通话记录</span><p>挂断后可在 Seed 主站查看转写和耗时。</p></div>
    </main>
  </>;
}

const root = createRoot(document.getElementById('root')!);
fetch('./site.json').then(response => response.json()).then(({ primary, llm }) => {
  root.render(<OpenI primary={primary} llm={llm} />);
}).catch(() => root.render(<p role="alert">无法加载主站地址，请刷新页面。</p>));
