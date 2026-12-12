// Pure PostHog telemetry helpers: property scrubber, error classifier, hashing, and batch transport.
// Zero browser/chrome globals here so this can run and be unit-tested in Node (tsx) as well as MV3 contexts.

export type Surface = 'extension_panel' | 'extension_bg' | 'extension_content';

export const DEFAULT_POSTHOG_HOST = 'https://us.i.posthog.com';
export const LOFT_TELEMETRY_URL = 'http://127.0.0.1:4410/api/telemetry';
export const MAX_BATCH_SIZE = 200;
export const MAX_QUEUE_SIZE = 2000;
export const MAX_STRING_LEN = 200;

/**
 * Binding scrubber rule from docs/ANALYTICS.md:
 * Drop any property whose key matches this pattern unless it is in the explicit allow-list.
 */
export const SCRUB_DROP_RE =
  /(pass|secret|token|cookie|proxy_url|proxy$|key$|apikey|api_key|auth|fingerprint|invite|passphrase|text|body|content|message$|prompt|draft|html|username|email_body)/i;

export const SCRUB_ALLOW_RE = /^(has_|is_)|(_count|_len|_ms)$/;

const EXPLICIT_ALLOW_KEYS = new Set(['error_message']);

export interface TelemetryEvent {
  event: string;
  properties: Record<string, unknown>;
  timestamp: string;
}

export interface TelemetryConfig {
  inLoft: boolean;
  enabled: boolean;
  posthogKey: string;
  posthogHost: string;
  installId: string;
  extensionVersion: string;
  browser: 'chrome' | 'firefox';
  env: 'dev' | 'prod';
}

export interface BatcherDeps {
  getConfig: () => Promise<TelemetryConfig> | TelemetryConfig;
  loadQueue: () => Promise<TelemetryEvent[]>;
  saveQueue: (q: TelemetryEvent[]) => Promise<void>;
  fetchFn?: typeof fetch;
}

