// The extension host's own view of the Loft app: runs extension.js against a stubbed `vscode` and a fake local Loft API.
const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const Module = require('node:module');

const vscodeStub = {
  workspace: { getConfiguration: () => ({ get: k => (k === 'command' ? (global.__pigeonCmd || process.execPath) : undefined) }), workspaceFolders: [] },
  window: {}, commands: {}, Uri: {}, ConfigurationTarget: {},
};
const load = Module._load;
Module._load = function (req, ...a) { return req === 'vscode' ? vscodeStub : load.call(this, req, ...a); };
const { Fleet } = require('../extension.js');
Module._load = load;

function fakeLoft(profiles, status = 200) {
  const seen = [];
  const srv = http.createServer((req, res) => {
    seen.push({ url: req.url, key: req.headers['x-api-key'] });
    res.writeHead(status, { 'content-type': 'application/json' }); res.end(JSON.stringify(profiles));
  });
  return new Promise(ok => srv.listen(0, '127.0.0.1', () => ok({ srv, seen, port: srv.address().port })));
}
function fleetAgainst(port) {
  process.env.PIGEON_APP_PORT = String(port);
  const sent = [];
  const f = new Fleet({ broadcastFleet: () => sent.push({ ...f.state }) });
  f.key = 'k-test'; // skip `pigeon apikey`
  return { f, sent };
}

test('reports the app up, how many browsers run, and which run without a proxy', async () => {
  const { srv, seen, port } = await fakeLoft([
    { id: 1, running: true, proxy_host: 'gw:80' }, { id: 2, running: true, proxy_host: '' }, { id: 3, running: false }]);
  try {
    const { f, sent } = fleetAgainst(port);
    await f.poll();
    assert.deepEqual(f.state, { up: true, running: 2, noProxy: 1 });
    assert.equal(sent.length, 1);
    assert.deepEqual(seen[0], { url: '/v1/profiles', key: 'k-test' });
    await f.poll();
    assert.equal(sent.length, 1, 'no broadcast when nothing changed');
  } finally { srv.close(); }
});

test('says the app is off when nothing answers, and recovers', async () => {
  const dead = http.createServer(); await new Promise(r => dead.listen(0, '127.0.0.1', r));
  const port = dead.address().port; await new Promise(r => dead.close(r));
  const { f } = fleetAgainst(port);
  f.state = { up: true, running: 1, noProxy: 0 };
  await f.poll();
  assert.deepEqual(f.state, { up: false, running: 0, noProxy: 0 });
});

test('a rejected key is forgotten so the next poll fetches a fresh one', async () => {
  const { srv, port } = await fakeLoft({ detail: 'bad key' }, 401);
  try {
    const { f } = fleetAgainst(port);
    await f.poll();
    assert.equal(f.state.up, false);
    assert.equal(f.key, null);
  } finally { srv.close(); }
});

test('Stop All Agents detaches the agent of every running profile, and only those', async () => {
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pigeon-stop-'));
  const log = path.join(dir, 'calls.log'), script = path.join(dir, 'pigeon');
  fs.writeFileSync(script, `#!/bin/sh\necho "$@" >> "${log}"\n`, { mode: 0o755 });
  global.__pigeonCmd = script;
  const { srv, port } = await fakeLoft([{ id: 1, running: true, proxy_host: 'a:1' }, { id: 2, running: false }, { id: 3, running: true }]);
  try {
    const { f } = fleetAgainst(port);
    assert.equal(await f.stopAgents(), 2);
    const calls = fs.readFileSync(log, 'utf8').trim().split('\n').sort();
    assert.deepEqual(calls, ['agent detach 1', 'agent detach 3']);
  } finally { srv.close(); delete global.__pigeonCmd; }
});

test('liveUI: a UI change in the newest installed copy re-renders the panels by itself; no change, no reload', async () => {
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const ext = fs.mkdtempSync(path.join(os.tmpdir(), 'pigeon-live-'));
  const mk = (v) => { const d = path.join(ext, `pigeon.pigeon-vscode-${v}`); fs.mkdirSync(path.join(d, 'media'), { recursive: true });
    fs.writeFileSync(path.join(d, 'package.json'), JSON.stringify({ version: v })); fs.writeFileSync(path.join(d, 'media', 'main.js'), '// a');
    fs.copyFileSync(path.join(__dirname, '..', 'extension.js'), path.join(d, 'extension.js')); fs.copyFileSync(path.join(__dirname, '..', 'lib.js'), path.join(d, 'lib.js')); return d; };
  const { version } = require('../package.json');
  const loaded = mk(version);
  const subs = [], reloads = [];
  const realSetInterval = global.setInterval; let tick;
  global.setInterval = (fn) => { tick = fn; return 0; };
  try {
    const ext_ = require('../extension.js');
    ext_.liveUI({ extensionPath: loaded, subscriptions: subs }, { reloadWebviews: () => reloads.push(Date.now()) });
    assert.equal(ext_.served().media, path.join(loaded, 'media'));
    tick();
    assert.equal(reloads.length, 0, 'nothing changed');
    await new Promise((r) => setTimeout(r, 20));
    fs.writeFileSync(path.join(loaded, 'media', 'main.js'), '// the failure dot, changed');
    tick();
    assert.equal(reloads.length, 1, 'changed in place: re-rendered once');
    tick();
    assert.equal(reloads.length, 1);
    const [a, b, c] = version.split('.').map(Number);
    const newer = mk(`${a}.${b}.${c + 1}`);
    tick();
    assert.equal(reloads.length, 2, 'a newer copy appeared: served from it');
    assert.equal(ext_.served().media, path.join(newer, 'media'));
  } finally { global.setInterval = realSetInterval; }
});
