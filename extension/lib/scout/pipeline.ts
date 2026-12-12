// The scout pipeline, with no browser, no storage and no Reddit login in it: everything it needs comes in through `ScoutIO` (where
// results and progress go) and `Deps` (the model and anonymous Reddit reads). The same code runs inside the extension and on the backend.
//
//   think  ICP -> problem map            (problems.ts)
//   search problem map -> Reddit queries (search.ts)
//   read   every survivor, graded        (grade.ts)
//   mine   best threads -> commenters who show the situation
//   expand best leads -> "people like this"
//   write  comment + DM per good/maybe   (write.ts)
import { LlmError } from '../llm-error';
import type { Lead, ProblemMap, Product, ScoutConfig, ScoutState } from '../types';
import type { Deps } from './deps';
import { gradeBatch, gradeOf, type Graded } from './grade';
import { mapBrief, thinkProblems } from './problems';
import { buildSearchPlan, dedupeOrdered, interleave, parseListing, parseThread, politeFetch, prefilter, searchPath, type Cand, type SearchLine } from './search';
import { writeOutreach } from './write';

export class Stop extends Error {}

export const EMPTY_STATE: ScoutState = {
  running: false, phase: 'idle', startedAt: 0, finishedAt: 0, searches: { done: 0, total: 0 }, candidates: 0, read: 0,
  found: { good: 0, maybe: 0, long: 0 }, written: 0,
};

export interface ScoutIO {
  me: string; // the user's own Reddit name, never returned as a lead ('' on the backend)
  seen: Set<string>; // ids already graded (mutated)
  known: Set<string>; // lowercase usernames already a lead or already messaged (mutated)
  check(): void; // throws Stop
  progress(s: ScoutState): Promise<void>;
  log(level: 'info' | 'warn' | 'error' | 'ok', msg: string): void;
  /** Upsert a lead. Called when found (status queued) and again when its messages are written (status draft). */
  saveLead(l: Lead): Promise<void>;
  saveSeen(): Promise<void>;
  saveMap(m: ProblemMap): Promise<void>;
  onEvent?(event: string, properties?: Record<string, unknown>): void;
}

export interface ScoutInput {
  cfg: ScoutConfig;
  product: Product | null;
  map: ProblemMap | null;
  /** Gap between Reddit requests. Signed-out reads are limited harder than signed-in ones, so the backend uses a slower pace. */
  gapMs?: number;
}

export const WRITE_MAX = 30;
export const COMMENT_MAX = 12;
const GRADE_BATCH = 8;

interface Ctx {
  io: ScoutIO;
  st: ScoutState;
  deps: Deps;
  cfg: ScoutConfig;
  map: ProblemMap;
  product: Product | null;
  fetch: ReturnType<typeof politeFetch>;
  saved: Lead[]; // leads this run created
  byId: Map<string, Cand>;
  capped: number;
}

const upd = (c: Ctx, patch: Partial<ScoutState>) => {
  c.st = { ...c.st, ...patch };
  return c.io.progress(c.st);
};
const fatal = (e: unknown) => e instanceof LlmError && (e.status === 401 || e.status === 402);

