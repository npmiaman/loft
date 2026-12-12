// PostHog product analytics for Pigeon VS Code extension (CommonJS, no external dependencies).
// Batches events directly to ${host}/batch/ via Node https/http using an explicit proxy-free Agent.
// Never throws, never blocks, and performs zero network calls when disabled or unconfigured.
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const https = require('https');
const crypto = require('crypto');

const DEFAULT_HOST = 'https://us.i.posthog.com';
// Pigeon's PostHog project. A project key (phc_) is write-only and made to ship in clients. The pigeon.posthogKey setting or
// POSTHOG_KEY overrides it; POSTHOG_KEY='' turns analytics off.
const DEFAULT_KEY = 'phc_Cw4bveTq7dzh8JLymRKChaihrDSQqXtoaNXGRdrFDA78';
const BATCH_SIZE = 50;
const MAX_BATCH_SEND = 200;
const MAX_QUEUE = 10000;
const FLUSH_INTERVAL_MS = 5000;
const REQUEST_TIMEOUT_MS = 5000;
const MAX_STRING_LEN = 200;

// Hard scrubber rule from docs/ANALYTICS.md: drop matching keys unless explicitly allow-listed.
const SCRUB_KEY_RE = /(pass|secret|token|cookie|proxy_url|proxy$|key$|apikey|api_key|auth|fingerprint|invite|passphrase|text|body|content|message$|prompt|draft|html|username|email_body)/i;
const ALLOW_KEY_RE = /^(?:has|is)_|_(?:count|len|ms)$/;
const EXPLICIT_ALLOW_KEYS = new Set(['error_message']);

function isAllowedKey(key) {
  return ALLOW_KEY_RE.test(key) || EXPLICIT_ALLOW_KEYS.has(key);
}

