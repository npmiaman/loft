import { useEffect, useState } from 'react';
import { deleteLoftProfile, inLoft, listLoftProfiles, type LoftProfile } from '../../../lib/loft';
import { Notice } from '../ui';

/** Inside a Loft browser: the team's browser profiles, and deleting old ones for good (type the name to confirm). Hidden outside Loft. */
export default function LoftProfiles() {
  const [loft, setLoft] = useState(false);
  const [list, setList] = useState<LoftProfile[] | null>(null);
  const [err, setErr] = useState('');
  const [done, setDone] = useState('');
  const [pick, setPick] = useState<LoftProfile | null>(null);
  const [typed, setTyped] = useState('');
  const [busy, setBusy] = useState(false);

  const load = () => listLoftProfiles().then(setList).catch((e) => setErr((e as Error).message));
  useEffect(() => { inLoft().then((y) => { setLoft(y); if (y) load(); }); }, []);
  if (!loft) return null;

  const remove = async () => {
    if (!pick) return;
    setBusy(true); setErr(''); setDone('');
    try {
      const r = await deleteLoftProfile(pick.id, typed);
      setDone(`Deleted ${r.deleted.name}: removed from the team and its session wiped from this computer.`);
      setPick(null); setTyped('');
      await load();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="card">
      <h3>Browser profiles</h3>
      <p className="mut small">Delete old or test profiles for good: each is removed from your team and its session (cookies, Reddit login, history) is wiped. This can't be undone. An open profile can't be deleted: close its browser first.</p>
      {err && <Notice kind="error" onClose={() => setErr('')}>{err}</Notice>}
      {done && <Notice kind="success" onClose={() => setDone('')}>{done}</Notice>}
      {list === null ? <p className="mut small">Loading…</p> : list.length === 0 ? <p className="mut small">No profiles.</p> : (
        <ul className="plain">
          {list.map((p) => (
            <li key={p.id} className="row">
              <span className="grow">{p.name}{p.open && <span className="mut small"> · open</span>}</span>
              <button className="btn sm" disabled={p.open || busy} title={p.open ? 'Close its browser first' : ''}
                aria-label={`Delete ${p.name}`} onClick={() => { setPick(p); setTyped(''); setErr(''); setDone(''); }}>Delete</button>
            </li>
          ))}
        </ul>
      )}
      {pick && (
        <div className="confirm">
          <p className="small">Type <b>{pick.name}</b> to delete it for good.</p>
          <input type="text" aria-label="Profile name to confirm" value={typed} onChange={(e) => setTyped(e.target.value)} autoFocus />
          <div className="row">
            <button className="btn" onClick={() => { setPick(null); setTyped(''); }}>Cancel</button>
            <button className="btn danger" disabled={typed.trim() !== pick.name || busy} onClick={remove}>{busy ? 'Deleting…' : `Delete ${pick.name}`}</button>
          </div>
        </div>
      )}
    </div>
  );
}
