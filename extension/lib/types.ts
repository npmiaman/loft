export type Model = 'deepseek-flash' | 'deepseek-v4-pro';

export interface Settings {
  deepseekKey: string;
  model: Model;
  myUsername: string; // excluded from lead finding
  // Governor
  dailyDmCap: number; // hard ceiling per day
  warmup: boolean; // ramp the cap up over the first days
  warmupStart: number; // epoch ms when warm-up began
  activeStart: number; // hour 0-23 (local)
  activeEnd: number; // hour 0-23 (local)
  minGapSec: number;
  maxGapSec: number;
  pace: number; // overall speed of on-page actions: 0.5 (slow) .. 2 (fast), 1 = normal
  // Brain
  minFit: number; // 0-100 threshold for a person to become a lead
  sessionMinutes: number;
  // Engagement
  upvotes: boolean;
  maxUpvotesPerSession: number;
  // DMs
  dmMode: 'template' | 'ai';
  aiGuidance: string; // extra instructions appended to the DM-writer prompt
  autoSchedule: boolean; // run sessions on a schedule inside active hours
  sessionsPerDay: number;
  // Reader brain
  readerComments: boolean; // draft a comment after reading a thread worth answering
  readerMaxComments: number; // comment drafts per session
  // Scout backend (finds leads without any Reddit login; empty = run the scout inside the browser, still logged out)
  scoutUrl: string;
  scoutToken: string;
  // Product analytics opt-in (PostHog in store mode, local desktop app in Loft mode)
  telemetry: boolean;
}

export interface Product {
  url: string;
  name: string;
  summary: string;
  offer: string;
  icp: string;
  personas: string[];
  painPhrases: string[];
  buyingSignals: string[];
  competitors: string[];
  subredditIdeas: string[];
  searchQueries: string[];
}

export type RulesRisk = 'low' | 'medium' | 'high';

export interface Subreddit {
  name: string; // without r/
  subscribers: number;
  postsPerDay: number;
  icpDensity: number; // 0-100, from LLM over a real sample of titles
  rulesRisk: RulesRisk;
  score: number; // 0-100 composite
  reason: string;
  enabled: boolean;
  lastVisited?: number;
}

export type LeadStatus =
  | 'queued' // found, no message yet
  | 'draft' // message written, waiting for approval
  | 'ready' // approved / will be sent when governor allows
  | 'sent'
  | 'replied'
  | 'skipped'
  | 'failed';

export interface Lead {
  username: string;
  subreddit: string;
  postUrl: string;
  postTitle: string;
  snippet: string; // what they wrote that made them a fit
  fit: number;
  intent: string;
  reason: string;
  status: LeadStatus;
  message?: string;
  error?: string;
  source: 'browse' | 'page' | 'csv' | 'scout';
  createdAt: number;
  sentAt?: number;
  // set by the scout (see lib/scout)
  signal?: Signal;
  grade?: Grade;
  problem?: string; // the problem (from the problem map) this person has
  specifics?: string[]; // concrete things they wrote (names, numbers, places): what makes a message read as human
  postedAt?: number; // when the post/comment was written (epoch ms)
  comment?: string; // a public reply drafted for their post (the extension turns it into a comment draft)
}

export interface Template {
  id: string;
  name: string;
  body: string;
}

export interface Opportunity {
  id: string; // post permalink
  postUrl: string;
  title: string;
  subreddit: string;
  author: string;
  draft: string;
  why: string;
  status: 'pending' | 'posted' | 'skipped' | 'failed';
  createdAt: number;
  read?: string; // what the reader brain understood about the thread before writing (shown under the draft)
}

export interface PostIdea {
  id: string;
  subreddit: string;
  title: string;
  body: string;
  angle: string;
  problemId?: string; // the problem this post is about
}

export interface Stats {
  scanned: number;
  leads: number;
  upvotes: number;
  dms: number;
  errors: number;
}

export interface AgentState {
  running: boolean;
  mode: RunMode;
  phase: string;
  subreddit: string;
  startedAt: number;
  stats: Stats;
  lastError?: string; // why the last session ended early, shown on the run card
}

export type RunMode = 'full' | 'find' | 'dm' | 'warmup' | 'read';

export interface LogLine {
  t: number;
  level: 'info' | 'warn' | 'error' | 'ok';
  msg: string;
}

export interface Daily {
  date: string;
  count: number;
  sessions: number;
  nextDmAt: number;
  pausedUntil: number;
  pauseReason?: string; // why DMs were paused (rate limit, captcha, repeated failures)
}

// ---- content-script protocol ----
export interface PostData {
  id: string;
  title: string;
  author: string;
  subreddit: string;
  permalink: string;
  score: number;
  comments: number;
  body: string;
  created?: number; // epoch ms when the post was made, when the page says
}

export interface CommentData {
  id: string;
  author: string;
  permalink: string;
  depth: number;
  score: number;
  text: string;
}

export interface DmResult {
  ok: boolean;
  code?:
    | 'no-chat-button'
    | 'no-composer'
    | 'send-failed'
    | 'rate-limit'
    | 'blocked'
    | 'captcha'
    | 'unknown';
  error?: string;
}

// ---- SOP-driven warm-up ----
/** Everything Pigeon can actually do on Reddit. The SOP compiler may only schedule these; anything else becomes a manual step. */
export type WarmupAction = 'browse' | 'upvote' | 'comment' | 'post' | 'join' | 'dm';

