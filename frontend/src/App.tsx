import { useEffect, useState, useSyncExternalStore } from 'react';
import { api } from './api';
import { Icon, type IconName } from './components/Icon';
import { CallPage } from './components/CallPage';
import { ConversationPage } from './components/ConversationPage';
import { HistoryPage } from './components/HistoryPage';
import { KnowledgePage } from './components/KnowledgePage';
import { ModelsPage } from './components/ModelsPage';
import { SopWorkbenchPage } from './components/SopWorkbenchPage';
import { TelephonePage } from './components/TelephonePage';
import { UsagePage } from './components/UsagePage';
import { WeComPage } from './components/WeComPage';
import type { Settings } from './types';
import { VoiceCallController } from './voiceCall';

type Page = 'call' | 'telephone' | 'wecom' | 'workbench' | 'conversation' | 'models' | 'knowledge' | 'history' | 'usage';
const navigation: { id: Page; title: string; icon: IconName }[] = [
  { id: 'call', title: '语音通话', icon: 'phone' },
  { id: 'telephone', title: '电话接入', icon: 'phone' },
  { id: 'wecom', title: '企微接入', icon: 'chat' },
  { id: 'workbench', title: '搭建工作台', icon: 'nodes' },
  { id: 'conversation', title: '对话模式', icon: 'settings' },
  { id: 'models', title: '模型连接', icon: 'wave' },
  { id: 'knowledge', title: '知识库', icon: 'book' },
  { id: 'history', title: '通话记录', icon: 'history' },
  { id: 'usage', title: '用量统计', icon: 'chart' },
];

function initialPage(): Page {
  if (typeof window === 'undefined') return 'telephone';
  const requested = new URLSearchParams(window.location.search).get('page');
  const match = navigation.find(item => item.id === requested);
  return match ? match.id : 'telephone';
}

export function App() {
  const [page, setPage] = useState<Page>(initialPage);
  const [settings, setSettings] = useState<Settings | null>(null);
  const [primary, setPrimary] = useState(false);
  const [currentUser, setCurrentUser] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  const [controller] = useState(() => new VoiceCallController());
  const voice = useSyncExternalStore(controller.subscribe, controller.getSnapshot);

  useEffect(() => () => controller.dispose(), [controller]);

  useEffect(() => {
    const abort = new AbortController();
    setError('');
    api.settings(abort.signal).then(setSettings).catch(cause => {
      if (!abort.signal.aborted) setError(cause instanceof Error ? cause.message : '配置加载失败。');
    });
    api.me(abort.signal).then(info => {
      if (abort.signal.aborted || !info?.username) return;
      setCurrentUser(info.username);
      setPrimary(info.site === 'seed');
      if (info.site === 'seed' && !new URLSearchParams(location.search).has('page')) {
        setPage(current => current === 'telephone' ? 'call' : current);
      }
    }).catch(() => undefined);
    return () => abort.abort();
  }, [attempt]);

  return <div className="app-shell"><audio ref={controller.attachAudio} autoPlay /><aside className="sidebar"><a className="brand" href="#" onClick={event => event.preventDefault()} aria-label="llmautotel 语音工作台"><span className="brand-symbol"><i /><i /><i /><i /></span><span>llmautotel<small>{primary ? 'Seed 主站' : '语音工作台'}</small></span></a><p className="nav-caption">工作空间</p><nav aria-label="主导航">{navigation.map(item => <button key={item.id} onClick={() => setPage(item.id)} className={`nav-item ${page === item.id ? 'active' : ''}`} aria-label={item.title} aria-current={page === item.id ? 'page' : undefined}><Icon name={item.icon} /><span>{item.title}</span>{page === item.id && <span className="nav-dot" />}</button>)}</nav><div className="sidebar-footer"><span className="status-dot" /><span>{currentUser ? `当前账号 · ${currentUser}` : '本机工作空间'}<small>文字记录保存在本机</small></span></div></aside><div className="workspace"><header className="topbar"><span>{navigation.find(item => item.id === page)?.title}</span>{primary && <a className="button secondary gpu-link" href="/api/openi/launch" target={voice.state === 'idle' || voice.state === 'ended' ? '_self' : '_blank'} rel="noreferrer">启智 GPU 直连 <Icon name="arrow" size={14} /></a>}<span className="workspace-status"><span className={`status-dot ${error ? 'offline' : ''}`} />{error ? '服务未连接' : settings ? (currentUser ? `${currentUser} · 服务已连接` : '服务已连接') : '连接服务中'}</span></header><main className={page === 'workbench' ? 'main-content workbench-host' : 'main-content'}>{error ? <div className="empty-state"><Icon name="settings" size={32} /><h1>暂时无法读取配置</h1><p role="alert">{error}</p><button className="button primary" onClick={() => setAttempt(value => value + 1)}>重新连接</button></div> : !settings ? <div className="empty-state" role="status"><span className="loading-ring" /><p>正在读取配置…</p></div> : page === 'workbench' ? <SopWorkbenchPage settings={settings} onSave={setSettings} /> : page === 'conversation' ? <ConversationPage settings={settings} onSave={setSettings} onOpenWorkbench={() => setPage('workbench')} /> : page === 'models' ? <ModelsPage primary={primary} settings={settings} onSave={setSettings} /> : page === 'knowledge' ? <KnowledgePage settings={settings} onSave={setSettings} /> : page === 'call' ? <CallPage primary={primary} settings={settings} currentUser={currentUser} voice={voice} controller={controller} onConfigure={() => setPage('conversation')} /> : page === 'telephone' ? <TelephonePage settings={settings} onSave={setSettings} onConfigure={() => setPage('conversation')} onBrowserCall={() => setPage('call')} /> : page === 'wecom' ? <WeComPage settings={settings} onSave={setSettings} /> : page === 'usage' ? <UsagePage currentUser={currentUser} /> : <HistoryPage />}</main>{page !== 'workbench' && <footer className="workspace-footer"><span>llmautotel</span><span>产品咨询 · 语音工作台</span></footer>}</div></div>;
}