/** Strip userinfo and query strings from any URL found in a string. */
export function stripUrls(input: string): string {
  return input.replace(/https?:\/\/[^\s"'<>]+/gi, (raw) => {
    try {
      const u = new URL(raw);
      u.username = '';
      u.password = '';
      u.search = '';
      return u.toString();
    } catch {
      return raw
        .replace(/^(https?:\/\/)[^/@\s]+@/i, '$1')
        .replace(/\?[^\s#]*/, '');
    }
  });
}

/** Scrub sensitive tokens/usernames/URLs from a string value and cap at 200 chars. */
export function scrubString(input: string): string {
  const cleaned = stripUrls(input)
    .replace(/\bsk-[A-Za-z0-9_-]{8,}\b/g, '[redacted]')
    .replace(/\bBearer\s+[A-Za-z0-9._-]{8,}/gi, 'Bearer [redacted]')
    .replace(/\bu\/[A-Za-z0-9_-]{2,}/gi, 'u/[redacted]');
  return cleaned.length > MAX_STRING_LEN ? cleaned.slice(0, MAX_STRING_LEN) : cleaned;
}

function scrubValue(val: unknown, depth: number): unknown {
  if (val === null || val === undefined) return undefined;
  if (typeof val === 'boolean') return val;
  if (typeof val === 'number') return Number.isFinite(val) ? val : undefined;
  if (typeof val === 'string') return scrubString(val);
  if (depth >= 4) return undefined;
  if (Array.isArray(val)) {
    return val
      .slice(0, 50)
      .map((item) => scrubValue(item, depth + 1))
      .filter((x) => x !== undefined);
  }
  if (typeof val === 'object') {
    return scrubProperties(val as Record<string, unknown>, depth + 1);
  }
  return undefined;
}

/**
 * Scrub an event properties object according to docs/ANALYTICS.md.
 * Drops forbidden keys unless allow-listed, truncates strings > 200 chars, and strips URL userinfo/query strings.
 */
export function scrubProperties(
  props: Record<string, unknown> | undefined | null,
  depth = 0,
): Record<string, unknown> {
  if (!props || typeof props !== 'object') return {};
  const out: Record<string, unknown> = {};
  for (const [key, raw] of Object.entries(props)) {
    const allowed = SCRUB_ALLOW_RE.test(key) || EXPLICIT_ALLOW_KEYS.has(key);
    if (!allowed && SCRUB_DROP_RE.test(key)) continue;
    const clean = scrubValue(raw, depth);
    if (clean !== undefined) out[key] = clean;
  }
  return out;
}

/** Extract a short, safe error_kind and scrubbed error_message from any thrown value. */
export function classifyError(err: unknown): { error_kind: string; error_message: string } {
  const rawMsg =
    err instanceof Error
      ? err.message
      : typeof err === 'string'
        ? err
        : String((err as { message?: unknown })?.message ?? err ?? 'Unknown error');
  const status = (err as { status?: unknown })?.status;
  let error_kind = err instanceof Error && err.name && err.name !== 'Error' ? err.name : 'error';
  if (typeof status === 'number' && status > 0) error_kind = `http_${status}`;
  else if (/rate.?limit|429/i.test(rawMsg)) error_kind = 'rate_limit';
  else if (/captcha/i.test(rawMsg)) error_kind = 'captcha';
  else if (/timeout|timed out/i.test(rawMsg)) error_kind = 'timeout';
  else if (/abort/i.test(rawMsg)) error_kind = 'aborted';
  else if (/permission|denied/i.test(rawMsg)) error_kind = 'permission_denied';
  else if (/network|fetch|reach|connect/i.test(rawMsg)) error_kind = 'network_error';
  return {
    error_kind: error_kind.slice(0, 60),
    error_message: scrubString(rawMsg),
  };
}

/** Compute SHA-256 hex digest (first 32 hex chars = 128 bits). Never throws. */
export async function sha256Hex(input: string): Promise<string> {
  try {
    const subtle = globalThis.crypto?.subtle;
    if (!subtle) return '';
    const bytes = new TextEncoder().encode(input);
    const buf = await subtle.digest('SHA-256', bytes);
    const arr = Array.from(new Uint8Array(buf));
    return arr.map((b) => b.toString(16).padStart(2, '0')).join('').slice(0, 32);
  } catch {
    return '';
  }
}

export function normalizeRedditUsername(username: string): string {
  return username.trim().replace(/^\/?u\//i, '').toLowerCase();
}

export async function hashWithSalt(salt: string, value: string): Promise<string> {
  if (!value) return '';
  return sha256Hex(`${salt}:${value}`);
}

export function normalizePosthogHost(host: string | undefined): string {
  const raw = (host ?? '').trim().replace(/\/+$/, '');
  return raw || DEFAULT_POSTHOG_HOST;
}

/**
 * Pure batch queue & transport used by the background service worker and unit tests.
 * Never throws; never contacts PostHog in Loft mode; no-ops in store mode when no key is configured.
 */
export class TelemetryBatcher {
  private queue: TelemetryEvent[] = [];
  private loaded = false;
  private flushing: Promise<void> | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;

  constructor(private deps: BatcherDeps) {}

  private async ensureLoaded() {
    if (this.loaded) return;
    this.loaded = true;
    try {
      const saved = await this.deps.loadQueue();
      if (Array.isArray(saved) && saved.length) {
        this.queue = [...saved, ...this.queue].slice(-MAX_QUEUE_SIZE);
      }
    } catch {
      // never throw from analytics
    }
  }

  private scheduleFlush() {
    if (this.timer !== null) return;
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.flush();
    }, 5000);
  }

  private clearTimer() {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }

  async clear(): Promise<void> {
    this.clearTimer();
    this.queue = [];
    this.loaded = true;
    try {
      await this.deps.saveQueue([]);
    } catch {
      // ignore
    }
  }

  async enqueue(input: {
    event: string;
    properties?: Record<string, unknown>;
    timestamp?: string;
    surface: Surface;
  }): Promise<void> {
    try {
      const cfg = await this.deps.getConfig();
      if (!cfg.enabled) return;
      if (!cfg.inLoft && !cfg.posthogKey) return;

      await this.ensureLoaded();
      const props = scrubProperties({
        surface: input.surface,
        extension_version: cfg.extensionVersion,
        app_version: cfg.extensionVersion,
        browser: cfg.browser,
        install_id: cfg.installId,
        in_loft: cfg.inLoft,
        env: cfg.env,
        ...(cfg.inLoft ? {} : { distinct_id: cfg.installId }),
        ...input.properties,
      });
      this.queue.push({
        event: scrubString(input.event),
        properties: props,
        timestamp: input.timestamp || new Date().toISOString(),
      });
      if (this.queue.length > MAX_QUEUE_SIZE) {
        this.queue = this.queue.slice(-MAX_QUEUE_SIZE);
      }
      if (this.queue.length >= 25) {
        this.clearTimer();
        void this.flush();
      } else {
        void Promise.resolve(this.deps.saveQueue(this.queue)).catch(() => {});
        this.scheduleFlush();
      }
    } catch {
      // never throw
    }
  }

  async flush(): Promise<void> {
    if (this.flushing) return this.flushing;
    this.flushing = this.doFlush().finally(() => {
      this.flushing = null;
    });
    return this.flushing;
  }

  private async doFlush(): Promise<void> {
    try {
      this.clearTimer();
      const cfg = await this.deps.getConfig();
      if (!cfg.enabled) {
        if (this.queue.length) await this.clear();
        return;
      }
      if (!cfg.inLoft && !cfg.posthogKey) {
        this.queue = [];
        return;
      }
      await this.ensureLoaded();
      if (!this.queue.length) return;

      const fetchFn = this.deps.fetchFn ?? globalThis.fetch;
      if (typeof fetchFn !== 'function') return;

      while (this.queue.length > 0) {
        const batch = this.queue.slice(0, MAX_BATCH_SIZE);
        let ok = false;
        let retryable = false;

        if (cfg.inLoft) {
          try {
            const res = await fetchFn(LOFT_TELEMETRY_URL, {
              method: 'POST',
              headers: {
                'Content-Type': 'application/json',
                'X-Pigeon': '1',
              },
              body: JSON.stringify({
                events: batch.map((e) => ({
                  event: e.event,
                  properties: e.properties,
                  timestamp: e.timestamp,
                })),
              }),
            });
            if (res.ok) ok = true;
            else retryable = true; // desktop app may be starting up or momentarily busy; never drop Loft telemetry silently or fall back to PostHog
          } catch {
            retryable = true;
          }
        } else {
          const host = normalizePosthogHost(cfg.posthogHost);
          try {
            const res = await fetchFn(`${host}/batch/`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                api_key: cfg.posthogKey,
                batch: batch.map((e) => ({
                  event: e.event,
                  properties: { distinct_id: cfg.installId, ...e.properties },
                  timestamp: e.timestamp,
                })),
              }),
            });
            if (res.ok) ok = true;
            else if (res.status >= 500 || res.status === 429) retryable = true;
          } catch {
            retryable = true;
          }
        }

        if (ok) {
          this.queue = this.queue.slice(batch.length);
          await this.deps.saveQueue(this.queue);
        } else if (retryable) {
          await this.deps.saveQueue(this.queue.slice(-MAX_QUEUE_SIZE));
          break;
        } else {
          // Non-retryable 4xx from PostHog: drop this bad batch so remaining events aren't blocked.
          this.queue = this.queue.slice(batch.length);
          await this.deps.saveQueue(this.queue);
        }
      }
    } catch {
      // never throw
    }
  }

  getQueueLength(): number {
    return this.queue.length;
  }
}
