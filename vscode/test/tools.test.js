const test = require('node:test');
const assert = require('node:assert/strict');
const T = require('../media/tools.js');
const L = require('../lib.js');

test('every catalog entry has an icon, a title and a known kind', () => {
  const kinds = new Set(['read', 'write', 'live', 'proxy', 'fleet', 'setup', 'direct']);
  for (const [name, e] of Object.entries(T.catalog)) {
    assert.ok(e[0], `${name}: icon`);
    assert.equal(typeof e[1]({}), 'string', `${name}: title works with empty input`);
    assert.ok(e[1]({}).length > 0, `${name}: title not empty`);
    assert.ok(kinds.has(e[2]), `${name}: kind ${e[2]}`);
  }
});

test('tools that act on Reddit are LIVE whatever their arguments', () => {
  for (const n of ['send_lead', 'reply_dm', 'reply_engagement', 'post_comment', 'submit_post'])
    assert.equal(T.isLive('mcp__pigeon__' + n, {}), true, n);
});

test('the direct tools are LIVE only when dry_run is false', () => {
  for (const n of ['send_reddit_dm', 'post_reddit_comment']) {
    assert.equal(T.isLive('mcp__pigeon__' + n, {}), false);
    assert.equal(T.isLive('mcp__pigeon__' + n, { dry_run: true }), false);
    assert.equal(T.isLive('mcp__pigeon__' + n, { dry_run: false }), true);
    assert.equal(T.present('mcp__pigeon__' + n, {}).dry, true);
  }
});

test('generic agent and fleet tools are LIVE when the job sends', () => {
  const j = (kind, args) => T.isLive('mcp__pigeon__agent_job', { kind, args });
  assert.equal(j('run', { mode: 'find' }), false);
  assert.equal(j('run', { mode: 'dm' }), true);
  assert.equal(j('run', { mode: 'full' }), true);
  assert.equal(j('replies'), true);
  assert.equal(j('scan'), false);
  assert.equal(T.isLive('mcp__pigeon__agent_run', { mode: 'find' }), false);
  assert.equal(T.isLive('mcp__pigeon__agent_run', { mode: 'dm' }), true);
  assert.equal(T.isLive('mcp__pigeon__fleet_run', { mode: 'full' }), true);
  assert.equal(T.isLive('mcp__pigeon__agent_op', { op: 'send' }), true);
  assert.equal(T.isLive('mcp__pigeon__agent_op', { op: 'leads_list' }), false);
  assert.equal(T.isLive('mcp__pigeon__fleet_dispatch', { tasks: [{ id: 1, kind: 'run', args: { mode: 'find' } }] }), false);
  assert.equal(T.isLive('mcp__pigeon__fleet_dispatch', { tasks: [{ id: 1, kind: 'run', args: { mode: 'find' } }, { id: 2, kind: 'replies' }] }), true);
});

test('reading and queueing tools are never LIVE', () => {
  for (const n of ['leads', 'leads_add', 'lead_approve', 'lead_edit', 'opportunity_add', 'read_conversation', 'proxy_check', 'shared_limits', 'profiles', 'playbooks'])
    assert.equal(T.isLive('mcp__pigeon__' + n, {}), false, n);
});

test('only Pigeon tools can be LIVE; unknown tools degrade gracefully', () => {
  assert.equal(T.present('Bash', { command: 'ls' }).live, false);
  const p = T.present('mcp__pigeon__brand_new_tool', {});
  assert.deepEqual([p.pigeon, p.live, p.title], [true, false, 'brand new tool']);
});

test('cards say who and what', () => {
  assert.equal(T.present('mcp__pigeon__reply_dm', { username: 'u/bob' }).title, 'Replying to u/bob');
  assert.equal(T.arg('mcp__pigeon__send_lead', { username: 'bob' }), 'u/bob');
  assert.equal(T.present('mcp__pigeon__leads_add', { leads: [{}, {}] }).title, 'Queuing 2 leads I found');
});

