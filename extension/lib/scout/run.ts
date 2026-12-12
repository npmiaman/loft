// The scout inside the extension. It does no Reddit browsing of its own and uses no login: the pipeline (pipeline.ts) either runs here
// with anonymous reads, or the job goes to the scout backend (backend/server.ts) and the results are imported. Either way the output is the
// same: leads (status "draft" once a DM is written) and comment drafts, all waiting for approval in Review.
import * as store from '../storage';
import { DEFAULT_SCOUT_CFG, EMPTY_SCOUT, getContacted, getLead, getSettings, listLeads, putLead } from '../storage';
import { fetchRules } from '../sop/compile';
import type { Lead, Opportunity, PostIdea, ProblemMap, ScoutConfig, ScoutState } from '../types';
import { browserDeps } from './browser-deps';
import type { Deps } from './deps';
import { EMPTY_STATE, runScout, Stop, writeDrafts, WRITE_MAX, type ScoutIO } from './pipeline';
import { thinkProblems } from './problems';
import { getJob, startJob, stopJob } from './remote';
import { Blocked } from './search';
import { writeProblemPosts } from './write';
import { classifyError, track } from '../telemetry';

let stopFlag = false;
let running = false;
let keepalive: ReturnType<typeof setInterval> | null = null;

export const scoutRunning = () => running;

/** Signed-out reads are limited harder than signed-in ones: go slowly when running in the browser. */
const BROWSER_GAP_MS = 6000;

// ---------------------------------------------------------------- storing what the scout finds
/**
 * Upsert one scout lead into the extension. Never touches a lead you have already acted on (anything past "needs a message"), never
 * brings back someone already messaged, and turns a drafted public reply into a comment draft waiting in Review.
 */
export async function importLead(l: Lead, contacted?: Set<string>): Promise<boolean> {
  if ((contacted ?? (await getContacted())).has(l.username.toLowerCase())) return false;
  const cur = await getLead(l.username);
  if (cur && cur.status !== 'queued') return false;
  if (cur?.message && !l.message) return false;
  const { comment, ...lead } = l;
  await putLead(lead);
  if (comment && l.postUrl) {
    const opps = await store.get('opportunities');
    if (!opps.some((o) => o.id === l.postUrl)) {
      const o: Opportunity = {
        id: l.postUrl, postUrl: 'https://www.reddit.com' + l.postUrl, title: l.postTitle, subreddit: l.subreddit, author: l.username,
        draft: comment, why: l.reason, status: 'pending', createdAt: Date.now(), read: `${l.signal ?? 'stated'} · ${l.reason}`,
      };
      await store.set('opportunities', [o, ...opps].slice(0, 150));
    }
  }
  return true;
}

async function knownUsers(): Promise<Set<string>> {
  const known = new Set((await listLeads()).map((l) => l.username.toLowerCase()));
  for (const u of await getContacted()) known.add(u);
  return known;
}

let state: ScoutState = EMPTY_SCOUT;
const upd = (patch: Partial<ScoutState>) => {
  state = { ...state, ...patch };
  return store.set('scout', state);
};

// ---------------------------------------------------------------- run in the browser (logged out)
async function runLocal(deps: Deps) {
  const cfg: ScoutConfig = { ...DEFAULT_SCOUT_CFG, ...(await store.get('scoutCfg')) };
  const contacted = await getContacted();
  const io: ScoutIO = {
    me: (await getSettings()).myUsername,
    seen: new Set(await store.get('scoutSeen')),
    known: await knownUsers(),
    check: () => { if (stopFlag) throw new Stop(); },
    progress: async (s) => { await upd({ ...s, where: 'browser' }); },
    log: store.log,
    saveLead: async (l) => { await importLead(l, contacted); },
    saveSeen: () => store.set('scoutSeen', [...io.seen].slice(-4000)),
    saveMap: (m) => store.set('problemMap', m),
    onEvent: (ev, props) => track(ev, props),
  };
  await runScout(io, deps, { cfg, product: await store.get('product'), map: await store.get('problemMap'), gapMs: BROWSER_GAP_MS });
}

// ---------------------------------------------------------------- run on the backend
export const pollConfig = { ms: 3000 }; // tests shorten it

/** Follow a backend job until it finishes, importing leads as they appear. Resumable: the job id lives in the scout state. */
async function follow(url: string, token: string, id: string) {
  const contacted = await getContacted();
  for (;;) {
    if (stopFlag) {
      await stopJob(url, token, id).catch(() => {});
      throw new Stop();
    }
    const j = await getJob(url, token, id);
    for (const l of j.leads) await importLead(l, contacted);
    if (j.map) await store.set('problemMap', j.map);
    await upd({ ...j.state, jobId: id, where: 'backend', running: j.state.running });
    if (!j.state.running) {
      const seen = new Set(await store.get('scoutSeen'));
      for (const x of j.seen) seen.add(x);
      await store.set('scoutSeen', [...seen].slice(-4000));
      if (j.error) throw new Error(j.error);
      store.log('ok', `Scout done on the backend: ${j.state.found.good} good, ${j.state.found.maybe} maybe, ${j.state.found.long} long shots; ${j.state.written} messages waiting for your approval`);
      return;
    }
    await new Promise((r) => setTimeout(r, pollConfig.ms));
  }
}