/** Grade a pool (already filtered, ordered) and save whoever is a lead. */
async function gradeAndSave(c: Ctx, pool: Cand[], limit: number, stageName = 'grade'): Promise<void> {
  const stageStart = c.deps.now();
  const take = pool.slice(0, limit);
  const graded: Graded[] = [];
  for (let i = 0; i < take.length; i += GRADE_BATCH) {
    c.io.check();
    await upd(c, { phase: `reading ${Math.min(i + GRADE_BATCH, take.length)}/${take.length}` });
    try {
      graded.push(...(await gradeBatch(c.deps, c.product, c.map, take.slice(i, i + GRADE_BATCH))));
    } catch (e) {
      if (fatal(e)) throw e;
      c.io.log('warn', `Scout: could not read a batch (${(e as Error).message}); continuing.`);
    }
    await upd(c, { read: c.st.read + Math.min(GRADE_BATCH, take.length - i) });
  }
  for (const g of take) c.io.seen.add(g.id);
  graded.sort((a, b) => b.fit - a.fit);
  let savedHere = 0;
  for (const g of graded) {
    const cand = c.byId.get(g.id);
    const grade = gradeOf(g.fit);
    if (!cand || !grade || !g.dmOk || g.signal === 'none') continue;
    if (c.saved.length >= c.cfg.maxProspects) break;
    const key = cand.author.toLowerCase();
    if (c.io.known.has(key)) continue;
    c.io.known.add(key);
    const lead: Lead = {
      username: cand.author,
      subreddit: cand.sub,
      postUrl: cand.url,
      postTitle: cand.title,
      snippet: (cand.kind === 'post' ? `${cand.title}\n${cand.text}` : cand.text).slice(0, 600),
      fit: g.fit,
      intent: g.signal,
      reason: g.reason,
      status: 'queued',
      source: 'scout',
      createdAt: c.deps.now(),
      signal: g.signal as Lead['signal'],
      grade,
      problem: c.map.problems.find((p) => p.id === g.problemId)?.statement,
      specifics: g.specifics,
      postedAt: cand.created || undefined,
    };
    await c.io.saveLead(lead);
    c.saved.push(lead);
    savedHere++;
    await upd(c, { found: { ...c.st.found, [grade]: c.st.found[grade] + 1 } });
  }
  await c.io.saveSeen();
  c.io.onEvent?.('scout_stage_finished', {
    stage: stageName,
    duration_ms: Math.max(0, c.deps.now() - stageStart),
    pool_count: take.length,
    graded_count: graded.length,
    saved_count: savedHere,
    good_count: c.st.found.good,
    maybe_count: c.st.found.maybe,
    long_count: c.st.found.long,
  });
}

/** Search lines -> filtered, interleaved, de-duplicated pool. */
async function harvest(c: Ctx, lines: SearchLine[]): Promise<Cand[]> {
  const stageStart = c.deps.now();
  const groups: Cand[][] = [];
  for (const line of lines) {
    c.io.check();
    await upd(c, { phase: `searching: ${line.sub ? 'r/' + line.sub : 'all of Reddit'} · ${line.q.slice(0, 40)}` });
    const j = await c.fetch(searchPath(line, c.cfg.days));
    await upd(c, { searches: { ...c.st.searches, done: c.st.searches.done + 1 } });
    if (!j) continue;
    const { cands, raw } = parseListing(j);
    if (raw >= 100) c.capped++;
    const f = prefilter(
      cands.map((x) => ({ ...x, problemId: line.problemId })),
      { now: c.deps.now(), days: c.cfg.days, me: c.io.me, seen: c.io.seen, known: c.io.known },
    );
    for (const x of f) c.byId.set(x.id, x);
    groups.push(f);
  }
  const pool = dedupeOrdered(interleave(groups));
  await upd(c, { candidates: c.st.candidates + pool.length });
  c.io.onEvent?.('scout_stage_finished', {
    stage: 'harvest',
    duration_ms: Math.max(0, c.deps.now() - stageStart),
    searches_count: lines.length,
    candidates_count: pool.length,
    capped_count: c.capped,
  });
  return pool;
}