/** Per-day ceilings for one phase. browse is minutes of reading; the rest are counts. */
export interface WarmupQuota {
  browse: number;
  upvote: number;
  comment: number;
  post: number;
  join: number;
  dm: number;
}

export interface WarmupPhase {
  name: string;
  fromDay: number; // account day, 1-based, inclusive
  toDay: number; // inclusive
  goal: string;
  quota: WarmupQuota;
  minKarma?: number; // stay in the earlier phase until the account has this much karma
  notes: string;
}

/** Subreddit-specific behaviour straight from the SOP (e.g. "only read r/SaaS until day 5, then comment"). */
export interface WarmupSub {
  name: string;
  fromDay: number;
  actions: WarmupAction[]; // what may be done there (always intersected with the phase quota)
  notes: string;
}

export interface WarmupPlan {
  name: string;
  summary: string;
  phases: WarmupPhase[];
  subreddits: WarmupSub[];
  voice: string; // how comments/posts should read
  rules: string[]; // hard rules for everything written
  avoid: string[];
  sessionsPerDay: number;
  manualSteps: string[]; // SOP steps Pigeon can't do itself
  assumptions: string[]; // things the compiler had to guess: shown so the user can fix them
  warnings: string[]; // e.g. quotas lowered to Pigeon's safety ceiling
  builtAt: number;
}

export interface SopDoc {
  id: string;
  name: string;
  via: string; // how the text was read: text, pdf, pdf-ocr, image-ocr, docx, ...
  chars: number;
  text: string;
  addedAt: number;
  note?: string; // e.g. "pages 13-40 skipped"
}

export interface WarmupState {
  enabled: boolean; // scheduled sessions run the warm-up while the plan is in progress
  startedAt: number; // epoch ms of account day 1
  docs: SopDoc[];
  plan: WarmupPlan | null;
  approval: 'review' | 'auto'; // review: drafted comments/posts wait for a click
}

export type WarmupCounts = WarmupQuota;

export interface WarmupDaily {
  date: string;
  done: WarmupCounts;
  targets: WarmupCounts; // today's randomised goal (60-100% of the ceiling), fixed for the day
  phase: string;
  karma: number | null; // account karma when the day started; null = couldn't be read
}

export interface WarmupItem {
  id: string;
  kind: 'comment' | 'post';
  subreddit: string;
  postUrl?: string; // comment: the thread to reply in
  postTitle?: string;
  title?: string; // post: its title
  body: string;
  why: string;
  status: 'pending' | 'posted' | 'skipped' | 'failed';
  error?: string;
  createdAt: number;
}

// ---- Reader brain: reading a thread before replying
export interface ReadMeta {
  seconds: number; // time actually spent on the thread
  commentsSeen: number;
  commentsTotal: number; // what the post header says
  words: number; // words of post + comments that were on screen
  locked: boolean;
  archived: boolean;
  removed: boolean;
  mine: boolean; // the user's own account already commented here
  ageHours?: number; // age of the post when known
}

export interface ThreadRead {
  gist: string; // what the thread is about, one sentence
  need: string; // what the poster actually wants (not what they typed)
  answered: string[]; // points the existing comments already cover
  gaps: string[]; // what nobody has said yet
  norms: string; // tone and length this thread tolerates
  worthReplying: boolean;
  angle: string; // the one thing our reply should do
  risk: string; // why NOT to reply (promo-hostile, crisis, locked-in argument), '' if none
}

export interface ReadRecord {
  id: string; // post permalink
  at: number;
  subreddit: string;
  title: string;
  seconds: number;
  commentsSeen: number;
  outcome: 'drafted' | 'skipped' | 'read-only';
  why: string;
}

// ---- Scout: the headless lead finder (no cursor, no tab: it only asks Reddit's JSON and the model)
export type Signal = 'stated' | 'situation' | 'comment';
export type Grade = 'good' | 'maybe' | 'long';

export interface Problem {
  id: string;
  statement: string; // the problem, one plain sentence
  who: string; // who has it
  severity: number; // 1-5, how much it hurts
  theirWords: string[]; // how a sufferer would TITLE a post
  situations: string[]; // what people post while in the situation without naming the pain
  names: string[]; // competitors, tools, platforms, places
  subs: string[]; // where they would post
  enabled: boolean;
}

export interface ProblemMap {
  icp: string; // the ICP this was built from
  reasoning: string; // the model's own notes on who these people are and what goes wrong
  problems: Problem[];
  excludes: string[]; // patterns that look like a fit but are not (vendors, advice posts, slang)
  builtAt: number;
}

export interface ScoutConfig {
  icp: string; // empty = use the product's ICP
  days: number; // only posts from the last N days
  maxSearches: number;
  maxProspects: number; // stop once this many graded leads were saved
  mineComments: boolean; // read the best threads and take commenters who show the situation
  expand: boolean; // find more people like the best ones
  writeMessages: boolean; // write comment + DM drafts for good/maybe leads
}

export interface ScoutState {
  running: boolean;
  phase: string;
  startedAt: number;
  finishedAt: number;
  searches: { done: number; total: number };
  candidates: number; // posts that survived the cheap filter
  read: number; // candidates the model graded
  found: { good: number; maybe: number; long: number };
  written: number;
  error?: string;
  note?: string; // e.g. "3 searches hit the 100 cap"
  jobId?: string; // set while the backend is running this scout
  where?: 'backend' | 'browser';
}
