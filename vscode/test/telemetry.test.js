// Unit tests for vscode/telemetry.js and telemetry instrumentation in extension.js.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const Module = require('node:module');

const T = require('../telemetry.js');

function makeVscodeStub(overrides = {}) {
  const settings = {
    mode: 'sends',
    model: '',
    permissionMode: 'acceptEdits',
    showThinking: true,
    requireProxy: false,
    maxBrowsers: 0,
    allowSend: false,
    telemetry: true,
    posthogKey: '',
    posthogHost: '',
    remoteUrl: '',
    extraArgs: [],
    claudePath: 'claude',
    command: '',
    ...(overrides.settings || {}),
  };
  const cmds = new Map();
  return {
    version: '1.95.0',
    UIKind: { Desktop: 1, Web: 2 },
    ExtensionMode: { Production: 1, Development: 2, Test: 3 },
    ConfigurationTarget: { Global: 1 },
    ViewColumn: { Beside: -2 },
    QuickPickItemKind: { Separator: -1 },
    env: {
      isTelemetryEnabled: overrides.isTelemetryEnabled !== undefined ? overrides.isTelemetryEnabled : true,
      machineId: overrides.machineId || 'machine-abc-123',
      remoteName: overrides.remoteName || '',
      uiKind: overrides.uiKind || 1,
      onDidChangeTelemetryEnabled: () => ({ dispose() {} }),
    },
    workspace: {
      workspaceFolders: [],
      getConfiguration: () => ({
        get: k => settings[k],
        update: async (k, v) => { settings[k] = v; },
      }),
      onDidChangeConfiguration: () => ({ dispose() {} }),
    },
    window: {
      activeTextEditor: undefined,
      onDidChangeActiveTextEditor: () => ({ dispose() {} }),
      registerUriHandler: () => ({ dispose() {} }),
      registerWebviewViewProvider: () => ({ dispose() {} }),
      registerWebviewPanelSerializer: () => ({ dispose() {} }),
      showInformationMessage: async () => undefined,
    },
    commands: {
      registerCommand: (id, fn) => { cmds.set(id, fn); return { dispose() {} }; },
      executeCommand: async (id, ...a) => (cmds.has(id) ? cmds.get(id)(...a) : undefined),
    },
    Uri: { joinPath: (...parts) => ({ fsPath: parts.join('/') }) },
    _cmds: cmds,
    _settings: settings,
  };
}

function makeTempHome(files = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pigeon-tel-'));
  for (const [rel, data] of Object.entries(files)) {
    const full = path.join(dir, rel);
    fs.mkdirSync(path.dirname(full), { recursive: true });
    fs.writeFileSync(full, typeof data === 'string' ? data : JSON.stringify(data));
  }
  return dir;
}

function startPosthogMock() {
  const batches = [];
  const srv = http.createServer((req, res) => {
    let body = '';
    req.on('data', d => { body += d; });
    req.on('end', () => {
      batches.push({ url: req.url, method: req.method, body: JSON.parse(body) });
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ status: 1 }));
    });
  });
  return new Promise(ok => srv.listen(0, '127.0.0.1', () => ok({
    srv,
    batches,
    host: `http://127.0.0.1:${srv.address().port}`,
  })));
}

test('scrubber drops forbidden keys, keeps allow-listed keys, strips URLs and truncates long strings', () => {
  const input = {
    password: 'pw',
    client_secret: 'sec',
    token: 'tok',
    remoteToken: 'rtok',
    cookie: 'c=1',
    proxy_url: 'http://u:p@proxy.local:8080',
    proxy: '1.2.3.4:80',
    key: 'k',
    api_key: 'ak',
    apikey: 'ak2',
    auth: 'Bearer xyz',
    fingerprint: 'fp',
    invite: 'inv',
    passphrase: 'pp',
    text: 'hello secret dm',
    body: 'body text',
    content: 'raw content',
    message: 'raw msg',
    prompt: 'user prompt',
    draft: 'draft text',
    html: '<p>hi</p>',
    username: 'u/someone',
    email_body: 'email',
    nested: {
      prompt: 'nested prompt',
      safe_count: 3,
    },
    // Allow-listed keys must survive
    text_len: 42,
    message_count: 5,
    duration_ms: 120,
    has_proxy: true,
    is_live: false,
    error_message: 'Failed calling https://user:secret@example.com/v1/test?token=abc#frag ' + 'x'.repeat(250),
    safe_url: 'https://alice:pw123@reddit.com/r/webdev?sort=hot&secret=1#top',
    long_label: 'a'.repeat(250),
  };

  const out = T.scrubProperties(input);
  for (const dropped of [
    'password', 'client_secret', 'token', 'remoteToken', 'cookie', 'proxy_url',
    'proxy', 'key', 'api_key', 'apikey', 'auth', 'fingerprint', 'invite',
    'passphrase', 'text', 'body', 'content', 'message', 'prompt', 'draft',
    'html', 'username', 'email_body',
  ]) {
    assert.equal(Object.hasOwn(out, dropped), false, `expected ${dropped} to be dropped`);
  }
  assert.deepEqual(out.nested, { safe_count: 3 });
  assert.equal(out.text_len, 42);
  assert.equal(out.message_count, 5);
  assert.equal(out.duration_ms, 120);
  assert.equal(out.has_proxy, true);
  assert.equal(out.is_live, false);
  assert.equal(out.safe_url, 'https://reddit.com/r/webdev');
  assert.equal(out.long_label.length, 200);
  assert.ok(!out.error_message.includes('user:secret'));
  assert.ok(!out.error_message.includes('token=abc'));
  assert.equal(out.error_message.length, 200);
});