test('modes map to server flags: the server enforces no-send, not just the prompt', () => {
  const g = o => k => o[k];
  assert.deepEqual(L.buildMcpArgs('sends', g({})).args, ['mcp']);
  assert.deepEqual(L.buildMcpArgs('drafts', g({})).args, ['mcp', '--no-send']);
  assert.deepEqual(L.buildMcpArgs('plan', g({})).args, ['mcp', '--no-send']);
  assert.deepEqual(L.buildMcpArgs('sends', g({ requireProxy: true })).args, ['mcp', '--require-proxy']);
  assert.deepEqual(L.buildMcpArgs('sends', g({ maxBrowsers: 3 })).env, { PIGEON_MAX_LIVE_PROFILES: '3' });
  assert.deepEqual(L.buildMcpArgs('sends', g({ maxBrowsers: 0 })).env, {});
  assert.ok(!L.buildMcpArgs('sends', g({})).args.includes('--allow-governor'));
});

test('mode setting: explicit wins, unset falls back to sends', () => {
  assert.equal(L.modeOf(k => ({ mode: 'plan' })[k]), 'plan');
  assert.equal(L.modeOf(() => undefined), 'sends');
});

test('the panel prompt carries the orchestrator habits', () => {
  for (const w of ['playbooks', 'proxy_check', 'proxy_open_loft', 'shared_limits', 'read_conversation', 'leads_add', '<options'])
    assert.ok(L.SCOPE_PROMPT.includes(w), w);
  assert.ok(!/scout/i.test(L.SCOPE_PROMPT));
});

test('the webview and the extension agree on the version (else the "reload" banner never goes away)', () => {
  const fs = require('node:fs');
  const ui = /const UI_VERSION = '([^']+)'/.exec(fs.readFileSync(__dirname + '/../media/main.js', 'utf8'))[1];
  assert.equal(ui, require('../package.json').version);
});

test('a hosted server: https and a token are required, Drafts and Plan make the session read-only', () => {
  const ok = L.remoteServer('https://mcp.example.com/mcp', 'tok', 'sends');
  assert.deepEqual(ok.config, { type: 'http', url: 'https://mcp.example.com/mcp', headers: { Authorization: 'Bearer tok' } });
  for (const m of ['drafts', 'plan']) assert.equal(L.remoteServer('https://mcp.example.com/mcp', 'tok', m).config.headers['X-Pigeon-No-Send'], '1', m);
  assert.equal(ok.config.headers['X-Pigeon-No-Send'], undefined, 'sends mode asks for nothing extra');
  assert.equal(L.remoteServer('https://mcp.example.com', 'tok', 'sends').config.url, 'https://mcp.example.com/mcp', 'the path defaults to /mcp');
  assert.match(L.remoteServer('http://mcp.example.com/mcp', 'tok', 'sends').error, /https/, 'the token never travels in clear text');
  assert.ok(L.remoteServer('http://127.0.0.1:4430/mcp', 'tok', 'sends').config, 'plain http is fine to this machine (an SSH tunnel)');
  assert.match(L.remoteServer('not a url', 'tok', 'sends').error, /web address/);
  assert.match(L.remoteServer('https://mcp.example.com/mcp', '  ', 'sends').error, /Set Remote Token/);
  assert.ok(!JSON.stringify(L.remoteServer('https://mcp.example.com/mcp', '', 'sends')).includes('Bearer'));
});

test('a pasted proxy shows only its host on the card: never the username or password', () => {
  const secret = 's3cr3t';
  for (const p of [`http://u7:${secret}@gw.example:8000`, `socks5://u7:${secret}@gw.example:1080`, `gw.example:8000:u7:${secret}`, 'gw.example:3128']) {
    assert.equal(T.proxyHost(p), 'gw.example', p);
    const shown = JSON.stringify(T.safeInput('mcp__pigeon__proxy_set', { id: 2, proxy: p }));
    assert.ok(!shown.includes(secret) && !shown.includes('u7'), shown);
    assert.equal(T.arg('mcp__pigeon__proxy_set', { id: 2, proxy: p }), 'gw.example');
  }
  assert.equal(T.present('mcp__pigeon__proxy_set', { id: 2, proxy: '' }).title, 'Removing the proxy from profile 2');
  assert.deepEqual(T.safeInput('mcp__pigeon__profiles', { a: 1 }), { a: 1 }, 'other tools unchanged');
});

test('the panel tells Claude to take the proxy in the chat', () => {
  assert.ok(L.SCOPE_PROMPT.includes('proxy_set') && !/Never ask for or handle proxy credentials/.test(L.SCOPE_PROMPT));
});