async function mine(c: Ctx, leads: Lead[]) {
  const stageStart = c.deps.now();
  const byUrl = new Map([...c.byId.values()].map((x) => [x.url, x]));
  const threads = leads
    .filter((l) => l.signal !== 'comment' && l.grade !== 'long')
    .map((l) => byUrl.get(l.postUrl))
    .filter((x): x is Cand => !!x && x.comments >= 5)
    .slice(0, 10);
  const pool: Cand[] = [];
  for (const cand of threads) {
    c.io.check();
    await upd(c, { phase: `reading comments: ${cand.title.slice(0, 40)}` });
    const j = await c.fetch(`/r/${encodeURIComponent(cand.sub)}/comments/${cand.id.replace(/^t3_/, '')}.json?limit=200&depth=2&sort=top`);
    if (!j) continue;
    const f = prefilter(parseThread(j).map((x) => ({ ...x, problemId: cand.problemId })), { now: c.deps.now(), days: 3650, me: c.io.me, seen: c.io.seen, known: c.io.known });
    for (const x of f) c.byId.set(x.id, x);
    pool.push(...f);
  }
  const uniq = dedupeOrdered(pool);
  c.io.onEvent?.('scout_stage_finished', {
    stage: 'mine',
    duration_ms: Math.max(0, c.deps.now() - stageStart),
    threads_count: threads.length,
    candidates_count: uniq.length,
  });
  if (uniq.length) await gradeAndSave(c, uniq, 80, 'grade_comments');
}

