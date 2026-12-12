import { useEffect, useRef, useState } from 'react';
import { EMPTY_AGENT } from '../../lib/storage';
import { scrubString } from '../../lib/telemetry-core';
import { track } from '../../lib/telemetry';
import { useLeads, useStore } from '../../lib/useStore';
import ReviewTab from './tabs/ReviewTab';
import RunTab from './tabs/RunTab';
import ScoutTab from './tabs/ScoutTab';
import SettingsTab from './tabs/SettingsTab';
import SetupTab from './tabs/SetupTab';
import WarmupTab from './tabs/WarmupTab';
import { ConfirmProvider } from './ui';

export type TabId = 'home' | 'review' | 'scout' | 'setup' | 'warmup' | 'settings';
const TABS: [TabId, string][] = [
  ['home', 'Home'],
  ['review', 'Review'],
  ['scout', 'Scout'],
  ['setup', 'Setup'],
  ['warmup', 'Warm-up'],
];
const KEY = 'pigeon.tab';
const OLD: Record<string, TabId> = { run: 'home', leads: 'review', comments: 'review', messages: 'setup' };
const readTab = (): TabId => {
  try {
    const v = localStorage.getItem(KEY) ?? 'home';
    return (OLD[v] ?? (['home', 'review', 'scout', 'setup', 'warmup', 'settings'].includes(v) ? v : 'home')) as TabId;
  } catch {
    return 'home';
  }
};

const Logo = () => (
  <svg className="logo" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
    <path d="M3 13c3 0 5-2 6-5 1.5 3 4 4 7 4l5-3-2 5c-1 3-4 5-8 5H7l-3 3v-4c-1-1-1-3-1-5z" />
    <circle cx="16" cy="9" r=".6" fill="currentColor" />
  </svg>
);
const Gear = () => (
  <svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="12" cy="12" r="3" />
    <path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z" />
  </svg>
);

export default function App() {
  const [tab, setTabState] = useState<TabId>(readTab);
  const [agent] = useStore('agent', EMPTY_AGENT);
  const [opps] = useStore('opportunities', []);
  const [items] = useStore('warmupItems', []);
  const leads = useLeads();
  const waiting = leads.filter((l) => l.status === 'draft').length + opps.filter((o) => o.status === 'pending').length + items.filter((i) => i.status === 'pending').length;

  const tabEnteredAt = useRef(Date.now());
  const activeTabRef = useRef<TabId>(tab);
  const waitingRef = useRef(waiting);
  waitingRef.current = waiting;

  useEffect(() => {
    track('panel_opened', { initial_tab: activeTabRef.current, waiting_count: waitingRef.current });
    track('panel_tab_viewed', { tab: activeTabRef.current, waiting_count: waitingRef.current });
    const leave = () => {
      track('panel_tab_left', { tab: activeTabRef.current, duration_ms: Math.max(0, Date.now() - tabEnteredAt.current) });
    };
    const onVis = () => {
      if (document.visibilityState === 'hidden') leave();
      else tabEnteredAt.current = Date.now();
    };
    window.addEventListener('pagehide', leave);
    document.addEventListener('visibilitychange', onVis);
    return () => {
      window.removeEventListener('pagehide', leave);
      document.removeEventListener('visibilitychange', onVis);
    };
  }, []);

  useEffect(() => {
    const onClick = (e: MouseEvent) => {
      const target = e.target as HTMLElement | null;
      const el = target?.closest('button, a') as HTMLElement | null;
      if (!el || el.closest('[data-ph-mask], .ph-no-capture')) return;
      const rawLabel = el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || '';
      const label = scrubString(rawLabel.replace(/\s+/g, ' ').trim()).slice(0, 60);
      track('panel_ui_clicked', {
        tab: activeTabRef.current,
        tag: el.tagName.toLowerCase(),
        role: el.getAttribute('role') || undefined,
        label,
      });
    };
    document.addEventListener('click', onClick, true);
    return () => document.removeEventListener('click', onClick, true);
  }, []);

  const setTab = (t: string) => {
    const id = (OLD[t] ?? t) as TabId;
    const prev = activeTabRef.current;
    if (id !== prev) {
      track('panel_tab_left', { tab: prev, duration_ms: Math.max(0, Date.now() - tabEnteredAt.current) });
      tabEnteredAt.current = Date.now();
      activeTabRef.current = id;
      track('panel_tab_viewed', { tab: id, prev_tab: prev, waiting_count: waiting });
    }
    setTabState(id);
    try { localStorage.setItem(KEY, id); } catch { /* private window: just don't remember */ }
  };

  return (
    <ConfirmProvider>
      <div className="app">
        <header className="top">
          <Logo />
          <h1>Pigeon</h1>
          <span className={`tag ${agent.running ? 'live' : ''}`}>{agent.running ? `Running: ${agent.phase}` : 'Idle'}</span>
          <button className={`gear ${tab === 'settings' ? 'on' : ''}`} aria-label="Settings" aria-pressed={tab === 'settings'} title="Settings" onClick={() => setTab(tab === 'settings' ? 'home' : 'settings')}><Gear /></button>
        </header>
        <nav className="tabs" aria-label="Sections">
          {TABS.map(([id, label]) => (
            <button key={id} className={tab === id ? 'on' : ''} aria-current={tab === id ? 'page' : undefined} onClick={() => setTab(id)}>
              {label}{id === 'review' && waiting > 0 && <span className="count" aria-label={`${waiting} waiting`}>{waiting}</span>}
            </button>
          ))}
        </nav>
        <main>
          {tab === 'home' && <RunTab goto={setTab} />}
          {tab === 'review' && <ReviewTab goto={setTab} />}
          {tab === 'scout' && <ScoutTab goto={setTab} />}
          {tab === 'setup' && <SetupTab />}
          {tab === 'warmup' && <WarmupTab goto={setTab} />}
          {tab === 'settings' && <SettingsTab />}
        </main>
      </div>
    </ConfirmProvider>
  );
}