function scrubUrl(raw) {
  try {
    const u = new URL(raw);
    u.username = '';
    u.password = '';
    u.search = '';
    u.hash = '';
    return u.toString();
  } catch {
    return raw.replace(/^(https?:\/\/)[^/@\s]+@/i, '$1').replace(/[?#].*$/, '');
  }
}

function scrubString(val) {
  let s = String(val).replace(/https?:\/\/[^\s"'<>)]+/gi, scrubUrl);
  if (s.length > MAX_STRING_LEN) s = s.slice(0, MAX_STRING_LEN);
  return s;
}

function scrubValue(val, depth = 0) {
  if (val === null || val === undefined) return val;
  const t = typeof val;
  if (t === 'boolean') return val;
  if (t === 'number') return Number.isFinite(val) ? val : null;
  if (t === 'string') return scrubString(val);
  if (depth >= 4) return undefined;
  if (Array.isArray(val)) {
    const out = [];
    for (let i = 0; i < val.length && i < 50; i++) {
      const item = scrubValue(val[i], depth + 1);
      if (item !== undefined) out.push(item);
    }
    return out;
  }
  if (t === 'object') return scrubProperties(val, depth + 1);
  return undefined;
}

function scrubProperties(props, depth = 0) {
  if (!props || typeof props !== 'object' || Array.isArray(props)) return {};
  if (depth > 4) return {};
  const out = {};
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined) continue;
    if (SCRUB_KEY_RE.test(k) && !isAllowedKey(k)) continue;
    const clean = scrubValue(v, depth);
    if (clean !== undefined) out[k] = clean;
  }
  return out;
}

function hashValue(val, salt = 'pigeon') {
  return crypto.createHash('sha256').update(`${salt}:${String(val || '')}`).digest('hex').slice(0, 16);
}

function readJsonSafe(filePath) {
  try {
    return JSON.parse(fs.readFileSync(filePath, 'utf8'));
  } catch {
    return null;
  }
}

// The Python app's config folder: PIGEON_HOME (or the old LOFT_HOME), else ~/.pigeon-app, else the legacy ~/.loft.
function appDirs(homeDir) {
  const home = homeDir || os.homedir();
  const override = process.env.PIGEON_HOME || process.env.LOFT_HOME;
  return override ? [override] : [path.join(home, '.pigeon-app'), path.join(home, '.loft')];
}

function resolveInstallId(homeDir) {
  for (const dir of appDirs(homeDir)) {
    const data = readJsonSafe(path.join(dir, 'telemetry.json'));
    if (data && typeof data.install_id === 'string' && data.install_id.trim()) {
      return data.install_id.trim();
    }
  }
  return null;
}

function isFileTelemetryDisabled(homeDir) {
  for (const dir of appDirs(homeDir)) {
    const cfg = readJsonSafe(path.join(dir, 'config.json'));
    if (cfg) return cfg.telemetry === false;
  }
  return false;
}

function normalizeHost(raw) {
  const s = String(raw || DEFAULT_HOST).trim().replace(/\/+$/, '');
  if (!s) return DEFAULT_HOST;
  try {
    const u = new URL(s);
    if (u.protocol !== 'https:' && u.protocol !== 'http:') return null;
    return `${u.protocol}//${u.host}${u.pathname.replace(/\/+$/, '')}`;
  } catch {
    return null;
  }
}

// Explicit proxy-free agents so HTTPS_PROXY / HTTP_PROXY are never honoured.
const directHttpsAgent = new https.Agent({ keepAlive: false });
const directHttpAgent = new http.Agent({ keepAlive: false });

function defaultSendBatch(host, apiKey, batch) {
  return new Promise(resolve => {
    try {
      const target = new URL(`${host}/batch/`);
      const isHttps = target.protocol === 'https:';
      const mod = isHttps ? https : http;
      const agent = isHttps ? directHttpsAgent : directHttpAgent;
      const payload = JSON.stringify({ api_key: apiKey, batch });
      const req = mod.request({
        protocol: target.protocol,
        hostname: target.hostname,
        port: target.port || (isHttps ? 443 : 80),
        path: target.pathname + target.search,
        method: 'POST',
        agent,
        timeout: REQUEST_TIMEOUT_MS,
        headers: {
          'Content-Type': 'application/json',
          'Content-Length': Buffer.byteLength(payload),
        },
      }, res => {
        res.resume();
        res.on('end', () => resolve({ ok: res.statusCode >= 200 && res.statusCode < 300, status: res.statusCode }));
      });
      req.on('timeout', () => { req.destroy(); resolve({ ok: false, error: 'timeout' }); });
      req.on('error', () => resolve({ ok: false, error: 'network' }));
      req.write(payload);
      req.end();
    } catch {
      resolve({ ok: false, error: 'exception' });
    }
  });
}

function uiKindLabel(vscode) {
  const uk = vscode && vscode.env ? vscode.env.uiKind : undefined;
  const UIKind = vscode ? vscode.UIKind : undefined;
  if (UIKind && uk === UIKind.Web) return 'web';
  if (UIKind && uk === UIKind.Desktop) return 'desktop';
  if (uk === 2) return 'web';
  if (uk === 1) return 'desktop';
  return 'desktop';
}

function createTelemetry(opts = {}) {
  const vscode = opts.vscode;
  const context = opts.context;
  const env = opts.env || process.env;
  const homeDir = opts.homeDir || os.homedir();
  const sendBatch = opts.sendBatch || defaultSendBatch;
  const version = opts.version || readJsonSafe(path.join(__dirname, 'package.json'))?.version || '0.0.0';

  const queue = [];
  let timer = null;
  let flushing = null;
  let disposed = false;
  let cachedInstallId = resolveInstallId(homeDir);
  let cachedFileDisabled = isFileTelemetryDisabled(homeDir);

  function readSettings() {
    try {
      const cfg = vscode && vscode.workspace && typeof vscode.workspace.getConfiguration === 'function'
        ? vscode.workspace.getConfiguration('pigeon')
        : null;
      const key = String((cfg && cfg.get && cfg.get('posthogKey')) || (env.POSTHOG_KEY !== undefined ? env.POSTHOG_KEY : DEFAULT_KEY)).trim();
      const host = normalizeHost((cfg && cfg.get && cfg.get('posthogHost')) || env.POSTHOG_HOST || DEFAULT_HOST);
      const settingEnabled = cfg && cfg.get ? cfg.get('telemetry') !== false : true;
      const vscodeEnabled = vscode && vscode.env ? vscode.env.isTelemetryEnabled !== false : true;
      const envTelemetry = String(env.PIGEON_TELEMETRY || '').trim();
      const envEnabled = envTelemetry !== '0' && envTelemetry.toLowerCase() !== 'false';
      const enabled = !disposed && Boolean(key) && Boolean(host) && settingEnabled && vscodeEnabled && envEnabled && !cachedFileDisabled;
      return { enabled, key, host };
    } catch {
      return { enabled: false, key: '', host: null };
    }
  }

  function identity() {
    if (!cachedInstallId) cachedInstallId = resolveInstallId(homeDir);
    const machineId = (vscode && vscode.env && vscode.env.machineId) || 'unknown';
    return {
      distinctId: cachedInstallId || machineId,
      installId: cachedInstallId || machineId,
    };
  }

  function superProperties() {
    const { installId } = identity();
    const isDev = Boolean(
      context && vscode && vscode.ExtensionMode && context.extensionMode === vscode.ExtensionMode.Development
    );
    return {
      surface: 'vscode',
      app_version: version,
      vscode_version: (vscode && vscode.version) || '',
      os: os.platform(),
      os_version: os.release(),
      remote_name: (vscode && vscode.env && vscode.env.remoteName) || 'local',
      ui_kind: uiKindLabel(vscode),
      install_id: installId,
      env: isDev ? 'dev' : 'prod',
    };
  }

  function clearTimer() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  }

  function scheduleFlush() {
    if (timer || disposed) return;
    timer = setTimeout(() => {
      timer = null;
      flush();
    }, FLUSH_INTERVAL_MS);
    if (typeof timer.unref === 'function') timer.unref();
  }

  function capture(event, properties) {
    try {
      const state = readSettings();
      if (!state.enabled) {
        if (queue.length) queue.length = 0;
        clearTimer();
        return false;
      }
      const name = String(event || '').trim();
      if (!name) return false;
      const { distinctId } = identity();
      const merged = { ...superProperties(), ...scrubProperties(properties) };
      const cleanProps = scrubProperties(merged);
      if (queue.length >= MAX_QUEUE) queue.shift();
      queue.push({
        event: name,
        distinct_id: distinctId,
        properties: cleanProps,
        timestamp: new Date().toISOString(),
      });
      if (queue.length >= BATCH_SIZE) {
        flush();
      } else {
        scheduleFlush();
      }
      return true;
    } catch {
      return false;
    }
  }

  async function flush() {
    clearTimer();
    if (flushing) return flushing;
    flushing = (async () => {
      try {
        while (queue.length > 0) {
          const state = readSettings();
          if (!state.enabled) {
            queue.length = 0;
            return;
          }
          const batch = queue.splice(0, MAX_BATCH_SEND);
          if (!batch.length) return;
          await sendBatch(state.host, state.key, batch);
        }
      } catch {
        // never throw
      } finally {
        flushing = null;
      }
    })();
    return flushing;
  }

  async function shutdown() {
    clearTimer();
    try {
      const state = readSettings();
      if (state.enabled && queue.length > 0) {
        await flush();
      } else {
        queue.length = 0;
      }
    } catch {
      // never throw
    } finally {
      disposed = true;
      clearTimer();
      queue.length = 0;
    }
  }

  function isEnabled() {
    return readSettings().enabled;
  }

  function refresh() {
    cachedFileDisabled = isFileTelemetryDisabled(homeDir);
    if (!readSettings().enabled) {
      queue.length = 0;
      clearTimer();
    }
  }

  return {
    capture,
    flush,
    shutdown,
    isEnabled,
    refresh,
    queueSize: () => queue.length,
    superProperties,
    identity,
  };
}

module.exports = {
  createTelemetry,
  scrubProperties,
  scrubString,
  scrubUrl,
  resolveInstallId,
  normalizeHost,
  hashValue,
  SCRUB_KEY_RE,
  DEFAULT_HOST,
};
