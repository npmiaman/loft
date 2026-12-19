import { useEffect, useState } from 'react';
import { loftAgent, loftCampaign, loftCards, sendCard, skipCard, startCampaign, stopCampaign, thisProfile, type AgentView, type Campaign, type Card, type LoftProfile, type ToWrite } from '../../lib/loft';
import LoftProfiles from './tabs/LoftProfiles';
import { send } from './ui';

/** The panel inside Loft, laid out as the Pigeon extension's (apps/extension/popup.html): one paper card, the postman pigeon large over
 *  how things stand and the account it posts as, Start session, and the profile, History and Settings at its foot. Its "server" is
 *  Loft: the cards are what Claude wrote and approved for this account, and Send asks this profile's agent to do it (human-like cursor
 *  and typing, daily cap, the team's shared limits). Pigeon's own DeepSeek agent and deleting profiles are under Settings. */

type View = 'home' | 'session' | 'history' | 'profiles';
type Delivery = { at: number; label: string; ok: boolean; note: string };
const HISTORY = 'sessionHistory';
const label = (c: Card) => (c.kind === 'dm' ? `DM to u/${c.to}` : `Comment in r/${c.sub}`);
const DOING: [keyof Campaign['quota'], string][] = [['browse_min', 'Browsing (minutes)'], ['upvote', 'Upvotes'], ['join', 'Communities joined'],
  ['comment', 'Comments'], ['post', 'Posts'], ['dm', 'DMs']];
const WRITE: Record<ToWrite['kind'], [string, string]> = { reply: ['reply', 'replies'], dm_reply: ['DM answer', 'DM answers'], comment: ['comment', 'comments'],
  dm: ['DM', 'DMs'], post: ['post', 'posts'] };
const writeSummary = (w: ToWrite[]) => (Object.keys(WRITE) as ToWrite['kind'][]).map((k) => [k, w.filter((x) => x.kind === k).length] as const)
  .filter(([, n]) => n).map(([k, n]) => `${n} ${WRITE[k][n === 1 ? 0 : 1]}`).join(', ');
const ago = (t: number) => { const m = Math.round((Date.now() - t) / 60000); return m < 1 ? 'now' : m < 60 ? `${m}m` : m < 1440 ? `${Math.round(m / 60)}h` : `${Math.round(m / 1440)}d`; };

const HistoryIcon = () => (
  <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" /><path d="M3 3v5h5" /><path d="M12 7v5l4 2" /></svg>
);
const GearIcon = () => (
  <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z" /></svg>
);

