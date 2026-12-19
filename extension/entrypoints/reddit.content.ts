import { defineContentScript } from 'wxt/utils/define-content-script';
import { isOpen as isFloatOpen, restoreFloat, toggleFloat } from '../lib/page/float';
import type { CommentData, DmResult, PostData, ReadMeta } from '../lib/types';
import { GhostCursor } from '../lib/page/cursor';
import { deepQueryAll, editorText, findClickables, inViewport, isVisible, pageText, typeInto, typoLog } from '../lib/page/dom';
import { AbortError, clamp, hasNative, lognormal, native, pick, rand, setAborted, sleep, smoothScrollBy, waitFor } from '../lib/page/human';
import { persona, t, userPace } from '../lib/page/persona';
import { isHuman, readComments, readPosts } from '../lib/page/reader';
import { confirmOrDismiss, dismissPopups } from '../lib/page/popups';

const cursor = new GhostCursor();

// dwell time on a title/snippet: depends on its length, this session's patience, and plain randomness
const readTime = (text: string) => clamp(t(text.length * lognormal(28, 0.4) * persona.patience, 0.45), 500, 9000);
const pathOf = (u: string) => u.replace(/^https?:\/\/[^/]+/, '').toLowerCase().replace(/\/$/, '');

// ------------------------------------------------------------------ browse a feed / listing
async function browse(maxPosts: number, seconds: number): Promise<PostData[]> {
  const seen = new Map<string, PostData>();
  const end = Date.now() + seconds * 1000;
  let stale = 0;
  while (Date.now() < end && seen.size < maxPosts && stale < 4) {
    await dismissPopups(cursor); // Reddit pops things up mid-scroll (Reddit Pro, notifications): close them like a person
    const before = seen.size;
    for (const p of readPosts()) if (isHuman(p.author)) seen.set(p.id, p);
    stale = seen.size === before ? stale + 1 : 0;

    const visible = (deepQueryAll('shreddit-post') as HTMLElement[]).filter(inViewport);
    if (visible.length && Math.random() < 0.75) {
      const el = pick(visible);
      const title = el.getAttribute('post-title') ?? '';
      await cursor.hover(el);
      await cursor.linger(readTime(title));
    } else if (Math.random() < 0.4) {
      await cursor.fidget();
    }
    if (Math.random() < 0.07) await cursor.idleClick();
    await smoothScrollBy(lognormal(520, 0.38) * (Math.random() < 0.08 ? -0.5 : 1));
    await sleep(t(Math.random() < 0.12 ? 2600 : 850, 0.6)); // now and then stop and actually read
  }
  for (const p of readPosts()) if (isHuman(p.author)) seen.set(p.id, p);
  return [...seen.values()];
}

// ------------------------------------------------------------------ read an opened post + comments
const LOCKED = /this thread is locked|comments? (are|is) locked|new comments cannot be posted|archived post|thread has been archived/i;
const REMOVED = /^\[(removed|deleted)\]$|removed by (the )?moderators|sorry, this post was (removed|deleted)/i;
const wordCount = (s: string) => (s.trim() ? s.trim().split(/\s+/).length : 0);

/**
 * Read an opened thread. Default (skim): four scroll passes, as before. Deep: reading time follows how much text is actually on screen
 * (people read ~200-260 wpm and skim comments), more passes for bigger threads, the odd scroll back up to re-read, and a report of what
 * was really read so the brain can refuse to reply to something it only glanced at.
 */
async function readPost(opts: { deep?: boolean; me?: string } = {}): Promise<{ post: PostData | null; comments: CommentData[]; meta: ReadMeta }> {
  const started = Date.now();
  await waitFor(() => readPosts()[0], 8000);
  const post = readPosts()[0] ?? null;
  await sleep(readTime(((post?.title ?? '') + (post?.body ?? '')).slice(0, opts.deep ? 1200 : 400)));
  const comments = new Map<string, CommentData>();
  const maxDepth = opts.deep ? 3 : 2;
  const collect = () => { for (const c of readComments()) if (isHuman(c.author) && c.depth <= maxDepth) comments.set(c.id, c); };
  const total = post?.comments ?? 0;
  const maxPasses = opts.deep ? clamp(Math.ceil(total / 6), 4, 14) : 4;
  const wordsNow = () => wordCount(`${post?.title ?? ''} ${post?.body ?? ''}`) + [...comments.values()].reduce((n, c) => n + wordCount(c.text), 0);
  // skim speed: ~230 wpm for the post, comments skimmed at about half the effort
  const needMs = () => clamp(t((wordCount(`${post?.title ?? ''} ${post?.body ?? ''}`) / 230 + [...comments.values()].reduce((n, c) => n + wordCount(c.text), 0) / 420) * 60_000, 0.25) * persona.patience, 7000, 130_000);

  for (let pass = 0; pass < maxPasses; pass++) {
    await dismissPopups(cursor);
    collect();
    const els = (deepQueryAll('shreddit-comment') as HTMLElement[]).filter(inViewport);
    if (els.length) {
      const target = pick(els);
      await cursor.hover(target);
      await cursor.linger(readTime((target.textContent ?? '').slice(0, 300)));
    }
    if (Math.random() < 0.05) await cursor.idleClick();
    // now and then go back up to re-read something, like a person checking what a reply was replying to
    await smoothScrollBy(opts.deep && pass > 1 && Math.random() < 0.12 ? -lognormal(420, 0.35) : lognormal(560, 0.38));
    await sleep(t(900, 0.55));
    // deep: keep going past the minimum passes until enough time has gone into the text that is there, and most of the thread was seen
    if (opts.deep && pass + 1 >= 4 && Date.now() - started >= needMs() && comments.size >= Math.min(total, 12)) break;
  }
  collect();
  const body = post?.body ?? '';
  const page = pageText();
  const meta: ReadMeta = {
    seconds: Math.round((Date.now() - started) / 1000),
    commentsSeen: comments.size,
    commentsTotal: total,
    words: wordsNow(),
    locked: LOCKED.test(page),
    archived: /archived post|thread has been archived/i.test(page),
    removed: REMOVED.test(body.trim()) || REMOVED.test(post?.title ?? ''),
    mine: !!opts.me && [...comments.values()].some((c) => c.author.toLowerCase() === opts.me!.toLowerCase()),
    ageHours: post?.created ? Math.max(0, (Date.now() - post.created) / 3_600_000) : undefined,
  };
  return { post, comments: [...comments.values()].slice(0, opts.deep ? 60 : 40), meta };
}

