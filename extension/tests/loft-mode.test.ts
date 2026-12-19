// In a Loft profile the extension must not fetch the product website itself: that browser is on the account's proxy.
import assert from 'node:assert/strict';

(globalThis as any).chrome = { runtime: { getURL: (p: string) => `chrome-extension://x/${p}` } };
const fetched: string[] = [];
let loft = true;
(globalThis as any).fetch = async (url: string) => {
  fetched.push(url);
  if (url.endsWith('/loft.json')) return { ok: loft, status: loft ? 200 : 404 };
  return { ok: false, status: 503, text: async () => '' };
};

const { scrapeSite } = await import('../lib/brain');
const { LOFT_SITE_MESSAGE } = await import('../lib/loft');

// inside Loft: refused with the explanation, and the product site is never contacted
await assert.rejects(() => scrapeSite('https://myproduct.example'), (e: Error) => e.message === LOFT_SITE_MESSAGE);
assert.deepEqual(fetched, ['chrome-extension://x/loft.json']);
assert.match(LOFT_SITE_MESSAGE, /agent_setup/);

// a store install (no loft.json) is unchanged: it goes on to fetch the site
loft = false;
(globalThis as any).fetch = async (url: string) => {
  fetched.push(url);
  return { ok: false, status: 503, text: async () => '' };
};
await assert.rejects(() => scrapeSite('https://myproduct.example'), /Could not fetch https:\/\/myproduct\.example \(503\)/);
// inside Loft the product comes from the founder's description: the model is asked, the product site is never contacted
loft = true;
(globalThis as any).chrome.storage = { local: { get: async () => ({ settings: { deepseekKey: 'k-test' } }), set: async () => {} } };
const asked: { url: string; body: any }[] = [];
(globalThis as any).fetch = async (url: string, init?: any) => {
  if (url.endsWith('/loft.json')) return { ok: true, status: 200 };
  asked.push({ url, body: init?.body ? JSON.parse(init.body) : null });
  const product = { name: 'Pigeon', summary: 's', offer: 'o', icp: 'founders', personas: [], painPhrases: [], buyingSignals: [], competitors: [], subredditIdeas: ['saas'], searchQueries: [] };
  return { ok: true, status: 200, json: async () => ({ choices: [{ message: { content: JSON.stringify(product) } }] }), text: async () => '' };
};
const { buildProfile } = await import('../lib/brain');
const p = await buildProfile('trypigeon.in', '', 'Pigeon finds founders on Reddit who struggle to get their first customers.');
assert.equal(p.name, 'Pigeon');
assert.ok(asked.length >= 1 && asked.every((a) => /deepseek/.test(a.url)), `only the model is contacted, got ${asked.map((a) => a.url)}`);
const prompt = JSON.stringify(asked[0].body);
assert.match(prompt, /DESCRIPTION OF THE PRODUCT \(the website was not read; it is trypigeon\.in\)/);
assert.match(prompt, /struggle to get their first customers/);
assert.doesNotMatch(prompt, /WEBSITE \(/);

// the Browser profiles card: talks to Loft with the extension's own key (from loft.json), and shows Loft's refusals as they are
{
  const hits: { url: string; init: any }[] = [];
  (globalThis as any).fetch = async (url: string, init?: any) => {
    if (url.endsWith('/loft.json')) return { ok: true, status: 200, json: async () => ({ loft: true, app: 'http://127.0.0.1:4410', token: 'pext_t' }) };
    hits.push({ url, init });
    if (url.endsWith('/ext/profiles')) return { ok: true, status: 200, json: async () => [{ id: 2, name: 'Pigeon test', open: true }, { id: 1, name: 'Reddit 1', open: false }] };
    if (url.endsWith('/ext/profiles/1/delete')) {
      const ok = JSON.parse(init.body).confirm === 'Reddit 1';
      return ok ? { ok: true, status: 200, json: async () => ({ ok: true, deleted: { id: 1, name: 'Reddit 1' } }) }
        : { ok: false, status: 400, json: async () => ({ detail: "Type the profile's name (Reddit 1) to delete it. This can't be undone." }) };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };
  const { listLoftProfiles, deleteLoftProfile } = await import('../lib/loft');
  const list = await listLoftProfiles();
  assert.deepEqual(list.map((p) => p.name), ['Pigeon test', 'Reddit 1']);
  assert.equal(hits[0].init.headers['X-Pigeon-Ext'], 'pext_t');
  await assert.rejects(() => deleteLoftProfile(1, 'reddit 1'), /Type the profile's name \(Reddit 1\)/);
  assert.equal((await deleteLoftProfile(1, 'Reddit 1')).deleted.name, 'Reddit 1');
  assert.equal(hits.at(-1)!.url, 'http://127.0.0.1:4410/ext/profiles/1/delete');

  // installed before Loft gave the extension a key: a plain instruction, and nothing is sent
  (globalThis as any).fetch = async (url: string) => (url.endsWith('/loft.json') ? { ok: true, status: 200, json: async () => ({ loft: true }) } : assert.fail('must not call Loft'));
  await assert.rejects(() => listLoftProfiles(), /Reinstall it from Loft/);
}

// reloading itself: compares the build it started with against Loft's current one; never while busy; quiet when Loft is away
{
  let loftBuild = 'v1-100';
  let reachable = true;
  (globalThis as any).fetch = async (url: string) => {
    if (url.endsWith('/loft.json')) return { ok: true, status: 200, json: async () => ({ loft: true, app: 'http://127.0.0.1:4410', token: 'pext_t', build: 'v1-100' }) };
    if (!reachable) throw new Error('connection refused');
    if (url.endsWith('/ext/build')) return { ok: true, status: 200, json: async () => ({ build: loftBuild }) };
    return { ok: false, status: 404, json: async () => ({}) };
  };
  const L = await import('../lib/loft');
  L._forgetStartupBuild(); // the earlier checks in this file already ran with a loft.json that had no build
  let reloads = 0;
  const reload = () => { reloads++; };
  assert.equal(await L.startupBuild(), 'v1-100');
  assert.equal(await L.reloadIfUpdated(() => false, reload), false, 'same build: stays');
  loftBuild = 'v1-200';
  assert.equal(await L.reloadIfUpdated(() => true, reload), false, 'a run is going: waits');
  assert.equal(reloads, 0);
  assert.equal(await L.reloadIfUpdated(() => false, reload), true, 'newer build and idle: reloads');
  assert.equal(reloads, 1);
  reachable = false;
  assert.equal(await L.reloadIfUpdated(() => false, reload), false, "Loft isn't reachable: nothing happens");
}

// the floating window stays on screen: first time top right, never off the edge, never smaller than usable, the folded button too
{
  const { clampWin } = await import('../lib/page/float');
  const base = { open: true, min: false, x: -1, y: 72, w: 380, h: 640 };
  const first = clampWin(base, 1440, 900);
  assert.deepEqual([first.x, first.y, first.w, first.h], [1440 - 380 - 16, 72, 380, 640]);
  const off = clampWin({ ...base, x: 5000, y: -50 }, 1440, 900);
  assert.ok(off.x + off.w <= 1440 - 8 && off.y === 8, JSON.stringify(off));
  const tiny = clampWin({ ...base, w: 100, h: 100 }, 1440, 900);
  assert.deepEqual([tiny.w, tiny.h], [300, 320]);
  const narrow = clampWin({ ...base, x: 0, w: 900, h: 2000 }, 600, 700);
  assert.ok(narrow.w <= 600 - 16 && narrow.h <= 700 - 16 && narrow.x >= 8);
  const folded = clampWin({ ...base, min: true, x: 5000, y: 5000 }, 1440, 900);
  assert.deepEqual([folded.x, folded.y], [1440 - 56 - 8, 900 - 56 - 8]);
}

// the model key: an OpenRouter key goes to OpenRouter (its model names, its reasoning switch), a DeepSeek key to DeepSeek; the person's
// own key wins over Pigeon's built-in one (none in tests)
{
  const C = await import('../lib/llm-core');
  assert.equal(C.route('sk-or-v1-x', 'deepseek-flash').url, 'https://openrouter.ai/api/v1/chat/completions');
  assert.equal(C.route('sk-or-v1-x', 'deepseek-flash').model, 'deepseek/deepseek-v4.1-flash');
  assert.equal(C.route('sk-or-v1-x', 'deepseek-v4-pro').model, 'deepseek/deepseek-v4-pro');
  assert.equal(C.route('sk-abc', 'deepseek-flash').url, 'https://api.deepseek.com/chat/completions');
  assert.equal(C.modelKeyOf({ deepseekKey: ' mine ' }), 'mine');
  assert.equal(C.hasModel({ deepseekKey: '' }), C.hasBuiltinKey());
  const calls: { url: string; body: any; auth: string }[] = [];
  (globalThis as any).fetch = async (url: string, init: any) => {
    calls.push({ url, body: JSON.parse(init.body), auth: init.headers.Authorization });
    return { ok: true, status: 200, json: async () => ({ choices: [{ message: { content: '{"ok":true}' } }] }), text: async () => '' };
  };
  const out = await C.chatJsonWith<{ ok: boolean }>({ deepseekKey: 'sk-or-v1-test', model: 'deepseek-flash' }, { system: 's', user: 'u' });
  assert.equal(out.ok, true);
  assert.equal(calls[0].url, 'https://openrouter.ai/api/v1/chat/completions');
  assert.equal(calls[0].body.model, 'deepseek/deepseek-v4.1-flash');
  assert.deepEqual(calls[0].body.reasoning, { enabled: false });
  assert.ok(!('thinking' in calls[0].body) && calls[0].auth === 'Bearer sk-or-v1-test');
  await C.chatJsonWith({ deepseekKey: 'sk-ds', model: 'deepseek-flash' }, { system: 's', user: 'u' });
  assert.equal(calls[1].url, 'https://api.deepseek.com/chat/completions');
  assert.ok('thinking' in calls[1].body && !('reasoning' in calls[1].body));
}

// the Session: which profile this browser is (the only open one, or the one picked, remembered), and its cards' calls
{
  const store: Record<string, any> = {};
  (globalThis as any).chrome.storage = { local: { get: async (k: string) => ({ [k]: store[k] }), set: async (o: any) => Object.assign(store, o) } };
  let profiles = [{ id: 3, name: 'Test', open: true }, { id: 5, name: 'Other', open: false }];
  const hits: { url: string; method: string }[] = [];
  (globalThis as any).fetch = async (url: string, init?: any) => {
    if (url.endsWith('/loft.json')) return { ok: true, status: 200, json: async () => ({ loft: true, app: 'http://127.0.0.1:4410', token: 'pext_t', build: 'b' }) };
    hits.push({ url, method: init?.method || 'GET' });
    if (url.endsWith('/ext/profiles')) return { ok: true, status: 200, json: async () => profiles };
    if (url.endsWith('/cards')) return { ok: true, status: 200, json: async () => ({ cards: [{ id: 'dm:ann', kind: 'dm', to: 'ann' }], agent: { state: 'idle' } }) };
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  };
  const L = await import('../lib/loft');
  assert.deepEqual(await L.thisProfile(), { id: 3, name: 'Test' }, 'the only open profile is this one');
  assert.deepEqual(store.loftProfile, { id: 3, name: 'Test' });
  profiles = [{ id: 3, name: 'Test', open: true }, { id: 5, name: 'Other', open: true }];
  assert.deepEqual(await L.thisProfile(), { id: 3, name: 'Test' }, 'remembered, even with two open');
  delete store.loftProfile;
  const r = await L.thisProfile();
  assert.ok('choose' in r && r.choose.length === 2, 'two open and nothing remembered: the person picks');
  assert.deepEqual(await L.thisProfile(profiles[1]), { id: 5, name: 'Other' });
  assert.equal((await L.loftCards(5)).cards[0].id, 'dm:ann');
  await L.sendCard(5, 'dm:ann'); await L.skipCard(5, 'comment:c1');
  assert.deepEqual(hits.slice(-2).map((h) => [h.method, h.url.replace('http://127.0.0.1:4410', '')]),
    [['POST', '/ext/profiles/5/cards/dm%3Aann/send'], ['POST', '/ext/profiles/5/cards/comment%3Ac1/skip']]);
  await L.loftCampaign(5); await L.startCampaign(5); await L.stopCampaign(5); // Start session runs the campaign in this window
  assert.deepEqual(hits.slice(-3).map((h) => [h.method, h.url.replace('http://127.0.0.1:4410', '')]),
    [['GET', '/ext/profiles/5/campaign'], ['POST', '/ext/profiles/5/campaign/start'], ['POST', '/ext/profiles/5/campaign/stop']]);
}

{ // the panel's session is a switch (Pigeon's popup): it starts with nothing queued, and a Loft that didn't answer once is asked again
  const src = (await import('node:fs')).readFileSync(new URL('../entrypoints/sidepanel/PigeonPanel.tsx', import.meta.url), 'utf8');
  const btn = src.split('\n').find((l) => l.includes('>Start session<')) ?? '';
  assert.ok(btn && !/disabled=\{[^}]*!n\b/.test(btn), 'Start session is not held back by an empty queue');
  assert.ok(src.includes('Waiting for Claude'), 'an empty session says what it is waiting for');
  assert.match(btn, /session\(true\)/, 'Start session starts the campaign');
  assert.ok(src.includes("running ? 'Stop session'"), 'a running session can be stopped from the panel');
  assert.match(src, /if \(me \|\| choose\) return; const t = setInterval\(\(\) => resolve\(\)/, "can't reach Loft: it keeps trying");
  assert.match(src, /down \? 2000 :/, 'not connected: asks again every 2 s, not at the idle 15 s pace');
  assert.match(src, /head: 'Connecting…'/, "a browser still starting reads as connecting, not as Loft being down");
}

console.log('loft mode OK');
