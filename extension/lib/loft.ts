// Is this extension running inside a Loft profile? Loft puts a loft.json beside the extension it installs; a store install has none.
// Inside Loft the browser's traffic goes out through the account's proxy, so anything that isn't Reddit has to be done by Pigeon's agent
// (on the person's own connection), not by this browser.
export const inLoft = (): Promise<boolean> =>
  fetch(chrome.runtime.getURL('loft.json'))
    .then((r) => r.ok)
    .catch(() => false); // a local file in the extension's own package: cheap, so not cached

export const LOFT_SITE_MESSAGE =
  "In Loft, Pigeon's agent reads your website, not this browser: the browser is on the account's proxy, and your site would see that proxy. " +
  'Ask Claude to run agent_setup, or run `pigeon agent setup` in a terminal.';

// ---- Loft's profiles, from inside a Loft browser: list them, delete old ones for good ----
// Loft writes where it is and the extension's own narrow key into loft.json (that key can only list and delete profiles).
export type LoftInfo = { loft: boolean; app?: string; token?: string; build?: string };
export type LoftProfile = { id: number; name: string; open: boolean };

export const loftInfo = (): Promise<LoftInfo | null> =>
  fetch(chrome.runtime.getURL('loft.json'))
    .then((r) => (r.ok ? r.json() : null))
    .catch(() => null);

async function loftCall<T>(path: string, init: RequestInit = {}): Promise<T> {
  const info = await loftInfo();
  if (!info?.token) throw new Error('This Pigeon extension was installed without access to Loft. Reinstall it from Loft (Add account → Install), then reopen the browser.');
  let res: Response;
  try {
    res = await fetch(`${info.app || 'http://127.0.0.1:4410'}${path}`, {
      ...init,
      headers: { 'Content-Type': 'application/json', 'X-Pigeon-Ext': info.token, 'X-Pigeon-Build': (await startupBuild()) || '', ...(init.headers || {}) },
    });
  } catch {
    throw new Error("Can't reach Loft on this computer. Is the Pigeon app running?");
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error((data && (data as any).detail) || `Loft answered ${res.status}`);
  return data as T;
}

export const listLoftProfiles = () => loftCall<LoftProfile[]>('/ext/profiles');

/** Delete a profile for good: removed from the team and its session (cookies, Reddit login, history) wiped. `confirm` must be its exact name. */
export const deleteLoftProfile = (id: number, confirm: string) =>
  loftCall<{ ok: boolean; deleted: { id: number; name: string } }>(`/ext/profiles/${id}/delete`, { method: 'POST', body: JSON.stringify({ confirm }) });

// ---- reloading itself when Loft installs a newer build ----
// The build this copy started with, read once at startup (Loft rewrites loft.json on every install).
let startedWith: string | null | undefined;
/** Tests only: forget the remembered startup build. */
export const _forgetStartupBuild = () => { startedWith = undefined; };
export async function startupBuild(): Promise<string | null> {
  if (startedWith === undefined) startedWith = (await loftInfo())?.build ?? null;
  return startedWith ?? null;
}

/** Is a newer build installed than the one running? Asks Loft (not the file on disk), so it is never fooled by caching. */
export async function newerBuildInstalled(): Promise<boolean> {
  const mine = await startupBuild();
  if (!mine) return false; // not in Loft, or installed before builds were stamped
  try {
    const { build } = await loftCall<{ build: string }>('/ext/build');
    return !!build && build !== mine;
  } catch {
    return false; // Loft not reachable right now: try again later
  }
}

/** Reload this extension if a newer build is installed and nothing is running. Returns true when it reloads. */
export async function reloadIfUpdated(busy: () => boolean, reload: () => void = () => chrome.runtime.reload()): Promise<boolean> {
  if (busy() || !(await newerBuildInstalled())) return false;
  reload();
  return true;
}

// ---- the Session: what Claude wrote and approved for this account, as cards (Loft is this extension's "server" here) ----
export type Card = { id: string; kind: 'dm' | 'comment'; to: string; sub: string; title: string; url: string; theirs: string; text: string };
export type AgentView = { state: string; job: string | null; last: { kind?: string; ok?: boolean; out?: string; error?: string } | null;
  error: string | null; dms_today: number | null; cap: number | null; username: string | null };

/** Which Loft profile this browser is. Remembered per profile (each profile has its own extension storage). Until then: the only
 *  profile that is open, which is this one. With several open, the person picks once (`pick`). */
export async function thisProfile(pick?: LoftProfile): Promise<{ id: number; name: string } | { choose: LoftProfile[] }> {
  if (pick) {
    await chrome.storage.local.set({ loftProfile: { id: pick.id, name: pick.name } });
    return { id: pick.id, name: pick.name };
  }
  const saved = (await chrome.storage.local.get('loftProfile')).loftProfile as { id: number; name: string } | undefined;
  const all = await listLoftProfiles();
  if (saved && all.some((p) => p.id === saved.id)) return saved;
  const open = all.filter((p) => p.open);
  const only = open.length === 1 ? open[0] : undefined;
  if (only) {
    await chrome.storage.local.set({ loftProfile: { id: only.id, name: only.name } });
    return { id: only.id, name: only.name };
  }
  return { choose: open.length ? open : all };
}

export const loftCards = (pid: number) => loftCall<{ cards: Card[]; agent: AgentView; reddit?: { signed_in: boolean | null } }>(`/ext/profiles/${pid}/cards`);
export const loftAgent = (pid: number) => loftCall<AgentView>(`/ext/profiles/${pid}/agent`);
export const sendCard = (pid: number, id: string) => loftCall<{ ok: boolean }>(`/ext/profiles/${pid}/cards/${encodeURIComponent(id)}/send`, { method: 'POST' });
export const skipCard = (pid: number, id: string) => loftCall<{ out: string }>(`/ext/profiles/${pid}/cards/${encodeURIComponent(id)}/skip`, { method: 'POST' });

/** The campaign (Start session): where the account is in its schedule, what today allows and has done, and what Claude still has to
 *  write. Starting runs one session in this window (deliver what Claude wrote, then browse, read, upvote, join, find). */
export type CampaignQuota = { browse_min: number; upvote: number; join: number; comment: number; post: number; dm: number };
export type Campaign = { day: number; started: boolean; phase: string; goal: string; quota: CampaignQuota; done: CampaignQuota;
  left: CampaignQuota; karma: number | null; notes: string[]; phase_ends: number | null; next: { name: string; from_day: number } | null };
export type ToWrite = { kind: 'reply' | 'dm_reply' | 'comment' | 'dm' | 'post'; id: string; to: string; sub: string };
export const loftCampaign = (pid: number) => loftCall<{ campaign: Campaign; to_write: ToWrite[]; agent: AgentView }>(`/ext/profiles/${pid}/campaign`);
export const startCampaign = (pid: number) => loftCall<{ ok: boolean; job: string }>(`/ext/profiles/${pid}/campaign/start`, { method: 'POST' });
export const stopCampaign = (pid: number) => loftCall<{ ok: boolean; state: string }>(`/ext/profiles/${pid}/campaign/stop`, { method: 'POST' });