// ------------------------------------------------------------------ click a link (navigates asynchronously)
function findLink(hrefIncludes: string): HTMLAnchorElement | null {
  const needle = hrefIncludes.toLowerCase();
  const links = deepQueryAll('a[href]') as HTMLAnchorElement[];
  const hits = links.filter((a) => pathOf(a.getAttribute('href') ?? '').includes(needle) && a.getClientRects().length > 0);
  return hits.find(isVisible) ?? hits[0] ?? null;
}

function clickLinkAsync(hrefIncludes: string): { ok: boolean } {
  const a = findLink(hrefIncludes);
  if (!a) return { ok: false };
  // The click destroys this page, so answer first and click in the background.
  setTimeout(() => cursor.click(a).catch(() => {}), 0);
  return { ok: true };
}

// ------------------------------------------------------------------ getting around like a person (founder: "it just teleports")
// To another community: a link to it already on screen (the left nav's communities, a mention), or the search bar: click it, take off the
// "r/<this sub>" filter chip, type the name, pick the community from the suggestions (or press Enter and pick it from the results).
// Back from a post: Reddit's own back arrow. Python falls back to the browser's back button, and only then to the address.
const deepActive = (): Element | null => {
  let a: Element | null = document.activeElement;
  while (a?.shadowRoot?.activeElement) a = a.shadowRoot.activeElement;
  return a;
};
const isField = (el: Element | null): el is HTMLInputElement | HTMLTextAreaElement =>
  !!el && (el instanceof HTMLTextAreaElement || (el instanceof HTMLInputElement && /^(text|search)?$/i.test(el.type || '')));
const SEARCH_FIELD = 'faceplate-search-input textarea, faceplate-search-input input[name="q"], reddit-search-large textarea, input[name="q"], [role="search"] input, [role="search"] textarea';
const SEARCH_HOST = 'faceplate-search-input, reddit-search-large, [role="search"]';
const SCOPE_CHIP = 'rpl-input-chip, [aria-label^="Remove r/" i]';

/** Links that go to exactly r/<name> (not a post inside it), visible ones first. */
function subLinks(name: string, below = -Infinity): HTMLAnchorElement[] {
  const want = `/r/${name.toLowerCase()}`;
  return (deepQueryAll('a[href]') as HTMLAnchorElement[])
    .filter((a) => pathOf(a.getAttribute('href') ?? '') === want && a.getClientRects().length > 0 && a.getBoundingClientRect().top > below)
    .sort((x, y) => Number(isVisible(y) && inViewport(y)) - Number(isVisible(x) && inViewport(x)));
}

/** A real key press that leaves the page (Enter in the search bar): queued after the command has answered, since the page it was asked
 *  on is gone once the key lands. The bridge carries it out while it waits for the next page. */
const pressAfterAnswer = (key: string) => setTimeout(() => { native({ t: 'key', key, hold: 80 }).catch(() => {}); }, 0);

/** Click into the search bar. keepScope=false takes off the "r/<this sub>" chip first (search all of Reddit). Returns the field. */
async function focusSearch(keepScope: boolean): Promise<HTMLInputElement | HTMLTextAreaElement | null> {
  const field0 = (deepQueryAll(SEARCH_FIELD) as HTMLElement[]).find(isVisible);
  const host = field0 ?? (deepQueryAll(SEARCH_HOST) as HTMLElement[]).find(isVisible);
  if (!host) return null;
  await cursor.click(host);
  await sleep(t(450, 0.4));
  const chip = keepScope ? null : (deepQueryAll(SCOPE_CHIP) as HTMLElement[]).find(isVisible);
  if (chip) { // searching "in r/<this sub>": take the filter off first, like a person would
    await cursor.click(chip);
    await sleep(t(350, 0.4));
  }
  let field = deepActive();
  if (!isField(field)) {
    const f = (deepQueryAll(SEARCH_FIELD) as HTMLElement[]).find(isVisible) ?? (deepQueryAll(SEARCH_FIELD) as HTMLElement[])[0];
    if (f) { await cursor.click(f).catch(() => f.focus()); field = deepActive(); }
    if (!isField(field)) field = f ?? null;
  }
  if (!isField(field)) return null;
  if (field.value) { // something already typed there: clear it the way a person does
    field.focus();
    for (let i = field.value.length; i > 0 && field.value; i--) {
      if (!(hasNative() && (await native({ t: 'key', key: 'Backspace', hold: 60 })))) { field.value = ''; break; }
    }
  }
  return field;
}

/** Search Reddit for a topic through the search bar (here = only this community), then Enter: the results page loads. */
async function searchFor(q: string, here: boolean): Promise<{ ok: boolean }> {
  if (!hasNative()) return { ok: false }; // Enter must be a real key press
  const field = await focusSearch(here);
  if (!field) return { ok: false };
  await typeInto(field, q, 'field');
  await sleep(t(500, 0.5));
  pressAfterAnswer('Enter'); // Enter loads the results page: answer first
  return { ok: true };
}