export default function PigeonPanel({ onAgent }: { onAgent: () => void }) {
  const [view, setView] = useState<View>('home');
  const [me, setMe] = useState<{ id: number; name: string } | null>(null);
  const [choose, setChoose] = useState<LoftProfile[] | null>(null);
  const [cards, setCards] = useState<Card[] | null>(null);
  const [agent, setAgent] = useState<AgentView | null>(null);
  const [reddit, setReddit] = useState<string | null>(null); // the Reddit account this browser is signed in as ('' = signed out)
  const [redditWhy, setRedditWhy] = useState(''); // why the account couldn't be read, when it couldn't
  const [loftSignedIn, setLoftSignedIn] = useState<boolean | null>(null); // Loft's answer, from the profile's own cookie store
  const [loftDown, setLoftDown] = useState('');
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState('');
  const [i, setI] = useState(0); // which card the session is on
  const [done, setDone] = useState(0); // delivered or skipped in this session
  const [history, setHistory] = useState<Delivery[]>([]);
  const [menu, setMenu] = useState(false);
  const [camp, setCamp] = useState<Campaign | null>(null); // the campaign: day, phase, today's quota and what's done
  const [toWrite, setToWrite] = useState<ToWrite[]>([]); // what Claude still has to write for it
  const [copied, setCopied] = useState(false);

  const resolve = async (pick?: LoftProfile) => {
    try {
      const r = await thisProfile(pick);
      if ('choose' in r) { setChoose(r.choose); setMe(null); } else { setMe(r); setChoose(null); }
      setLoftDown('');
    } catch (e) { setLoftDown((e as Error).message); }
  };
  const load = async (pid: number) => {
    try { const r = await loftCards(pid); setCards(r.cards); setAgent(r.agent); setLoftSignedIn(r.reddit?.signed_in ?? null); setLoftDown(''); } catch (e) { setLoftDown((e as Error).message); return; }
    try { const c = await loftCampaign(pid); setCamp(c.campaign); setToWrite(c.to_write); setAgent(c.agent); } catch { /* an older session without the campaign: the cards still work */ }
  };
  const checkReddit = () => send<{ name: string; error?: string }>({ type: 'reddit:me' })
    .then((r) => { setReddit(r.ok ? r.name || '' : ''); setRedditWhy(r.ok ? r.error || '' : r.error || ''); })
    .catch((e) => { setReddit(''); setRedditWhy(String(e)); });
  useEffect(() => {
    resolve();
    checkReddit();
    chrome.storage.local.get(HISTORY).then((r) => setHistory((r[HISTORY] as Delivery[]) ?? []));
  }, []);
  // Loft not answering when the panel opened (the app starting or restarting) must not stick: keep asking until it answers.
  useEffect(() => { if (me || choose) return; const t = setInterval(() => resolve(), 2000); return () => clearInterval(t); }, [me, choose]);
  const running = agent?.state != null && agent.state !== 'idle' && agent.job === 'campaign';
  // Not connected (the browser still starting, Loft restarting): ask every 2 s so it connects as soon as it can, not up to 15 s later
  const down = !!loftDown;
  useEffect(() => { if (!me) return; load(me.id); const t = setInterval(() => load(me.id), down ? 2000 : running ? 5000 : 15000); return () => clearInterval(t); }, [me, running, down]);
  const session = async (on: boolean) => {
    if (!me) return;
    setErr('');
    try { await (on ? startCampaign(me.id) : stopCampaign(me.id)); if (on) setView('session'); } catch (e) { setErr((e as Error).message); }
    await load(me.id);
  };
  const ask = me ? `Use Pigeon: check the campaign on profile ${me.id} (${me.name}) and write everything it needs today.` : '';

  const remember = (d: Delivery) => setHistory((h) => { const next = [d, ...h].slice(0, 30); chrome.storage.local.set({ [HISTORY]: next }); return next; });
  const act = async (c: Card, what: 'send' | 'skip') => {
    if (!me) return;
    setBusy(c.id); setErr('');
    try {
      if (what === 'skip') {
        await skipCard(me.id, c.id);
        remember({ at: Date.now(), label: label(c), ok: true, note: 'skipped' });
        setDone((d) => d + 1);
      } else {
        await sendCard(me.id, c.id);
        let a = await loftAgent(me.id); // the agent does it in this window, with the cursor: wait for it
        for (let n = 0; n < 150 && a.state !== 'idle'; n++) { await new Promise((r) => setTimeout(r, 2000)); a = await loftAgent(me.id); setAgent(a); }
        const ok = !a.error && a.last?.ok !== false;
        remember({ at: Date.now(), label: label(c), ok, note: ok ? 'delivered' : (a.error || a.last?.error || 'not sent') });
        setDone((d) => d + 1);
      }
    } catch (e) { setErr((e as Error).message); }
    setBusy(null);
    await load(me.id);
  };

  // ---- how things stand, as the Pigeon extension's headline
  const n = cards?.length ?? 0;
  const starting = /isn't open on this computer/.test(loftDown); // Loft answered: it's this browser's own connection that isn't up yet
  const status = starting ? { mark: 'scooter', head: 'Connecting…', sub: 'This browser is still starting up. A few seconds.' }
    : loftDown ? { mark: 'emote-5', head: "Can't reach Loft", sub: 'Is the Pigeon app running on this computer?' }
    // signed out only when Loft says so, or (without Loft's answer) Reddit itself said so; a failed check is not "signed out"
    : (loftSignedIn === false || (loftSignedIn === null && reddit === '' && !redditWhy)) ? { mark: 'standing', head: 'Log in to Reddit', sub: 'Sign in to Reddit in this window, then come back here.' }
    : busy ? { mark: 'scooter', head: 'Delivering…', sub: 'Pigeon is writing it in the page, like a person.' }
    : running ? { mark: 'scooter', head: 'Session running', sub: camp ? `Day ${camp.day} · ${camp.phase}. Pigeon is working in this window.` : 'Pigeon is working in this window.' }
    : { mark: n ? 'standing' : 'emote-5', head: n ? `${n} ready to send` : 'Connected', sub: n ? 'Written and approved by Claude.' : 'When Claude approves a DM or comment for this account, it shows up here.' };
  const user = agent?.username || reddit;

  const back = <button type="button" className="pp-link" onClick={() => setView('home')}>← Back</button>;
  const card = n ? cards![Math.min(i, n - 1)] : null;

  return (
    <div className="pp">
      <section className="pp-card">
        {view === 'home' && (
          <div className="pp-home">
            <img className="pp-mark" alt="" src={`/pigeon/${status.mark}.png`} width={112} height={112} />
            <h1 className="pp-title">{status.head}</h1>
            <p className="pp-sub">{status.sub}</p>
            {user ? <><p className="pp-eyebrow">Posting as</p><p className="pp-handle">u/{user}</p></>
              : loftSignedIn && redditWhy ? <p className="pp-meta">Signed in to Reddit. (Couldn't read the account name: {redditWhy}. Open a Reddit tab and press Refresh.)</p> : null}
            {camp && !running && <p className="pp-meta">Day {camp.day} · {camp.phase}{toWrite.length ? ` · ${toWrite.length} waiting for Claude` : ''}</p>}
            {me && agent?.cap != null && camp?.quota.dm !== 0 && <p className="pp-meta">{agent.dms_today ?? 0} of {agent.cap} DMs today</p>}
            {err && <p className="pp-error" role="alert">{err}</p>}
            {choose && (
              <div className="pp-choose">
                <p className="pp-eyebrow">Which Loft profile is this browser?</p>
                {choose.map((p) => <button key={p.id} type="button" className="btn sm" onClick={() => resolve(p)}>{p.name}{p.open ? ' · open' : ''}</button>)}
              </div>
            )}
            {loftDown && !starting && <p className="pp-meta">{loftDown.replace(/\.+$/, '')}. Trying again every few seconds.</p>}
            {me && (running
              ? <button type="button" className="btn pp-wide" onClick={() => setView('session')}>See the session</button>
              : <button type="button" className="btn pri pp-wide" disabled={!!busy || !!loftDown || loftSignedIn === false} onClick={() => { setI(0); setDone(0); session(true); }}>Start session</button>)}
          </div>
        )}

        {view === 'session' && (
          <div className="pp-page">
            {back}
            {camp && (
              <div className="pp-camp">
                <div className="pp-row"><img className="pp-mini" alt="" src={`/pigeon/${running ? 'scooter' : 'standing'}.png`} width={40} height={40} />
                  <div><p className="pp-step">Day {camp.day} · {camp.phase}</p>
                    <p className="pp-meta">{running ? 'Working in this window now' : camp.started ? 'Session finished for now' : 'Not started yet'}
                      {camp.phase_ends ? ` · this phase runs to day ${camp.phase_ends}` : ''}</p></div></div>
                <p className="pp-sub left">{camp.goal}</p>
                <p className="pp-eyebrow">Today</p>
                <ul className="pp-today">{DOING.filter(([k]) => camp.quota[k] || camp.done[k]).map(([k, name]) => (
                  <li key={k}><span>{name}</span><span className="pp-bar"><i style={{ width: `${Math.min(100, (100 * camp.done[k]) / Math.max(1, camp.quota[k]))}%` }} /></span>
                    <span className="pp-num">{camp.done[k]}/{camp.quota[k]}</span></li>))}</ul>
                {camp.notes.map((n) => <p key={n} className="pp-meta">{n}</p>)}
                {camp.karma != null && <p className="pp-meta">Karma {camp.karma}{camp.next ? ` · ${camp.next.name} starts on day ${camp.next.from_day}` : ''}</p>}
                {toWrite.length > 0 && (
                  <div className="pp-claude">
                    <p className="pp-eyebrow">Waiting for Claude</p>
                    <p className="pp-sub left">{writeSummary(toWrite)}. Claude writes these; the next session delivers them. Ask it in your chat:</p>
                    <blockquote className="theirs">{ask}</blockquote>
                    <button type="button" className="btn sm" onClick={() => { navigator.clipboard.writeText(ask).then(() => { setCopied(true); setTimeout(() => setCopied(false), 1500); }); }}>{copied ? 'Copied' : 'Copy'}</button>
                  </div>
                )}
                {agent?.last?.kind === 'campaign' && !running && agent.last.ok === false && <p className="pp-error" role="alert">{agent.last.error || 'The session stopped with an error.'}</p>}
                {err && <p className="pp-error" role="alert">{err}</p>}
                <button type="button" className={`btn pp-wide${running ? '' : ' pri'}`} onClick={() => session(!running)}>{running ? 'Stop session' : 'Run another session'}</button>
              </div>
            )}
            {running || (camp && !card) ? null : !card ? (
              <div className="pp-home"><img className="pp-mark" alt="" src={`/pigeon/${done ? 'emote-5' : 'standing'}.png`} width={112} height={112} />
                <h1 className="pp-title">{done ? 'All delivered' : 'Waiting for Claude'}</h1>
                <p className="pp-sub">{done ? "Nothing else is waiting. Claude's next approved messages show up here." :
                  'Nothing to send yet. Ask Claude in your chat to find people for this account: each DM or comment it writes and approves shows up here, one at a time.'}</p>
                <p className="pp-meta">The session is on. This page checks for new ones every 15 seconds.</p></div>
            ) : (
              <>
                {camp && <p className="pp-eyebrow">Written by Claude: send one now, or the next session delivers it as today allows</p>}
                <div className="pp-row"><img className="pp-mini" alt="" src={`/pigeon/${busy ? 'scooter' : 'standing'}.png`} width={40} height={40} />
                  <div><p className="pp-step">{label(card)}</p><p className="pp-meta">{Math.min(i, n - 1) + 1} of {n}{card.title ? ` · ${card.title}` : ''}</p></div></div>
                {card.theirs && <><p className="pp-eyebrow">They wrote</p><blockquote className="theirs">{card.theirs}</blockquote></>}
                <p className="pp-eyebrow">Pigeon will send</p>
                <div className="preview">{card.text}</div>
                {err && !camp && <p className="pp-error" role="alert">{err}</p>}
                <div className="pp-actions">
                  <button type="button" className="btn" disabled={!!busy} onClick={() => act(card, 'skip')}>Skip</button>
                  <button type="button" className="btn pri" disabled={!!busy} onClick={() => act(card, 'send')}>{busy === card.id ? 'Sending…' : 'Send'}</button>
                </div>
              </>
            )}
          </div>
        )}

        {view === 'history' && (
          <div className="pp-page">
            {back}
            <h1 className="pp-title left">History</h1>
            {history.length === 0 ? <p className="pp-sub left">Nothing yet. What you send from a session shows up here.</p> : (
              <ol className="pp-list">{history.map((d, k) => (
                <li key={k}><span className={`dot ${d.ok ? 'ok' : 'bad'}`} /><span className="what">{d.label}<span className="pp-meta"> · {d.note}</span></span><span className="when">{ago(d.at)}</span></li>
              ))}</ol>
            )}
          </div>
        )}

        {view === 'profiles' && <div className="pp-page">{back}<LoftProfiles /></div>}

        <footer className="pp-foot">
          <span>{me ? <>Profile: {me.name}</> : 'Loft'}</span>
          <span className="pp-foot-buttons">
            <button type="button" className="pp-icon" aria-label="History" title="History" onClick={() => setView('history')}><HistoryIcon /></button>
            <span className="pp-settings">
              <button type="button" className="pp-icon" aria-label="Settings" aria-haspopup="menu" aria-expanded={menu} onClick={() => setMenu(!menu)}><GearIcon /></button>
              {menu && (
                <span className="pp-menu" role="menu">
                  <button type="button" role="menuitem" className="pp-menu-item" onClick={() => { setMenu(false); onAgent(); }}>Pigeon's own agent (DeepSeek)</button>
                  <button type="button" role="menuitem" className="pp-menu-item" onClick={() => { setMenu(false); setView('profiles'); }}>Browser profiles</button>
                  <button type="button" role="menuitem" className="pp-menu-item" onClick={() => { setMenu(false); checkReddit(); if (me) load(me.id); }}>Refresh</button>
                </span>
              )}
            </span>
          </span>
        </footer>
      </section>
    </div>
  );
}