async function expand(c: Ctx, best: Lead[]) {
  const stageStart = c.deps.now();
  const seeds = best.filter((l) => l.grade === 'good').slice(0, 5);
  if (!seeds.length || c.saved.length >= c.cfg.maxProspects) return;
  await upd(c, { phase: 'finding people like the best leads' });
  const r = await c.deps.llm<{ queries?: { q?: string; sub?: string }[] }>({
    system:
      'You find MORE people who have the same problem as the examples. Respond in json only: {"queries":[{"q":str,"sub":str ("" for site-wide)}]}. ' +
      'Write 6-8 Reddit search queries the way OTHER people in the same spot would title their posts: different words from the examples, specific, lowercase, 4-9 words each, ' +
      'sub-scoped (a real subreddit name without r/) when you know where they post. Never reuse an example\'s words verbatim.',
    user: mapBrief(c.map) + '\n\nEXAMPLES OF PEOPLE WHO FIT:\n' + seeds.map((l) => `- ${l.postTitle} (${l.specifics?.join(', ') ?? ''}) [${l.problem ?? ''}]`).join('\n'),
    maxTokens: 700,
    temperature: 0.8,
  });
  const lines: SearchLine[] = (r.queries ?? [])
    .map((x) => ({ sub: (x.sub ?? '').replace(/^\/?r\//i, '').replace(/[^\w]/g, '') || null, q: String(x.q ?? '').replace(/["()':]/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 100), problemId: '', kind: 'echo' as const }))
    .filter((l) => l.q.length >= 8)
    .slice(0, 8);
  c.io.onEvent?.('scout_stage_finished', {
    stage: 'expand',
    duration_ms: Math.max(0, c.deps.now() - stageStart),
    queries_count: lines.length,
  });
  if (!lines.length) return;
  await upd(c, { searches: { ...c.st.searches, total: c.st.searches.total + lines.length } });
  const pool = await harvest(c, lines);
  if (pool.length) await gradeAndSave(c, pool, 60, 'grade_expand');
}

/** Write the DM (and for good post-leads, a public comment) for these leads and save them as drafts. Returns how many got a DM. */
export async function writeDrafts(io: Pick<ScoutIO, 'check' | 'log' | 'saveLead'>, deps: Deps, product: Product | null, map: ProblemMap | null, leads: Lead[], onWritten?: () => Promise<void>): Promise<number> {
  let comments = 0;
  let written = 0;
  for (const [i, l] of leads.entries()) {
    io.check();
    const wantComment = l.signal !== 'comment' && l.grade === 'good' && !!l.postUrl && comments < COMMENT_MAX;
    try {
      const o = await writeOutreach({ deps, product, map, lead: l, variant: i, wantComment });
      if (!o.dm && !o.comment) continue;
      const next: Lead = { ...l, ...(o.dm ? { message: o.dm, status: 'draft' as const } : {}), ...(o.comment ? { comment: o.comment } : {}), ...(o.why && !l.reason ? { reason: o.why } : {}) };
      await io.saveLead(next);
      if (o.dm) { written++; await onWritten?.(); }
      if (o.comment) comments++;
    } catch (e) {
      if (fatal(e)) throw e;
      io.log('warn', `Scout: could not write for u/${l.username}: ${(e as Error).message}`);
    }
  }
  return written;
}

export interface ScoutResult {
  map: ProblemMap;
  leads: Lead[]; // as saved, messages included
  state: ScoutState;
}

export async function runScout(io: ScoutIO, deps: Deps, input: ScoutInput): Promise<ScoutResult> {
  const { cfg, product } = input;
  let st: ScoutState = { ...EMPTY_STATE, running: true, startedAt: deps.now(), phase: 'starting' };
  await io.progress(st);
  let map = input.map;
  if (!map || (cfg.icp.trim() && map.icp !== cfg.icp.trim())) {
    const thinkStart = deps.now();
    st = { ...st, phase: 'thinking about their problems' };
    await io.progress(st);
    map = await thinkProblems(deps, cfg.icp, product);
    await io.saveMap(map);
    io.log('ok', `Scout: worked out ${map.problems.length} problems for this ICP`);
    io.onEvent?.('scout_stage_finished', {
      stage: 'think',
      duration_ms: Math.max(0, deps.now() - thinkStart),
      problems_count: map.problems.length,
      excludes_count: map.excludes.length,
    });
  }
  io.check();
  const lines = buildSearchPlan(map, cfg.maxSearches);
  if (!lines.length) throw new Error('No problems are switched on, so there is nothing to search. Turn some on in the Scout tab.');

  const c: Ctx = {
    io, st: { ...st, searches: { done: 0, total: lines.length } }, deps, cfg, map, product,
    fetch: politeFetch(deps, input.gapMs), saved: [], byId: new Map(), capped: 0,
  };
  await io.progress(c.st);

  const pool = await harvest(c, lines);
  io.log('info', `Scout: ${lines.length} searches gave ${pool.length} people worth reading`);
  await gradeAndSave(c, pool, Math.min(320, Math.max(40, cfg.maxProspects * 5)));
  if (cfg.mineComments) await mine(c, [...c.saved]);
  if (cfg.expand) await expand(c, [...c.saved]);

  let written = 0;
  if (cfg.writeMessages) {
    const writeStart = deps.now();
    await upd(c, { phase: 'writing comments and messages' });
    const todo = c.saved.filter((l) => l.grade === 'good' || l.grade === 'maybe').sort((a, b) => b.fit - a.fit).slice(0, WRITE_MAX);
    // keep c.saved in step with what was saved, so the returned leads include their messages
    const saveLead = async (l: Lead) => {
      await io.saveLead(l);
      const at = c.saved.findIndex((x) => x.username === l.username);
      if (at >= 0) c.saved[at] = l;
    };
    written = await writeDrafts({ check: io.check, log: io.log, saveLead }, deps, product, map, todo, () => upd(c, { written: c.st.written + 1 }));
    io.onEvent?.('scout_stage_finished', {
      stage: 'write',
      duration_ms: Math.max(0, deps.now() - writeStart),
      leads_count: todo.length,
      written_count: written,
    });
  }

  const f = c.st.found;
  const notes: string[] = [];
  if (c.capped) notes.push(`${c.capped} search${c.capped === 1 ? '' : 'es'} hit Reddit's 100-result cap, so there are more posts out there`);
  if (f.good + f.maybe < 5) notes.push('Very few real fits. Reddit may be the wrong channel for this ICP, or the ICP needs different words: edit the problems and run again');
  const done: ScoutState = { ...c.st, running: false, phase: 'idle', finishedAt: deps.now(), note: notes.join('. ') || undefined };
  await io.progress(done);
  io.log('ok', `Scout done: ${f.good} good, ${f.maybe} maybe, ${f.long} long shots; ${written} messages written`);
  return { map, leads: c.saved, state: done };
}
