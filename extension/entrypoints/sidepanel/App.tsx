import { useEffect, useState } from 'react';
import { EMPTY_AGENT } from '../../lib/storage';
import { useLeads, useStore } from '../../lib/useStore';
import ReviewTab from './tabs/ReviewTab';
import RunTab from './tabs/RunTab';
import ScoutTab from './tabs/ScoutTab';
import PigeonPanel from './PigeonPanel';
import { inLoft } from '../../lib/loft';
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

// The postman pigeon, in the pose for how things stand (the Pigeon extension's own pictures): on his scooter while the agent works.
const Logo = ({ busy }: { busy: boolean }) => (
  <img className="logo" src={busy ? '/pigeon/scooter.png' : '/pigeon/standing.png'} alt="" width={38} height={38} />
);
const Gear = () => (
  <svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="12" cy="12" r="3" />
    <path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z" />
  </svg>
);

export default function App() {
  const [tab, setTabState] = useState<TabId>(readTab);
  // Inside Loft the panel is the Pigeon extension's (PigeonPanel); these tabs are Pigeon's own DeepSeek agent, opened from its Settings.
  const [loft, setLoft] = useState<boolean | null>(null);
  const [ownAgent, setOwnAgent] = useState(false);
  useEffect(() => { inLoft().then(setLoft); }, []);
  const [agent] = useStore('agent', EMPTY_AGENT);
  const [opps] = useStore('opportunities', []);
  const [items] = useStore('warmupItems', []);
  const leads = useLeads();
  const waiting = leads.filter((l) => l.status === 'draft').length + opps.filter((o) => o.status === 'pending').length + items.filter((i) => i.status === 'pending').length;

  const setTab = (t: string) => {
    const id = (OLD[t] ?? t) as TabId;
    setTabState(id);
    try { localStorage.setItem(KEY, id); } catch { /* private window: just don't remember */ }
  };

  if (loft === null) return null;
  if (loft && !ownAgent) return <ConfirmProvider><PigeonPanel onAgent={() => setOwnAgent(true)} /></ConfirmProvider>;

  return (
    <ConfirmProvider>
      <div className="app">
        {loft && <button type="button" className="pp-back-bar" onClick={() => setOwnAgent(false)}>← Back to Pigeon</button>}
        <header className="top">
          <Logo busy={!!agent.running} />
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