async function runRemote(url: string, token: string, key: string) {
  const cfg: ScoutConfig = { ...DEFAULT_SCOUT_CFG, ...(await store.get('scoutCfg')) };
  const { id } = await startJob(url, token, {
    cfg, product: await store.get('product'), map: await store.get('problemMap'),
    known: [...(await knownUsers())], seen: await store.get('scoutSeen'),
  }, key);
  await upd({ jobId: id, where: 'backend' });
  await follow(url, token, id);
}

// ---------------------------------------------------------------- start / stop / resume
async function guarded(where: 'backend' | 'browser', fn: () => Promise<void>) {
  const startedAt = Date.now();
  keepalive = setInterval(() => chrome.runtime.getPlatformInfo().catch(() => {}), 10_000);
  let ok = true;
  let stopReason: 'completed' | 'stopped' | 'blocked' | 'error' = 'completed';
  let errInfo: { error_kind?: string; error_message?: string } = {};
  try {
    await fn();
  } catch (e) {
    if (e instanceof Stop) {
      stopReason = 'stopped';
      store.log('info', 'Scout stopped');
    } else {
      ok = false;
      stopReason = e instanceof Blocked ? 'blocked' : 'error';
      errInfo = classifyError(e);
      const m = (e as Error).message ?? String(e);
      store.log(e instanceof Blocked ? 'warn' : 'error', `Scout: ${m}`);
      await upd({ error: m });
    }
  } finally {
    if (keepalive) clearInterval(keepalive);
    keepalive = null;
    running = false;
    await upd({ running: false, phase: 'idle', finishedAt: Date.now(), jobId: undefined });
    track('scout_finished', {
      where,
      ok,
      stop_reason: stopReason,
      duration_ms: Date.now() - startedAt,
      searches_done: state.searches.done,
      searches_total: state.searches.total,
      candidates_count: state.candidates,
      read_count: state.read,
      good_count: state.found.good,
      maybe_count: state.found.maybe,
      long_count: state.found.long,
      written_count: state.written,
      ...errInfo,
    });
  }
}

export const stopScout = () => { stopFlag = true; };

export async function startScout(deps: Deps = browserDeps): Promise<{ ok: boolean; error?: string }> {
  if (running) return { ok: false, error: 'The scout is already running.' };
  const s = await getSettings();
  const remote = s.scoutUrl.trim();
  if (!remote && !s.deepseekKey) return { ok: false, error: 'Add your DeepSeek key in Settings, or set a scout backend address.' };
  if (remote && !s.scoutToken) return { ok: false, error: 'Add the scout backend token in Settings.' };
  const where: 'backend' | 'browser' = remote ? 'backend' : 'browser';
  const cfg = { ...DEFAULT_SCOUT_CFG, ...(await store.get('scoutCfg')) };
  running = true;
  stopFlag = false;
  state = { ...EMPTY_STATE, running: true, phase: remote ? 'sending to the backend' : 'starting', startedAt: Date.now(), where };
  await store.set('scout', state);
  store.log('info', remote ? 'Scout started on the backend' : 'Scout started in the browser (signed out)');
  track('scout_started', {
    where,
    days: cfg.days,
    max_searches: cfg.maxSearches,
    max_prospects: cfg.maxProspects,
    mine_comments: cfg.mineComments,
    expand: cfg.expand,
    write_messages: cfg.writeMessages,
  });
  void guarded(where, () => (remote ? runRemote(remote, s.scoutToken, s.deepseekKey) : runLocal(deps)));
  return { ok: true };
}

/** Service worker restarted mid-job: pick the backend job up again. */
export async function resumeScout() {
  if (running) return;
  const [s, st] = [await getSettings(), await store.get('scout')];
  if (!st.running || !st.jobId || !s.scoutUrl) {
    if (st.running) await store.set('scout', { ...st, running: false, phase: 'idle' });
    return;
  }
  running = true;
  stopFlag = false;
  state = st;
  track('scout_resumed', { where: 'backend' });
  void guarded('backend', () => follow(s.scoutUrl.trim(), s.scoutToken, st.jobId!));
}

// ---------------------------------------------------------------- one-off helpers (model only; no Reddit login involved)
/** Just the thinking step: ICP in, problem map out (saved). */
export async function thinkOnly(icp: string, deps: Deps = browserDeps): Promise<ProblemMap> {
  const map = await thinkProblems(deps, icp, await store.get('product'));
  await store.set('problemMap', map);
  return map;
}

/** Write drafts for scout leads that still have none (e.g. long shots you decided to pursue). */
export async function writeForQueued(deps: Deps = browserDeps): Promise<number> {
  if (running) throw new Error('The scout is busy.');
  running = true;
  stopFlag = false;
  try {
    const todo = (await listLeads()).filter((l) => l.source === 'scout' && l.status === 'queued' && !l.message).slice(0, WRITE_MAX);
    const contacted = await getContacted();
    return await writeDrafts(
      { check: () => { if (stopFlag) throw new Stop(); }, log: store.log, saveLead: async (l) => { await importLead(l, contacted); } },
      deps, await store.get('product'), await store.get('problemMap'), todo,
    );
  } finally {
    running = false;
  }
}

/** Value-first post ideas, one per problem, shaped by each subreddit's rules. */
export async function postsFromProblems(deps: Deps = browserDeps): Promise<PostIdea[]> {
  const map = await store.get('problemMap');
  if (!map) throw new Error('Run "Think" first so there are problems to write about.');
  const ideas = await writeProblemPosts(deps, await store.get('product'), map, await store.get('subreddits'), fetchRules, 5);
  if (!ideas.length) throw new Error('Could not write any post that passed the checks. Try again.');
  await store.set('postIdeas', ideas);
  return ideas;
}
