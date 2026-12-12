import { useState } from 'react';
import { packProspects, unpackProspects } from '../../../lib/scout/pack';
import { getContacted, putLead, getSettings, DEFAULT_SCOUT_CFG, EMPTY_SCOUT, listLeads } from '../../../lib/storage';
import { classifyError, track } from '../../../lib/telemetry';
import { useLeads, useStore } from '../../../lib/useStore';
import type { ScoutConfig } from '../../../lib/types';
import { DEFAULT_SETTINGS } from '../../../lib/storage';
import { Field, Notice, Pill, Toggle, send } from '../ui';

const download = (name: string, text: string) => {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([text], { type: 'application/json' }));
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
};

/** The scout: a headless worker that works out the ICP's problems, finds the people who have them, and has the outreach ready. */
export default function ScoutTab({ goto }: { goto: (t: string) => void }) {
  const [map, setMap] = useStore('problemMap', null);
  const [cfg0, setCfg] = useStore('scoutCfg', DEFAULT_SCOUT_CFG);
  const [sc] = useStore('scout', EMPTY_SCOUT);
  const [product] = useStore('product', null);
  const [rawSettings] = useStore('settings', DEFAULT_SETTINGS);
  const settings = { ...DEFAULT_SETTINGS, ...rawSettings };
  const leads = useLeads();
  const cfg: ScoutConfig = { ...DEFAULT_SCOUT_CFG, ...cfg0 };
  const [icp, setIcp] = useState<string | null>(null);
  const [busy, setBusy] = useState('');
  const [msg, setMsg] = useState<{ kind: 'error' | 'info' | 'success'; text: string; at: string } | null>(null);
  const [packs, setPacks] = useState(1);
  const icpText = icp ?? (cfg.icp || map?.icp || product?.icp || '');
  const say = (at: string, kind: 'error' | 'info' | 'success', text: string) => setMsg({ at, kind, text });
  const at = (id: string) => msg?.at === id && <Notice kind={msg.kind} onClose={() => setMsg(null)}>{msg.text}</Notice>;

  const scout = leads.filter((l) => l.source === 'scout');
  const count = (f: (l: (typeof scout)[number]) => boolean) => scout.filter(f).length;
  const waiting = count((l) => l.status === 'draft');
  const ready = count((l) => l.status === 'ready');
  const noMsg = count((l) => l.status === 'queued' && !l.message);
  const reach = scout.filter((l) => l.status === 'queued' || l.status === 'draft' || l.status === 'ready').length;

  const think = async () => {
    const started = Date.now();
    setBusy('think');
    setMsg(null);
    await setCfg({ ...cfg, icp: icpText.trim() });
    track('scout_think_started', { icp_len: icpText.trim().length });
    const r = await send<{ problems: number }>({ type: 'scout:think', icp: icpText });
    setBusy('');
    say('think', r.ok ? 'success' : 'error', r.ok ? `Worked out ${r.problems} problems. Switch off any that are wrong, then find people.` : r.error ?? 'Failed');
    track('scout_think_finished', {
      ok: r.ok,
      problems_count: r.ok ? r.problems : 0,
      duration_ms: Date.now() - started,
      ...(r.ok ? {} : classifyError(r.error ?? 'Failed')),
    });
  };
  const start = async () => {
    setMsg(null);
    await setCfg({ ...cfg, icp: icpText.trim() });
    track('scout_start_clicked', { where: settings.scoutUrl ? 'backend' : 'browser', has_map: !!map });
    const r = await send({ type: 'scout:start' });
    if (!r.ok) {
      say('run', 'error', r.error ?? 'Could not start');
      track('scout_start_failed', { ...classifyError(r.error ?? 'Could not start') });
    }
  };
  const act = async (id: string, type: string, done: (r: any) => string) => {
    const started = Date.now();
    setBusy(id);
    setMsg(null);
    if (id === 'write') track('scout_write_queued_clicked', { queued_count: noMsg });
    else if (id === 'posts') track('scout_posts_clicked');
    const r = await send<any>({ type });
    setBusy('');
    say(id, r.ok ? 'success' : 'error', r.ok ? done(r) : r.error ?? 'Failed');
    if (id === 'write') {
      track('scout_write_queued_finished', {
        ok: r.ok,
        written_count: r.ok ? r.written : 0,
        duration_ms: Date.now() - started,
        ...(r.ok ? {} : classifyError(r.error ?? 'Failed')),
      });
    } else if (id === 'posts') {
      track('scout_posts_finished', {
        ok: r.ok,
        posts_count: r.ok ? r.posts : 0,
        duration_ms: Date.now() - started,
        ...(r.ok ? {} : classifyError(r.error ?? 'Failed')),
      });
    }
  };

  const exportPacks = async () => {
    const all = await listLeads();
    const n = Math.max(1, Math.min(10, packs));
    for (let i = 0; i < n; i++) {
      const p = packProspects(all, Date.now(), n > 1 ? { index: i, of: n } : undefined);
      download(`pigeon-prospects${n > 1 ? `-${i + 1}of${n}` : ''}-${new Date().toISOString().slice(0, 10)}.json`, JSON.stringify(p, null, 1));
    }
    track('scout_pack_exported', { file_count: n, leads_count: reach });
    say('pack', 'success', `Exported ${reach} people${n > 1 ? ` split into ${n} files, one per browser profile` : ''}. Import the file in each profile's Pigeon.`);
  };
  const importPack = async (f: File | undefined) => {
    if (!f) return;
    try {
      const known = new Set((await listLeads()).map((l) => l.username.toLowerCase()));
      for (const u of await getContacted()) known.add(u);
      const { leads: add, skipped } = unpackProspects(await f.text(), known, (await getSettings()).myUsername);
      for (const l of add) await putLead(l);
      track('scout_pack_imported', { ok: true, imported_count: add.length, skipped_count: skipped.length });
      say('pack', 'success', `Imported ${add.length} people${skipped.length ? `, skipped ${skipped.length} (already known, or invalid)` : ''}. Their messages wait for your approval in Review.`);
    } catch (e) {
      track('scout_pack_imported', { ok: false, ...classifyError(e) });
      say('pack', 'error', (e as Error).message);
    }
  };

  const patchProblem = (id: string, on: boolean) => {
    const prob = map?.problems.find((p) => p.id === id);
    track('scout_problem_toggled', { problem_id: id, enabled: on, severity: prob?.severity });
    if (map) setMap({ ...map, problems: map.problems.map((p) => (p.id === id ? { ...p, enabled: on } : p)) });
  };
  const num = (k: 'days' | 'maxSearches' | 'maxProspects', min: number, max: number) => (e: React.ChangeEvent<HTMLInputElement>) => {
    const v = Number(e.target.value);
    if (Number.isFinite(v) && v >= min && v <= max) {
      const val = Math.round(v);
      track('scout_config_changed', { setting: k, value: val });
      setCfg({ ...cfg, [k]: val });
    }
  };

  return (
    <>
      <div className="card">
        <h3>1. Who are you looking for?</h3>
        <div className="mut small mb-8">
          The scout thinks like your buyer: what goes wrong in their week, what they would type on Reddit, and what they post while in the situation without ever naming the problem. Then it searches for those people.
        </div>
        <Field label="Ideal customer" hint={product ? 'Starts from your product profile. Edit freely.' : 'Who they are and the situation they are in.'}>
          <textarea value={icpText} onChange={(e) => setIcp(e.target.value)} placeholder="e.g. solo founders shipping a B2B SaaS who are trying to get their first 10 customers" />
        </Field>
        <button className="btn pri" disabled={!icpText.trim() || !!busy || sc.running} onClick={think}>{busy === 'think' ? 'Thinking…' : map ? 'Think again' : 'Think about their problems'}</button>
        {at('think')}
      </div>

      {map && (
        <div className="card">
          <h3>2. Their problems <span className="mut small">(switch off the wrong ones)</span></h3>
          {map.reasoning && <div className="mut small mb-8">{map.reasoning}</div>}
          {map.problems.map((p) => (
            <div className="item" key={p.id}>
              <div className="row">
                <input type="checkbox" aria-label={`Search for: ${p.statement}`} checked={p.enabled} onChange={(e) => patchProblem(p.id, e.target.checked)} />
                <span className="t grow">{p.statement}</span>
                <Pill tone={p.severity >= 4 ? 'bad' : p.severity >= 3 ? 'warn' : 'neutral'}>Pain {p.severity}/5</Pill>
              </div>
              <div className="why small">{p.who}</div>
              <div className="small mut">They'd write: {p.theirWords.slice(0, 3).join(' · ')}</div>
              {p.situations.length > 0 && <div className="small mut">Or they're just in it: {p.situations.slice(0, 2).join(' · ')}</div>}
              <div className="small mut">{p.subs.map((s) => 'r/' + s).join(' ')}</div>
            </div>
          ))}
          {map.excludes.length > 0 && <div className="mut small mt-8">Ignored as not a fit: {map.excludes.join(' · ')}</div>}
        </div>
      )}

      <div className="card">
        <h3>3. Find the people</h3>
        <div className="mut small mb-8">
          Reads public Reddit pages without any login, and never opens the Reddit window or moves the cursor. Every post is read, not keyword-matched. Nothing is sent or posted.
          {' '}<b>{settings.scoutUrl ? 'Runs on your scout backend.' : 'Runs in this browser, signed out (slower). Set a backend in Settings to run it there.'}</b>
        </div>
        <div className="row mb-8">
          <Field label="Last N days"><input type="text" inputMode="numeric" defaultValue={cfg.days} onChange={num('days', 1, 365)} /></Field>
          <Field label="Searches"><input type="text" inputMode="numeric" defaultValue={cfg.maxSearches} onChange={num('maxSearches', 5, 120)} /></Field>
          <Field label="Max people"><input type="text" inputMode="numeric" defaultValue={cfg.maxProspects} onChange={num('maxProspects', 5, 300)} /></Field>
        </div>
        <Toggle checked={cfg.mineComments} onChange={(v) => { track('scout_config_changed', { setting: 'mineComments', value: v }); setCfg({ ...cfg, mineComments: v }); }} label="Read the comments too" hint="Takes commenters whose own words show the situation." />
        <Toggle checked={cfg.expand} onChange={(v) => { track('scout_config_changed', { setting: 'expand', value: v }); setCfg({ ...cfg, expand: v }); }} label="Find more people like the best ones" hint="Asks the model how other people in the same spot would phrase it, and searches again." />
        <Toggle checked={cfg.writeMessages} onChange={(v) => { track('scout_config_changed', { setting: 'writeMessages', value: v }); setCfg({ ...cfg, writeMessages: v }); }} label="Write the comment and DM for each good lead" hint="Drafts wait in Review for your approval." />
        <div className="row mt-8">
          {!sc.running ? (
            <button className="btn pri grow" disabled={!map && !icpText.trim()} onClick={start}>{map ? 'Find people' : 'Think, then find people'}</button>
          ) : (
            <button className="btn danger solid grow" onClick={() => { track('scout_stop_clicked', { phase: sc.phase }); send({ type: 'scout:stop' }); }}>Stop</button>
          )}
        </div>
        {sc.running && (
          <div className="small mut mt-8">
            {sc.phase} · searches {sc.searches.done}/{sc.searches.total} · {sc.candidates} worth reading · {sc.read} read
          </div>
        )}
        {sc.startedAt > 0 && (
          <div className="stats mt-8">
            <div><b>{sc.found.good}</b><span>good</span></div>
            <div><b>{sc.found.maybe}</b><span>maybe</span></div>
            <div><b>{sc.found.long}</b><span>long shots</span></div>
            <div><b>{sc.written}</b><span>messages</span></div>
          </div>
        )}
        {!sc.running && sc.note && <Notice kind="info">{sc.note}</Notice>}
        {!sc.running && sc.error && <Notice kind="error">{sc.error}</Notice>}
        {at('run')}
      </div>

      <div className="card">
        <h3>4. Ready to reach out</h3>
        <div className="small mb-8">
          <b>{reach}</b> people ready · {waiting} messages waiting for your approval · {ready} approved · {noMsg} with no message yet
        </div>
        <div className="row mb-8">
          <button className="btn pri" onClick={() => goto('review')}>Review drafts</button>
          <button className="btn" disabled={!!busy || sc.running || noMsg === 0} onClick={() => act('write', 'scout:write', (r) => `Wrote ${r.written} messages.`)}>{busy === 'write' ? 'Writing…' : `Write for the other ${noMsg}`}</button>
          <button className="btn" disabled={!!busy || !map} onClick={() => act('posts', 'scout:posts', (r) => `Wrote ${r.posts} post ideas from these problems. See Review > Posts.`)}>{busy === 'posts' ? 'Writing…' : 'Write posts'}</button>
        </div>
        {at('write')}
        {at('posts')}
        <div className="mut small mb-4">Reaching out from several browser profiles? Export one file per profile, import each in that profile's Pigeon. Nobody already messaged comes back, and nothing arrives pre-approved.</div>
        <div className="row">
          <input type="text" inputMode="numeric" aria-label="Number of files" style={{ width: 52 }} value={packs} onChange={(e) => setPacks(Number(e.target.value) || 1)} />
          <button className="btn" disabled={reach === 0} onClick={exportPacks}>Export {packs > 1 ? `${packs} files` : 'pack'}</button>
          <label className="btn">
            Import pack
            <input type="file" accept="application/json,.json" hidden onChange={(e) => { importPack(e.target.files?.[0]); e.target.value = ''; }} />
          </label>
        </div>
        {at('pack')}
      </div>
    </>
  );
}