test('no-op without a PostHog key: queues nothing and sends no network requests', async () => {
  let called = 0;
  const home = makeTempHome();
  try {
    const vscodeStub = makeVscodeStub({ settings: { posthogKey: '' }, isTelemetryEnabled: true });
    const tel = T.createTelemetry({
      vscode: vscodeStub,
      env: { POSTHOG_KEY: '' }, // unset would fall back to the built-in project key
      homeDir: home,
      sendBatch: async () => { called += 1; return { ok: true }; },
    });
    assert.equal(tel.isEnabled(), false);
    assert.equal(tel.capture('extension_activated', { duration_ms: 10 }), false);
    assert.equal(tel.queueSize(), 0);
    await tel.flush();
    await tel.shutdown();
    assert.equal(called, 0);
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test('disabled when vscode.env.isTelemetryEnabled is false even if a key is set', async () => {
  let called = 0;
  const home = makeTempHome();
  try {
    const vscodeStub = makeVscodeStub({
      settings: { posthogKey: 'phc_test_key', telemetry: true },
      isTelemetryEnabled: false,
    });
    const tel = T.createTelemetry({
      vscode: vscodeStub,
      env: { POSTHOG_KEY: 'phc_env_key' },
      homeDir: home,
      sendBatch: async () => { called += 1; return { ok: true }; },
    });
    assert.equal(tel.isEnabled(), false);
    assert.equal(tel.capture('command_executed', { command: 'pigeon.open' }), false);
    assert.equal(tel.queueSize(), 0);
    await tel.flush();
    await tel.shutdown();
    assert.equal(called, 0);
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test('disabled when pigeon.telemetry setting is false or PIGEON_TELEMETRY=0', async () => {
  let called = 0;
  const home = makeTempHome();
  try {
    const s1 = makeVscodeStub({ settings: { posthogKey: 'phc_key', telemetry: false }, isTelemetryEnabled: true });
    const t1 = T.createTelemetry({ vscode: s1, env: {}, homeDir: home, sendBatch: async () => { called += 1; } });
    assert.equal(t1.isEnabled(), false);
    assert.equal(t1.capture('test_ev', {}), false);

    const s2 = makeVscodeStub({ settings: { posthogKey: 'phc_key', telemetry: true }, isTelemetryEnabled: true });
    const t2 = T.createTelemetry({ vscode: s2, env: { PIGEON_TELEMETRY: '0' }, homeDir: home, sendBatch: async () => { called += 1; } });
    assert.equal(t2.isEnabled(), false);
    assert.equal(t2.capture('test_ev', {}), false);

    await t1.shutdown();
    await t2.shutdown();
    assert.equal(called, 0);
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test('distinct_id resolves ~/.pigeon-app/telemetry.json, then ~/.loft/telemetry.json, then machineId', () => {
  const h1 = makeTempHome({ '.pigeon-app/telemetry.json': { install_id: 'pigeon-uuid-1' }, '.loft/telemetry.json': { install_id: 'loft-uuid-2' } });
  const h2 = makeTempHome({ '.loft/telemetry.json': { install_id: 'loft-uuid-2' } });
  const h3 = makeTempHome({});
  try {
    const stub = makeVscodeStub({ machineId: 'vscode-machine-9', settings: { posthogKey: 'phc_k' } });
    assert.equal(T.createTelemetry({ vscode: stub, env: {}, homeDir: h1 }).identity().distinctId, 'pigeon-uuid-1');
    assert.equal(T.createTelemetry({ vscode: stub, env: {}, homeDir: h2 }).identity().distinctId, 'loft-uuid-2');
    assert.equal(T.createTelemetry({ vscode: stub, env: {}, homeDir: h3 }).identity().distinctId, 'vscode-machine-9');
  } finally {
    fs.rmSync(h1, { recursive: true, force: true });
    fs.rmSync(h2, { recursive: true, force: true });
    fs.rmSync(h3, { recursive: true, force: true });
  }
});

test('batches and POSTs scrubbed events with super properties to /batch/ over direct HTTP', async () => {
  const { srv, batches, host } = await startPosthogMock();
  const home = makeTempHome({ '.pigeon-app/telemetry.json': { install_id: 'install-xyz' } });
  try {
    const vscodeStub = makeVscodeStub({
      settings: { posthogKey: 'phc_live_mock', posthogHost: host, telemetry: true },
      isTelemetryEnabled: true,
      remoteName: 'ssh-remote',
      uiKind: 2,
    });
    const tel = T.createTelemetry({
      vscode: vscodeStub,
      context: { extensionMode: 2 },
      version: '0.7.0',
      env: {},
      homeDir: home,
    });
    assert.equal(tel.isEnabled(), true);
    assert.equal(tel.capture('message_sent', { text_len: 12, prompt: 'SECRET PROMPT', username: 'u/alice' }), true);
    assert.equal(tel.queueSize(), 1);
    await tel.shutdown();

    assert.equal(batches.length, 1);
    assert.equal(batches[0].url, '/batch/');
    assert.equal(batches[0].method, 'POST');
    assert.equal(batches[0].body.api_key, 'phc_live_mock');
    assert.equal(batches[0].body.batch.length, 1);
    const ev = batches[0].body.batch[0];
    assert.equal(ev.event, 'message_sent');
    assert.equal(ev.distinct_id, 'install-xyz');
    assert.equal(ev.properties.surface, 'vscode');
    assert.equal(ev.properties.app_version, '0.7.0');
    assert.equal(ev.properties.vscode_version, '1.95.0');
    assert.equal(ev.properties.os, os.platform());
    assert.equal(ev.properties.remote_name, 'ssh-remote');
    assert.equal(ev.properties.ui_kind, 'web');
    assert.equal(ev.properties.env, 'dev');
    assert.equal(ev.properties.text_len, 12);
    assert.equal(Object.hasOwn(ev.properties, 'prompt'), false);
    assert.equal(Object.hasOwn(ev.properties, 'username'), false);
  } finally {
    srv.close();
    fs.rmSync(home, { recursive: true, force: true });
  }
});

test('extension activate, tool stream events, and deactivate flush telemetry', async () => {
  const { srv, batches, host } = await startPosthogMock();
  const storageDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pigeon-ext-store-'));
  const vscodeStub = makeVscodeStub({
    settings: { posthogKey: 'phc_ext_mock', posthogHost: host, telemetry: true },
    isTelemetryEnabled: true,
  });

  const load = Module._load;
  delete require.cache[require.resolve('../extension.js')];
  Module._load = function (req, ...a) { return req === 'vscode' ? vscodeStub : load.call(this, req, ...a); };
  const ext = require('../extension.js');
  Module._load = load;

  const subs = [];
  const context = {
    extensionPath: path.resolve(__dirname, '..'),
    extensionUri: { fsPath: path.resolve(__dirname, '..') },
    extensionMode: 1,
    globalStorageUri: { fsPath: storageDir },
    subscriptions: subs,
    secrets: { get: async () => '', store: async () => {}, delete: async () => {}, onDidChange: () => ({ dispose() {} }) },
  };

  try {
    ext.activate(context);
    const hub = new ext.Hub(context, { capture: () => {} });
    // Verify Chat.handle emits tool_call_started and tool_call_finished without leaking tool input args.
    const captured = [];
    hub.telemetry = { capture: (event, properties) => captured.push({ event, properties }) };
    const chat = hub.newChat('test');
    chat.turnStats = { toolCalls: 0, pigeonToolCalls: 0, toolErrors: 0, turnError: null, stopped: false, claudeMs: null, costUsd: null };
    chat.handle(JSON.stringify({
      type: 'assistant',
      message: { content: [{ type: 'tool_use', id: 'tu_1', name: 'mcp__pigeon__send_lead', input: { username: 'secret_user', body: 'secret dm' } }] },
    }));
    chat.handle(JSON.stringify({
      type: 'user',
      message: { content: [{ type: 'tool_result', tool_use_id: 'tu_1', is_error: false, content: 'sent ok' }] },
    }));

    const started = captured.find(e => e.event === 'tool_call_started');
    const finished = captured.find(e => e.event === 'tool_call_finished');
    assert.ok(started);
    assert.equal(started.properties.tool_name, 'send_lead');
    assert.equal(started.properties.badge, 'live');
    assert.equal(started.properties.is_live, true);
    assert.equal(JSON.stringify(started).includes('secret_user'), false);
    assert.ok(finished);
    assert.equal(finished.properties.ok, true);
    assert.equal(typeof finished.properties.duration_ms, 'number');

    await vscodeStub._cmds.get('pigeon.stop')();
    await ext.deactivate();

    for (const s of subs) { try { s.dispose?.(); } catch {} }
    const sentEvents = batches.flatMap(b => b.body.batch.map(x => x.event));
    assert.ok(sentEvents.includes('extension_activated'));
    assert.ok(sentEvents.includes('command_executed'));
    assert.ok(sentEvents.includes('extension_deactivated'));
  } finally {
    srv.close();
    fs.rmSync(storageDir, { recursive: true, force: true });
    delete require.cache[require.resolve('../extension.js')];
  }
});
