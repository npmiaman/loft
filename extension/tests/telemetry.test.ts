import assert from 'node:assert/strict';
import {
  hashWithSalt,
  LOFT_TELEMETRY_URL,
  MAX_QUEUE_SIZE,
  normalizeRedditUsername,
  scrubProperties,
  TelemetryBatcher,
  type TelemetryConfig,
  type TelemetryEvent,
} from '../lib/telemetry-core';

// 1. Scrubber: drops forbidden keys, keeps allow-listed keys, truncates > 200 chars, strips URL userinfo & query strings
{
  const scrubbed = scrubProperties({
    password: 'p1',
    secret: 's1',
    scoutToken: 'tok',
    cookie: 'c=1',
    proxy_url: 'http://u:p@1.2.3.4:8080',
    proxy: 'socks5://x',
    deepseekKey: 'sk-123',
    apikey: 'ak',
    api_key: 'ak2',
    auth: 'bearer',
    fingerprint: 'fp',
    invite: 'inv',
    passphrase: 'pp',
    text: 'secret dm text',
    body: 'secret body',
    content: 'secret content',
    message: 'hello user',
    prompt: 'system prompt',
    draft: 'draft text',
    html: '<div>hi</div>',
    username: 'alice',
    email_body: 'body',
    // allow-listed keys
    message_len: 42,
    text_len: 100,
    leads_count: 5,
    duration_ms: 1234,
    has_key: true,
    is_proxy: false,
    error_message: 'failed on https://user:pass@example.com/a/b?token=secret for u/alice with sk-secret123456',
    long_label: 'x'.repeat(260),
    nested: {
      token: 'nested-secret',
      items_count: 3,
    },
  });

  for (const forbidden of [
    'password', 'secret', 'scoutToken', 'cookie', 'proxy_url', 'proxy', 'deepseekKey',
    'apikey', 'api_key', 'auth', 'fingerprint', 'invite', 'passphrase', 'text',
    'body', 'content', 'message', 'prompt', 'draft', 'html', 'username', 'email_body',
  ]) {
    assert.ok(!(forbidden in scrubbed), `forbidden key "${forbidden}" must be dropped`);
  }
  assert.equal(scrubbed.message_len, 42);
  assert.equal(scrubbed.text_len, 100);
  assert.equal(scrubbed.leads_count, 5);
  assert.equal(scrubbed.duration_ms, 1234);
  assert.equal(scrubbed.has_key, true);
  assert.equal(scrubbed.is_proxy, false);
  assert.equal((scrubbed.long_label as string).length, 200);
  assert.ok(!(scrubbed.error_message as string).includes('user:pass'));
  assert.ok(!(scrubbed.error_message as string).includes('token=secret'));
  assert.ok(!(scrubbed.error_message as string).includes('u/alice'));
  assert.ok(!(scrubbed.error_message as string).includes('sk-secret123456'));
  assert.ok((scrubbed.error_message as string).includes('https://example.com/a/b'));
  assert.deepEqual(scrubbed.nested, { items_count: 3 });
}

// 2. Hashing: SHA-256 + install salt normalizes usernames and never leaks raw username
{
  const h1 = await hashWithSalt('salt-1', normalizeRedditUsername('u/Alice'));
  const h2 = await hashWithSalt('salt-1', normalizeRedditUsername('alice'));
  const h3 = await hashWithSalt('salt-2', normalizeRedditUsername('alice'));
  assert.equal(h1, h2);
  assert.notEqual(h1, h3);
  assert.ok(h1.length >= 16 && !h1.toLowerCase().includes('alice'));
}

// 3. No-op when no key in store mode, and no-op when opted out
{
  const calls: { url: string; init?: RequestInit }[] = [];
  let stored: TelemetryEvent[] = [];
  const cfg: TelemetryConfig = {
    inLoft: false,
    enabled: true,
    posthogKey: '',
    posthogHost: 'https://us.i.posthog.com',
    installId: 'inst-1',
    extensionVersion: '0.1.0',
    browser: 'chrome',
    env: 'prod',
  };
  const b = new TelemetryBatcher({
    getConfig: () => cfg,
    loadQueue: async () => stored,
    saveQueue: async (q) => { stored = q; },
    fetchFn: (async (url: string | URL | Request, init?: RequestInit) => {
      calls.push({ url: String(url), init });
      return new Response('{}', { status: 200 });
    }) as typeof fetch,
  });

  await b.enqueue({ event: 'panel_opened', surface: 'extension_panel', properties: { tab: 'home' } });
  await b.flush();
  assert.equal(calls.length, 0, 'no network call when no key in store mode');
  assert.equal(stored.length, 0, 'nothing queued when no key in store mode');

  // Opted out in Loft mode also makes zero network calls
  cfg.inLoft = true;
  cfg.enabled = false;
  await b.enqueue({ event: 'panel_opened', surface: 'extension_panel' });
  await b.flush();
  assert.equal(calls.length, 0, 'no network call when telemetry is opted out');
}