/** The posts listed on a search results page (or any listing): id, link, title, community. */
function searchResults(): { ok: boolean; posts: { id: string; permalink: string; title: string; subreddit: string }[] } {
  const seen = new Map<string, { id: string; permalink: string; title: string; subreddit: string }>();
  for (const a of deepQueryAll('a[href*="/comments/"]') as HTMLAnchorElement[]) {
    const m = pathOf(a.getAttribute('href') ?? '').match(/^\/r\/([^/]+)\/comments\/([a-z0-9]+)/);
    if (!m || a.getClientRects().length === 0) continue;
    const [, sub = '', id = ''] = m;
    const title = (a.innerText || a.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    const cur = seen.get(id);
    if (!cur || title.length > cur.title.length) seen.set(id, { id, permalink: `/r/${sub}/comments/${id}/`, title, subreddit: sub });
  }
  return { ok: true, posts: [...seen.values()].filter((p) => p.title.length >= 8).slice(0, 25) };
}

async function openSub(name: string, prefer: 'link' | 'search' | 'results' = 'search'): Promise<{ ok: boolean; how?: string }> {
  const go = (a: Element, how: string) => { setTimeout(() => cursor.click(a).catch(() => {}), 0); return { ok: true, how }; }; // answer first: the click leaves the page
  if (prefer !== 'search') {
    const onScreen = subLinks(name).find((a) => isVisible(a) && (prefer === 'results' || inViewport(a)));
    if (onScreen) return go(onScreen, prefer === 'results' ? 'results' : 'link');
    if (prefer === 'results') return { ok: false };
  }
  const field = await focusSearch(false);
  if (!field) return { ok: false, how: 'no search bar' };
  await typeInto(field, name, 'field');
  const top = field.getBoundingClientRect().bottom - 4;
  const hit = await waitFor(() => subLinks(name, top).find((a) => isVisible(a) && inViewport(a)), Math.round(t(3500, 0.2)));
  if (hit) {
    await cursor.linger(t(500, 0.5)); // reads the suggestions
    return go(hit, 'search');
  }
  if (!hasNative()) return { ok: false, how: 'no suggestion' };
  await sleep(t(300, 0.4));
  pressAfterAnswer('Enter'); // no suggestion: search (answer first: it loads the results page), then pick it from the results
  return { ok: true, how: 'enter' };
}

/** Change how the feed is sorted (Best/Hot/New/Top/Rising) the way a person does: open the "Sort by" menu, pick one. */
async function sortFeed(sort: string): Promise<{ ok: boolean; already?: boolean }> {
  const want = sort.toLowerCase();
  const btn = (deepQueryAll('button[aria-label^="Sort by" i], shreddit-sort-dropdown button[aria-haspopup]') as HTMLElement[]).find((b) => isVisible(b));
  if (!btn) return { ok: false };
  if (new RegExp(`:\\s*${want}\\b`, 'i').test(btn.getAttribute('aria-label') ?? '') || (btn.innerText || '').trim().toLowerCase() === want)
    return { ok: true, already: true };
  await cursor.click(btn);
  const item = await waitFor(() => (deepQueryAll('shreddit-sort-dropdown a[href], [role="menu"] a[href], li a[href]') as HTMLAnchorElement[])
    .find((a) => isVisible(a) && pathOf(a.getAttribute('href') ?? '').endsWith(`/${want}`)), 3000);
  if (!item) return { ok: false };
  await cursor.linger(t(400, 0.5));
  setTimeout(() => cursor.click(item).catch(() => {}), 0); // answer first: picking it loads the sorted feed
  return { ok: true };
}

function goBack(): { ok: boolean } {
  const b = (deepQueryAll('pdp-back-button button, pdp-back-button, button[aria-label="Back" i], a[aria-label="Back" i]') as HTMLElement[])
    .find((el) => isVisible(el) && inViewport(el));
  if (!b) return { ok: false };
  setTimeout(() => cursor.click(b).catch(() => {}), 0);
  return { ok: true };
}

// ------------------------------------------------------------------ upvote
async function upvote(scope: 'post' | 'comment', permalink?: string): Promise<{ ok: boolean; already?: boolean }> {
  const host =
    scope === 'post'
      ? (deepQueryAll('shreddit-post') as HTMLElement[]).find((el) => !permalink || pathOf(el.getAttribute('permalink') ?? '') === pathOf(permalink))
      : (deepQueryAll('shreddit-comment') as HTMLElement[]).find((el) => pathOf(el.getAttribute('permalink') ?? '') === pathOf(permalink ?? ''));
  if (!host) return { ok: false };
  const btn =
    deepQueryAll('button[upvote], [aria-label="Upvote"], button[aria-label*="pvote" i]', host).find(isVisible) as HTMLElement | undefined;
  if (!btn) return { ok: false };
  if (btn.getAttribute('aria-pressed') === 'true') return { ok: true, already: true };
  await cursor.click(btn);
  await sleep(t(550, 0.5));
  return { ok: true };
}

// ------------------------------------------------------------------ join a subreddit
async function join(): Promise<{ ok: boolean; already?: boolean }> {
  const state = await waitFor(() => findClickables(/^(join|joined)$/i, '')[0], 7000);
  if (!state) return { ok: false };
  if (/^joined$/i.test((state.innerText || '').trim()) || /^joined\b/i.test(state.getAttribute('aria-label') ?? '')) return { ok: true, already: true };
  await cursor.linger(t(900, 0.5));
  await cursor.click(state);
  // Some communities ask first (their rules, "Join r/x?"), and Reddit may pop something else up: confirm ours, close the rest
  const asked = await confirmOrDismiss(cursor);
  const joined = await waitFor(() => findClickables(/^joined$/i, '')[0], 4000);
  return joined ? { ok: true, ...(asked === 'confirmed' ? { confirmed: true } : {}) } : { ok: false };
}

// ------------------------------------------------------------------ DM
const RATE = /(you'?re|you are) doing that too much|rate.?limit|try again (later|in)|too many (messages|requests)/i;
const BLOCK = /(can'?t|cannot|unable to) (send|message|chat)|isn'?t accepting|has blocked you|not accepting (messages|chats)|only (accepts|allows)/i;
const CAPTCHA = /captcha|verify (that )?you'?re (a )?human/i;

function classifyPage(before: string): DmResult | null {
  const now = pageText();
  // Compare match COUNTS, not presence: a username/bio that already contains "rate limit" must not mask a real banner.
  const count = (re: RegExp, s: string) => (s.match(new RegExp(re.source, 'gi')) ?? []).length;
  const fresh = (re: RegExp) => count(re, now) > count(re, before);
  if (fresh(CAPTCHA)) return { ok: false, code: 'captcha', error: 'Captcha shown' };
  if (fresh(RATE)) return { ok: false, code: 'rate-limit', error: 'Reddit is rate limiting messages' };
  if (fresh(BLOCK)) return { ok: false, code: 'blocked', error: 'User cannot be messaged' };
  return null;
}

function findComposer(): HTMLElement | null {
  const cands = (deepQueryAll('textarea, [contenteditable="true"], [role="textbox"]') as HTMLElement[]).filter(isVisible);
  const hint = /message|chat|type a|write a/i;
  return (
    cands.find((el) => hint.test(`${el.getAttribute('placeholder') ?? ''} ${el.getAttribute('aria-label') ?? ''} ${el.getAttribute('data-placeholder') ?? ''}`)) ??
    cands[cands.length - 1] ??
    null
  );
}

async function sendViaComposer(text: string, before: string): Promise<DmResult> {
  const composer = await waitFor(findComposer, 12000, 400);
  if (!composer) return { ok: false, code: 'no-composer', error: 'Chat composer did not appear' };
  await cursor.click(composer);
  await sleep(t(550, 0.5));
  await typeInto(composer, text, 'dm');
  // read it back before sending: longer for longer messages, sometimes a second look
  await sleep(clamp(t(800 + text.length * 14, 0.5), 600, 9000));
  if (Math.random() < 0.18) await sleep(t(1400, 0.6));

  const send = findClickables(/^send( message)?$/i, '')[0];
  if (send) {
    await cursor.click(send);
  } else {
    for (const type of ['keydown', 'keypress', 'keyup']) {
      composer.dispatchEvent(new KeyboardEvent(type, { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, composed: true }));
    }
  }

  const cleared = await waitFor(() => !composer.isConnected || editorText(composer).trim() === '', 7000, 300);
  await sleep(600);
  const bad = classifyPage(before);
  if (bad) return bad;
  if (!cleared) return { ok: false, code: 'send-failed', error: 'Message was typed but did not send' };
  return { ok: true };
}

async function dm(text: string): Promise<DmResult> {
  const before = pageText();
  const captcha = classifyPage(before);
  if (captcha) return captcha;

  // Legacy compose page (/message/compose?to=user)
  if (location.pathname.startsWith('/message/compose')) {
    const subject = document.querySelector('input[name="subject"]') as HTMLInputElement | null;
    const body = document.querySelector('textarea[name="text"], textarea[name="message"]') as HTMLTextAreaElement | null;
    if (!subject || !body) return { ok: false, code: 'no-composer', error: 'Compose form not found' };
    await cursor.click(subject);
    await typeInto(subject, text.split(/\s+/).slice(0, 5).join(' '), 'field');
    await cursor.click(body);
    await typeInto(body, text, 'dm');
    const submit = findClickables(/^send$/i, '')[0] ?? (document.querySelector('button[type="submit"]') as HTMLElement | null);
    if (!submit) return { ok: false, code: 'send-failed', error: 'Send button not found' };
    await cursor.click(submit);
    await sleep(t(2500, 0.3));
    const bad = classifyPage(before);
    if (bad) return bad;
    return /message (has been )?(sent|delivered)|your message/i.test(pageText()) ? { ok: true } : { ok: false, code: 'send-failed', error: 'No delivery confirmation' };
  }

  const opened = await openChatFromProfile();
  if (!opened.ok) return opened;
  return sendViaComposer(text, before);
}

/** On someone's profile page: look around like a person, then press Chat. Shared by sending a DM and by reading a conversation. */
async function openChatFromProfile(): Promise<DmResult> {
  if (/page not found|this account has been suspended|nobody on reddit goes by that name/i.test(pageText())) {
    return { ok: false, code: 'blocked', error: 'Profile unavailable' };
  }
  await cursor.linger(t(2200, 0.5)); // look at the profile first
  if (Math.random() < 0.1) await cursor.idleClick();
  if (Math.random() < 0.7) await smoothScrollBy(lognormal(150, 0.5));
  await sleep(t(700, 0.5));
  const btn = await waitFor(
    () => findClickables(/^(start chat|chat|message|send message)$/i)[0] ?? findClickables(/\b(start (a )?chat|send (a )?message)\b/i)[0],
    7000,
  );
  if (!btn) return { ok: false, code: 'no-chat-button', error: 'No chat/message button on profile' };
  await cursor.click(btn);
  await sleep(t(1300, 0.45));
  return { ok: true };
}

// ------------------------------------------------------------------ read a whole conversation
type ChatMessage = { who: 'us' | 'them'; text: string; time?: string };

/** The scrollable message list of an open chat: the biggest visible scroller that doesn't contain the composer. */
function messagePane(composer: HTMLElement): HTMLElement {
  const scrollers = (deepQueryAll('*') as HTMLElement[]).filter((el) => {
    if (el.contains(composer) || !isVisible(el) || el.clientHeight < 120) return false;
    return /(auto|scroll)/.test(getComputedStyle(el).overflowY) && el.scrollHeight > el.clientHeight + 20;
  });
  scrollers.sort((a, b) => b.clientHeight * b.clientWidth - a.clientHeight * a.clientWidth);
  return scrollers[0] ?? document.body;
}

/** The messages in an open chat's pane, oldest first, plus the pane's plain text. Reads only: never scrolls or clicks (so `doctor` can use it too). */
function parseChat(pane: HTMLElement): { messages: ChatMessage[]; transcript: string } {
  const norm = (s: string) => s.replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
  let all = (deepQueryAll('[data-testid*="message" i], [class*="message" i], [role="article"], [role="listitem"], li', pane) as HTMLElement[])
    .filter((el) => norm(el.innerText || '').length > 0);
  if (!all.length) { // markup we don't recognise: take the list's own children (one level down if it is wrapped) as the messages
    let list: HTMLElement = pane;
    while (list.children.length === 1 && list.firstElementChild instanceof HTMLElement) list = list.firstElementChild;
    all = (Array.from(list.children) as HTMLElement[]).filter((el) => norm(el.innerText || '').length > 0);
  }
  const leaves = all.filter((el) => !all.some((o) => o !== el && el.contains(o))); // innermost only, so a message isn't read twice
  const mid = pane.getBoundingClientRect().left + pane.clientWidth / 2;
  const mine = (el: HTMLElement) => {
    const hint = `${el.className} ${el.getAttribute('aria-label') ?? ''} ${el.closest('[class*="own" i], [class*="self" i], [class*="mine" i], [class*="outgoing" i]')?.className ?? ''}`;
    if (/\b(own|self|mine|outgoing|sent-by-me)\b/i.test(hint) || /^you\s*[:·]/i.test(norm(el.innerText))) return true;
    const r = el.getBoundingClientRect();
    return r.left + r.width / 2 > mid + pane.clientWidth * 0.12; // our bubbles sit on the right
  };
  const messages: ChatMessage[] = leaves.map((el): ChatMessage => ({
    who: mine(el) ? 'us' : 'them',
    text: norm((el.innerText || '').replace(/^you\s*[:·]\s*/i, '')).slice(0, 3000),
    time: el.querySelector('time')?.getAttribute('datetime') ?? el.getAttribute('title') ?? undefined,
  })).filter((m) => m.text);
  return { messages, transcript: norm(pane.innerText || '').slice(0, 20000) };
}

/** Read everything said in the open chat, oldest first: scroll to the top so older history loads, then read. `transcript` is the
 *  pane's plain text, always returned, so the reader can follow the conversation even if the markup defeats the per-message parse. */
async function readChat(maxScrolls = 14): Promise<{ ok: boolean; code?: string; error?: string; messages?: ChatMessage[]; transcript?: string }> {
  const composer = await waitFor(findComposer, 12000, 400);
  if (!composer) return { ok: false, code: 'no-composer', error: 'The chat did not open' };
  const pane = messagePane(composer);
  for (let i = 0; i < maxScrolls; i++) { // older messages load as you reach the top
    const h = pane.scrollHeight;
    pane.scrollTop = 0;
    await sleep(t(900, 0.3));
    if (pane.scrollHeight === h) break;
  }
  return { ok: true, ...parseChat(pane) };
}

// ------------------------------------------------------------------ comment
async function postComment(text: string): Promise<{ ok: boolean; error?: string }> {
  const before = pageText();
  const trigger = await waitFor(
    () =>
      (deepQueryAll('faceplate-textarea-input, [placeholder*="conversation" i], comment-composer-host, [data-test-id="comment-composer"]') as HTMLElement[]).find(isVisible),
    8000,
  );
  if (!trigger) return { ok: false, error: 'Comment box not found (is the post locked?)' };
  await sleep(t(1800, 0.5)); // re-read the post before replying
  await cursor.click(trigger);
  await sleep(t(900, 0.45));
  const editor = await waitFor(
    () => (deepQueryAll('[contenteditable="true"], textarea') as HTMLElement[]).filter(isVisible).pop(),
    5000,
  );
  if (!editor) return { ok: false, error: 'Comment editor did not open' };
  await typeInto(editor, text, 'comment');
  await sleep(clamp(t(1500 + text.length * 20, 0.5), 900, 14000)); // proofread
  const submit = findClickables(/^comment$/i, '').pop();
  if (!submit) return { ok: false, error: 'Comment button not found' };
  await cursor.click(submit);
  const cleared = await waitFor(() => !editor.isConnected || editorText(editor).trim() === '', 7000, 300);
  const bad = classifyPage(before);
  if (bad) return { ok: false, error: bad.error };
  return cleared ? { ok: true } : { ok: false, error: 'Comment did not post' };
}

// ------------------------------------------------------------------ reply to one specific comment
/** Answer a single comment (one that replied to us, or mentioned us): find it by its id, press ITS Reply button, type, send. */
async function replyToComment(commentId: string, text: string): Promise<{ ok: boolean; code?: string; error?: string }> {
  const before = pageText();
  const captcha = classifyPage(before);
  if (captcha) return { ok: false, code: captcha.code, error: captcha.error };
  const id = (commentId || '').replace(/^t1_/, '');
  const norm = (s: string | null | undefined) => (s ?? '').replace(/\s+/g, ' ').trim();
  const target = await waitFor(
    () => (deepQueryAll('shreddit-comment') as HTMLElement[]).find((c) =>
      norm(c.getAttribute('thingid')).replace(/^t1_/, '') === id || (c.getAttribute('permalink') ?? '').split('/').filter(Boolean).includes(id)),
    10000,
  );
  if (!target) return { ok: false, code: 'comment-not-found', error: 'That comment is not on the page (deleted, removed or collapsed)' };
  target.scrollIntoView({ block: 'center' });
  await sleep(t(1800, 0.5)); // read the comment before answering it
  const isReply = (el: HTMLElement) => /^reply$/i.test(norm(el.getAttribute('aria-label'))) || /^reply$/i.test(norm(el.innerText));
  const open = await waitFor(() => (deepQueryAll('button, [role="button"]', target) as HTMLElement[]).filter(isVisible).find(isReply), 6000);
  if (!open) return { ok: false, code: 'no-reply-button', error: 'No Reply button on that comment (is the thread locked?)' };
  await cursor.click(open);
  await sleep(t(900, 0.45));
  const editor = await waitFor(
    () => (deepQueryAll('[contenteditable="true"], textarea', target) as HTMLElement[]).filter(isVisible).pop()
      ?? (deepQueryAll('[contenteditable="true"], textarea') as HTMLElement[]).filter(isVisible).pop(),
    5000,
  );
  if (!editor) return { ok: false, code: 'no-composer', error: 'The reply box did not open' };
  await typeInto(editor, text, 'comment');
  await sleep(clamp(t(1500 + text.length * 20, 0.5), 900, 14000)); // proofread
  const submit = (deepQueryAll('button, [role="button"]', target) as HTMLElement[]).filter(isVisible)
    .filter((el) => /^(comment|reply)$/i.test(norm(el.getAttribute('aria-label'))) || /^(comment|reply)$/i.test(norm(el.innerText)))
    .filter((el) => el !== open).pop() ?? findClickables(/^comment$/i, '').pop();
  if (!submit) return { ok: false, code: 'send-failed', error: 'Reply button to send was not found' };
  await cursor.click(submit);
  const cleared = await waitFor(() => !editor.isConnected || editorText(editor).trim() === '', 7000, 300);
  const bad = classifyPage(before);
  if (bad) return { ok: false, code: bad.code, error: bad.error };
  return cleared ? { ok: true } : { ok: false, code: 'send-failed', error: 'Reply did not post' };
}

// ------------------------------------------------------------------ submit a text post
const SUBMIT_ERRORS = [
  /(this community|r\/\w+) requires? (a )?(post )?flair/i, /(add|select|choose) (a )?flair/i,
  /you'?re doing that too much|try again (later|in)|rate.?limit/i,
  /(not allowed|isn'?t allowed|can'?t|cannot|unable to) (post|submit)/i, /(banned|restricted|muted) (from|in)/i,
  /must be approved|requires? approval/i, /title.{0,20}(required|too (short|long)|must)/i,
  /(post|submission).{0,30}(removed|rejected)/i, /captcha|verify (that )?you'?re (a )?human/i,
];
const hintOf = (el: HTMLElement) =>
  `${el.getAttribute('placeholder') ?? ''} ${el.getAttribute('aria-label') ?? ''} ${el.getAttribute('name') ?? ''} ${el.getAttribute('data-placeholder') ?? ''}`;

/** What the page is complaining about (flair required, rate limit, ...), for when a submit didn't go through. */
function submitErrors(): string[] {
  const text = pageText();
  return [...new Set(SUBMIT_ERRORS.map((re) => text.match(re)?.[0]).filter((x): x is string => !!x))];
}

function findTitleField(): HTMLElement | null {
  const c = (deepQueryAll('textarea, input[type="text"], input:not([type]), [contenteditable="true"], [role="textbox"]') as HTMLElement[]).filter(isVisible);
  return c.find((el) => /title/i.test(hintOf(el))) ?? null;
}

function findBodyEditor(title: HTMLElement): HTMLElement | null {
  const c = (deepQueryAll('[contenteditable="true"], [role="textbox"], textarea') as HTMLElement[]).filter(isVisible).filter((el) => el !== title && !/title/i.test(hintOf(el)));
  return c.find((el) => /body|text|content|description|optional/i.test(hintOf(el))) ?? c[c.length - 1] ?? null;
}

/** Fill in and press "Post" on a subreddit's submit page. Success is the redirect to the new thread, which the caller watches. */
async function submitPost(title: string, body: string): Promise<{ ok: boolean; code?: string; error?: string; errors?: string[] }> {
  if (/captcha|verify (that )?you'?re (a )?human/i.test(pageText())) return { ok: false, code: 'captcha', error: 'Captcha shown' };
  const titleEl = await waitFor(findTitleField, 12000, 400);
  if (!titleEl) return { ok: false, code: 'no-title', error: 'Title field not found (is this a submit page, and is the subreddit open to you?)' };
  await sleep(t(900, 0.5));
  await cursor.click(titleEl);
  await sleep(t(500, 0.5));
  await typeInto(titleEl, title, 'field');
  await sleep(clamp(t(900 + title.length * 12, 0.5), 600, 6000));

  if (body.trim()) {
    const editor = await waitFor(() => findBodyEditor(titleEl), 6000, 300);
    if (!editor) return { ok: false, code: 'no-body', error: 'Body editor not found (does this subreddit allow text posts?)' };
    await cursor.click(editor);
    await sleep(t(600, 0.5));
    await typeInto(editor, body, 'comment');
    await sleep(clamp(t(2000 + body.length * 18, 0.5), 1200, 16000)); // proofread
  }

  const post = await waitFor(() => findClickables(/^post$/i, '').pop(), 6000, 300);
  if (!post) return { ok: false, code: 'no-post-button', error: 'Post button not found' };
  const disabled = () => (post as HTMLButtonElement).disabled || post.getAttribute('aria-disabled') === 'true';
  if (disabled()) await waitFor(() => !disabled(), 4000, 300); // some pages enable it a moment after typing
  if (disabled()) return { ok: false, code: 'disabled', error: 'The Post button is disabled', errors: submitErrors() };
  await cursor.click(post);
  return { ok: true };
}

// ------------------------------------------------------------------ doctor: read-only checks of Reddit's markup
interface Check { name: string; ok: boolean; detail: string }

/**
 * Does this page look the way Pigeon expects? Reads only: never types, clicks or sends. The caller visits a feed, a post,
 * a profile, the chat list and the submit page and runs this on each, so a Reddit markup change shows up as one clearly
 * named failure instead of a mystery halfway through a session.
 */
function probePage(kind: string) {
  const checks: Check[] = [];
  const add = (name: string, ok: boolean, detail = '') => checks.push({ name, ok, detail });
  const posts = readPosts();
  const sample: Record<string, unknown> = {};

  // A page that redirected to the login screen is the clearest sign of all (its own "Log In" button is disabled, so the button test alone passes there)
  const onLogin = /^\/(login|register)\b/.test(location.pathname);
  add('logged in (no "Log In" button)', findClickables(/^log ?in$/i, '').length === 0 && !onLogin, onLogin ? 'redirected to the login page' : '');

  if (kind === 'feed' || kind === 'post') {
    const raw = deepQueryAll('shreddit-post').length + document.querySelectorAll('.thing.link').length;
    add('post elements (<shreddit-post>)', raw > 0, `${raw} found`);
    const bad = posts.filter((p) => !p.author || !p.title || !p.permalink).length;
    add('posts parse (author, title, permalink)', posts.length > 0 && bad === 0, `${posts.length} parsed${bad ? `, ${bad} missing a field` : ''}`);
    if (posts[0]) Object.assign(sample, { author: posts[0].author, title: posts[0].title.slice(0, 60), permalink: posts[0].permalink, subreddit: posts[0].subreddit });
    const up = (deepQueryAll('button[upvote], [aria-label="Upvote"], button[aria-label*="pvote" i]') as HTMLElement[]).filter(isVisible);
    add('upvote button', up.length > 0, `${up.length} visible`);
  }
  if (kind === 'post') {
    const comments = readComments();
    add('comments parse', comments.length > 0 || /no comments yet/i.test(pageText()), `${comments.length} parsed`);
    add('comment box', !!(deepQueryAll('faceplate-textarea-input, [placeholder*="conversation" i], comment-composer-host, [data-test-id="comment-composer"]') as HTMLElement[]).find(isVisible));
    // the same predicate replyToComment uses: a visible button labelled Reply inside a comment
    const reply = (deepQueryAll('shreddit-comment') as HTMLElement[]).map((c) => (deepQueryAll('button, [role="button"]', c) as HTMLElement[])
      .filter(isVisible).some((el) => /^reply$/i.test((el.getAttribute('aria-label') ?? '').trim()) || /^reply$/i.test((el.innerText || '').trim()))).filter(Boolean).length;
    add('reply button on a comment', reply > 0 || comments.length === 0, comments.length ? `${reply} of ${Math.min(comments.length, deepQueryAll('shreddit-comment').length)} comments` : 'no comments to check');
  }
  if (kind === 'profile') {
    add('profile exists', !/page not found|this account has been suspended|nobody on reddit goes by that name/i.test(pageText()));
    add('chat / message button', !!(findClickables(/^(start chat|chat|message|send message)$/i)[0] ?? findClickables(/\b(start (a )?chat|send (a )?message)\b/i)[0]));
  }
  if (kind === 'chat') {
    const rooms = scanInbox();
    add('chat rooms list', rooms.length > 0, `${rooms.length} rooms, ${rooms.filter((r) => r.unread).length} unread`);
    sample.rooms = rooms.slice(0, 3).map((r) => r.text.slice(0, 70));
    sample.roomHref = rooms.find((r) => /\/(room|chat)\//.test(r.href))?.href ?? '';
  }
  if (kind === 'room') { // an open chat room: can we find its composer, and does the message parser (readChat) read something?
    const composer = findComposer();
    add('chat composer', !!composer);
    if (composer) {
      const { messages, transcript } = parseChat(messagePane(composer));
      add('chat messages parse', messages.length > 0 || transcript.length === 0, `${messages.length} messages, ${transcript.length} chars of text`);
      sample.last = messages.slice(-2).map((m) => `${m.who}: ${m.text.slice(0, 50)}`);
    }
  }
  if (kind === 'submit') {
    const title = findTitleField();
    add('title field', !!title);
    add('body editor', !!(title && findBodyEditor(title)));
    add('Post button', findClickables(/^post$/i, '').length > 0);
  }
  return { ok: true, kind, url: location.href, checks, sample };
}

// ------------------------------------------------------------------ scan (Page DMer) + inbox
function scanPage() {
  const out: { username: string; subreddit: string; postUrl: string; postTitle: string; snippet: string }[] = [];
  const posts = readPosts();
  for (const p of posts) if (isHuman(p.author)) out.push({ username: p.author, subreddit: p.subreddit, postUrl: p.permalink, postTitle: p.title, snippet: `${p.title}\n${p.body}`.slice(0, 600) });
  const here = posts[0];
  for (const c of readComments())
    if (isHuman(c.author))
      out.push({ username: c.author, subreddit: here?.subreddit ?? '', postUrl: c.permalink, postTitle: here?.title ?? '', snippet: c.text.slice(0, 600) });
  return out;
}

function scanInbox() {
  const rooms = (deepQueryAll('a[href*="/chat/"], a[href*="/room/"], [role="listitem"], [role="option"]') as HTMLElement[])
    .filter(isVisible)
    .map((el) => ({
      href: ((el as HTMLAnchorElement).href || el.querySelector<HTMLAnchorElement>('a[href]')?.href || '').slice(0, 300),
      text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 240),
      unread: /unread/i.test(el.getAttribute('aria-label') ?? '') || !!el.querySelector('[class*="unread" i], [aria-label*="unread" i]'),
    }))
    .filter((r) => r.text);
  return rooms;
}

/** Run one command from the extension (or, in the test-only build, from a test page). Never throws: errors come back as {ok:false}. */
const ACTS = new Set(['browse', 'readPost', 'clickLink', 'openSub', 'goBack', 'sortFeed', 'searchFor', 'upvote', 'join', 'dm', 'postComment', 'replyToComment', 'openChat', 'submitPost', 'idleClick']);

async function handle(msg: any): Promise<unknown> {
  if (msg.cmd === 'abort') {
    setAborted(true);
    cursor.hud('');
    return { ok: true };
  }
  setAborted(false);
  try {
    if (ACTS.has(msg.cmd)) await dismissPopups(cursor); // nothing a person does on the page goes through a pop-up left open
    switch (msg.cmd) {
      case 'ping': return { ok: true, url: location.href };
      case 'me': return whoAmI();
      case 'url': return { ok: true, url: location.href };
      case 'hud': cursor.hud(msg.text ?? ''); return { ok: true };
      case 'idleClick': return { ok: await cursor.idleClick() };
      case 'moveCursor': await cursor.moveTo(msg.x, msg.y); return { ok: true };
      case 'clickSelector': { // diagnostics: click a matching element with the human cursor
        const el = deepQueryAll(msg.selector).find(isVisible);
        if (!el) return { ok: false };
        await cursor.click(el);
        return { ok: true };
      }
      case 'typoLog': return { ok: true, log: typoLog.splice(0) };
      case 'browse': return { ok: true, posts: await browse(msg.maxPosts ?? 25, msg.seconds ?? 35) };
      case 'readPost': return { ok: true, ...(await readPost({ deep: !!msg.deep, me: msg.me })) };
      case 'clickLink': return clickLinkAsync(msg.hrefIncludes);
      case 'openSub': return openSub(String(msg.name ?? ''), msg.prefer);
      case 'goBack': return goBack();
      case 'sortFeed': return sortFeed(String(msg.sort ?? 'rising'));
      case 'searchFor': return searchFor(String(msg.q ?? ''), !!msg.here);
      case 'searchResults': return searchResults();
      case 'upvote': return upvote(msg.scope, msg.permalink);
      case 'join': return join();
      case 'dm': return dm(msg.text);
      case 'postComment': return postComment(msg.text);
      case 'replyToComment': return replyToComment(msg.commentId, msg.text);
      case 'openChat': return openChatFromProfile();
      case 'readChat': return readChat(msg.maxScrolls ?? 14);
      case 'submitPost': return submitPost(msg.title, msg.body ?? '');
      case 'submitErrors': return { ok: true, errors: submitErrors() };
      case 'probe': return probePage(msg.kind);
      case 'scanPage': return { ok: true, items: scanPage() };
      case 'scanInbox': return { ok: true, rooms: scanInbox() };
      default: return { ok: false, error: 'unknown command ' + msg.cmd };
    }
  } catch (e) {
    return { ok: false, aborted: e instanceof AbortError, error: String((e as Error)?.message ?? e) };
  }
}

// ------------------------------------------------------------------ wiring
/** Loft's browser can run this script twice on one page: as the installed extension, and as the copy its Python bridge injects (which has
 *  window.__pigeon, from the shim). Two copies would put two cursors on the page, so when the bridge takes a page it marks it, and the
 *  extension's own copy removes its cursor and stops answering. The bridge's copy is the one that drives. */
const BRIDGE_MARK = 'data-pigeon-bridge';
let standDown = false;
function standDownForBridge() {
  if (standDown || (window as any).__pigeon) return; // the bridge's own copy never stands down
  const yieldNow = () => { standDown = true; cursor.unmount(); };
  if (document.documentElement.hasAttribute(BRIDGE_MARK)) return yieldNow();
  new MutationObserver((_m, obs) => {
    if (document.documentElement.hasAttribute(BRIDGE_MARK)) { yieldNow(); obs.disconnect(); }
  }).observe(document.documentElement, { attributes: true, attributeFilter: [BRIDGE_MARK] });
}

/** The Reddit account this browser is signed in as ('' when signed out), asked as the page itself: Firefox's `content.fetch` sends the
 *  request with the page's origin and cookies, so Reddit sees an ordinary request from reddit.com, not one from an extension. */
async function whoAmI(): Promise<{ ok: boolean; name?: string; error?: string }> {
  try {
    const f: typeof fetch = (globalThis as any).content?.fetch ?? fetch;
    const res = await f('/api/me.json?raw_json=1', { credentials: 'include', headers: { Accept: 'application/json' } });
    if (!res.ok) return { ok: false, error: `Reddit answered ${res.status}` };
    const j = JSON.parse(await res.text());
    return { ok: true, name: String(j?.data?.name ?? j?.name ?? '') };
  } catch (e) {
    return { ok: false, error: String((e as Error)?.message ?? e) };
  }
}

export default defineContentScript({
  matches: ['*://*.reddit.com/*'],
  runAt: 'document_idle',
  main() {
    cursor.mount(() => chrome.runtime.sendMessage({ type: 'user-stop' }));
    standDownForBridge();
    const applyPace = (s: { pace?: number } | undefined) => (userPace.v = clamp(s?.pace ?? 1, 0.5, 2));
    chrome.storage.local.get('settings').then((r) => applyPace(r.settings as { pace?: number } | undefined));
    chrome.storage.onChanged.addListener((ch) => ch.settings && applyPace(ch.settings.newValue as { pace?: number } | undefined));
    chrome.runtime.sendMessage({ type: 'content-ready' }).catch(() => {});

    // The floating Pigeon window: the person's own panel, so it answers even while Loft's agent is driving the page.
    restoreFloat().catch(() => {});
    chrome.runtime.onMessage.addListener((msg, _sender, send) => {
      if (msg?.target === 'page' && msg.cmd === 'float-toggle') { toggleFloat().then(() => send({ ok: true, open: isFloatOpen() })); return true; }
      if (msg?.target === 'page' && msg.cmd === 'me') { whoAmI().then(send); return true; } // read-only: answers even while the agent drives
      if (standDown || msg?.target !== 'page') return;
      handle(msg).then(send);
      return true;
    });

    // Test-only build (`wxt build -m testbridge`): lets a test page run commands in the REAL extension content-script world, so
    // Firefox's sandbox can be exercised without driving the extension's own pages. Compiled out of every normal build.
    if (import.meta.env.MODE === 'testbridge') {
      window.addEventListener('message', (e) => {
        if (e.source !== window || e.data?.__pigeonTest !== 'cmd') return;
        handle({ ...e.data.msg, target: 'page' }).then((res) => window.postMessage({ __pigeonTest: 'res', id: e.data.id, res: JSON.parse(JSON.stringify(res ?? null)) }, '*'));
      });
    }
  },
});