// 4. Store mode with key posts to {host}/batch/ with api_key and scrubbed batch
{
  const calls: { url: string; body: any }[] = [];
  let stored: TelemetryEvent[] = [];
  const b = new TelemetryBatcher({
    getConfig: () => ({
      inLoft: false,
      enabled: true,
      posthogKey: 'phc_test_key',
      posthogHost: 'https://eu.i.posthog.com/',
      installId: 'inst-store',
      extensionVersion: '0.1.0',
      browser: 'firefox',
      env: 'prod',
    }),
    loadQueue: async () => stored,
    saveQueue: async (q) => { stored = q; },
    fetchFn: (async (url: string | URL | Request, init?: RequestInit) => {
      calls.push({ url: String(url), body: JSON.parse(String(init?.body ?? '{}')) });
      return new Response('{"status":1}', { status: 200 });
    }) as typeof fetch,
  });

  await b.enqueue({
    event: 'agent_dm_sent',
    surface: 'extension_bg',
    properties: { ok: true, message: 'secret body', message_len: 11, username: 'bob' },
  });
  await b.flush();

  assert.equal(calls.length, 1);
  assert.equal(calls[0]!.url, 'https://eu.i.posthog.com/batch/');
  assert.equal(calls[0]!.body.api_key, 'phc_test_key');
  assert.equal(calls[0]!.body.batch.length, 1);
  const ev = calls[0]!.body.batch[0];
  assert.equal(ev.event, 'agent_dm_sent');
  assert.equal(ev.properties.distinct_id, 'inst-store');
  assert.equal(ev.properties.surface, 'extension_bg');
  assert.equal(ev.properties.browser, 'firefox');
  assert.equal(ev.properties.in_loft, false);
  assert.equal(ev.properties.message_len, 11);
  assert.ok(!('message' in ev.properties) && !('username' in ev.properties));
  assert.equal(stored.length, 0);
}

// 5. Loft mode targets ONLY 127.0.0.1:4410/api/telemetry, retains up to 2000 events on failure, never falls back to PostHog
{
  const calls: { url: string; headers: Record<string, string>; body: any }[] = [];
  let stored: TelemetryEvent[] = [];
  let failLocal = true;

  const b = new TelemetryBatcher({
    getConfig: () => ({
      inLoft: true,
      enabled: true,
      posthogKey: 'phc_should_never_be_contacted',
      posthogHost: 'https://us.i.posthog.com',
      installId: 'inst-loft',
      extensionVersion: '0.1.0',
      browser: 'chrome',
      env: 'prod',
    }),
    loadQueue: async () => stored,
    saveQueue: async (q) => { stored = q; },
    fetchFn: (async (url: string | URL | Request, init?: RequestInit) => {
      calls.push({
        url: String(url),
        headers: (init?.headers ?? {}) as Record<string, string>,
        body: JSON.parse(String(init?.body ?? '{}')),
      });
      if (failLocal) return new Response('unavailable', { status: 503 });
      return new Response('{"ok":true}', { status: 200 });
    }) as typeof fetch,
  });

  await b.enqueue({ event: 'panel_tab_viewed', surface: 'extension_panel', properties: { tab: 'home' } });
  await b.flush();

  assert.equal(calls.length, 1);
  assert.equal(calls[0]!.url, LOFT_TELEMETRY_URL);
  assert.equal(calls[0]!.headers['X-Pigeon'], '1');
  assert.equal(calls[0]!.headers['Content-Type'], 'application/json');
  assert.ok(Array.isArray(calls[0]!.body.events) && calls[0]!.body.events.length === 1);
  assert.equal(calls[0]!.body.events[0].properties.in_loft, true);
  assert.equal(stored.length, 1, 'failed local post keeps batch in storage');
  assert.ok(calls.every((c) => c.url.startsWith('http://127.0.0.1:4410/')), 'Loft mode never contacts PostHog');

  // Retry succeeds later
  failLocal = false;
  await b.flush();
  assert.equal(calls.length, 2);
  assert.equal(stored.length, 0, 'queue cleared after retry succeeds');

  // Queue cap 2000 & batch max 200
  failLocal = true;
  for (let i = 0; i < MAX_QUEUE_SIZE + 50; i++) {
    await b.enqueue({ event: 'ev', surface: 'extension_bg', properties: { i } });
  }
  assert.equal(b.getQueueLength(), MAX_QUEUE_SIZE);
  await b.flush();
  assert.equal(stored.length, MAX_QUEUE_SIZE);
  assert.ok(calls.every((c) => c.url === LOFT_TELEMETRY_URL && c.body.events.length <= 200));
}

console.log('telemetry OK');
