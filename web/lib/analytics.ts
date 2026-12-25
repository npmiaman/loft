"use client";

import { api } from "./api";

export type TelemetryConfig = {
  enabled: boolean;
  key: string | null;
  host: string;
  distinct_id: string;
  install_id: string;
  person?: Record<string, unknown> | null;
  groups?: { team?: string | { key: string; properties?: Record<string, unknown> } } | null;
  group_properties?: { team?: Record<string, unknown> } | null;
  super?: Record<string, unknown> | null;
  replay?: boolean;
  notice_seen?: boolean;
};

type PostHogClient = typeof import("posthog-js").default;

const SCRUB_KEY_RE =
  /(pass|secret|token|cookie|proxy_url|proxy$|key$|apikey|api_key|auth|fingerprint|invite|passphrase|text|body|content|message$|prompt|draft|html|username|email_body)/i;
const ALLOW_KEY_RE = /^(has_|is_)|(_count|_len|_ms)$|^error_message$/;
const MAX_STR_LEN = 200;
const MAX_QUEUE = 100;

let ph: PostHogClient | null = null;
let initialized = false;
let enabled = false;
let initPromise: Promise<boolean> | null = null;
let lastCfg: TelemetryConfig | null = null;
let lastPagePath: string | null = null;
let basePagePath: string | null = null;
let basePageProps: Record<string, unknown> | undefined = undefined;
let appMountMs: number | null = null;
let firstActionSent = false;
const pendingQueue: Array<() => void> = [];
const hashCache = new Map<string, string>();

function hasWindow(): boolean {
  return typeof window !== "undefined";
}

function scrubString(raw: string): string {
  let s = raw;
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(s)) {
    try {
      const u = new URL(s);
      u.username = "";
      u.password = "";
      u.search = "";
      s = u.toString();
    } catch {
      s = s.replace(/\/\/[^/@\s]+@/, "//").replace(/\?.*$/, "");
    }
  } else if (s.startsWith("/") && s.includes("?")) {
    s = s.split("?")[0] ?? s;
  }
  return s.length > MAX_STR_LEN ? s.slice(0, MAX_STR_LEN) : s;
}

function scrubValue(val: unknown, depth = 0): unknown {
  if (val === null || val === undefined) return val;
  if (typeof val === "string") return scrubString(val);
  if (typeof val === "number" || typeof val === "boolean") return val;
  if (depth >= 3) return undefined;
  if (Array.isArray(val)) {
    return val.slice(0, 50).map((item) => scrubValue(item, depth + 1)).filter((x) => x !== undefined);
  }
  if (typeof val === "object") {
    return scrubProps(val as Record<string, unknown>, depth + 1);
  }
  return undefined;
}

/**
 * Scrub event properties according to docs/ANALYTICS.md:
 * drop forbidden keys unless allow-listed, strip URL userinfo/query strings,
 * and truncate strings over 200 characters.
 */
export function scrubProps(props?: Record<string, unknown>, depth = 0): Record<string, unknown> {
  if (!props) return {};
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined) continue;
    if (!k.startsWith("$") && SCRUB_KEY_RE.test(k) && !ALLOW_KEY_RE.test(k)) continue;
    const cleaned = scrubValue(v, depth);
    if (cleaned !== undefined) out[k] = cleaned;
  }
  return out;
}

function registerIdentity(client: PostHogClient, cfg: TelemetryConfig) {
  client.register({
    ...(cfg.super ?? {}),
    ...(cfg.install_id ? { install_id: cfg.install_id } : {}),
    surface: "web",
  });

  if (cfg.distinct_id && (cfg.distinct_id.startsWith("u:") || (cfg.person && Object.keys(cfg.person).length > 0))) {
    client.identify(cfg.distinct_id, cfg.person ?? {});
  }

  const teamGroup = cfg.groups?.team;
  if (typeof teamGroup === "string" && teamGroup) {
    client.group("team", teamGroup, cfg.group_properties?.team);
  } else if (teamGroup && typeof teamGroup === "object" && teamGroup.key) {
    client.group("team", teamGroup.key, teamGroup.properties ?? cfg.group_properties?.team);
  }
}

function flushQueue() {
  while (pendingQueue.length > 0) {
    const fn = pendingQueue.shift();
    try { fn?.(); } catch { /* analytics must never throw */ }
  }
}

function clearQueue() {
  pendingQueue.length = 0;
}

function enqueueOrRun(fn: () => void) {
  if (!hasWindow()) return;
  if (initialized) {
    if (!enabled || !ph) return;
    try { fn(); } catch { /* analytics must never throw */ }
    return;
  }
  if (initPromise && pendingQueue.length < MAX_QUEUE) {
    pendingQueue.push(fn);
  }
}

async function fetchConfig(): Promise<TelemetryConfig | null> {
  try {
    return await api<TelemetryConfig>("GET", "/telemetry/config");
  } catch {
    return null;
  }
}

/**
 * Initialise PostHog once from /api/telemetry/config.
 * If disabled or no key is configured, posthog-js is not loaded and all calls are no-ops.
 */
export function initAnalytics(force = false): Promise<boolean> {
  if (!hasWindow()) return Promise.resolve(false);
  if (appMountMs === null) appMountMs = performance.now();
  if (!force && initPromise) return initPromise;

  initPromise = (async () => {
    try {
      const cfg = await fetchConfig();
      lastCfg = cfg;
      if (!cfg || !cfg.enabled || !cfg.key) {
        enabled = false;
        initialized = true;
        clearQueue();
        return false;
      }

      if (!ph) {
        const mod = await import("posthog-js");
        ph = mod.default;
      }

      if (!ph.__loaded) {
        ph.init(cfg.key, {
          // Through the desktop app (/ingest), which forwards to PostHog: ad blockers drop requests to posthog.com.
          api_host: "/ingest",
          ui_host: (cfg.host || "https://us.i.posthog.com").replace(".i.posthog.com", ".posthog.com"),
          person_profiles: "always",
          autocapture: true,
          capture_pageview: false,
          capture_pageleave: true,
          capture_exceptions: true,
          capture_performance: true,
          session_recording: {
            maskAllInputs: true,
            maskTextSelector: "[data-ph-mask]",
          },
          disable_session_recording: cfg.replay === false,
          bootstrap: cfg.distinct_id ? { distinctID: cfg.distinct_id } : undefined,
          before_send: (cr) => {
            if (!cr) return null;
            if (cr.properties) {
              const p = cr.properties;
              if (typeof p.$current_url === "string") p.$current_url = scrubString(p.$current_url);
              if (typeof p.$referrer === "string") p.$referrer = scrubString(p.$referrer);
              if ("$el_text" in p) delete p.$el_text;
              for (const k of Object.keys(p)) {
                if (!k.startsWith("$") && SCRUB_KEY_RE.test(k) && !ALLOW_KEY_RE.test(k)) {
                  delete p[k];
                }
              }
            }
            return cr;
          },
        });
      }

      registerIdentity(ph, cfg);
      if (ph.has_opted_out_capturing()) {
        ph.opt_in_capturing();
      }
      enabled = true;
      initialized = true;
      flushQueue();
      return true;
    } catch {
      enabled = false;
      initialized = true;
      clearQueue();
      return false;
    }
  })();

  return initPromise;
}

/** Refresh person, group and super properties after login or team switch. */
export async function refreshAnalyticsIdentity(): Promise<void> {
  if (!hasWindow()) return;
  try {
    if (!initialized) {
      await initAnalytics();
      return;
    }
    if (!enabled || !ph) return;
    const cfg = await fetchConfig();
    if (!cfg || !cfg.enabled || !cfg.key) return;
    lastCfg = cfg;
    registerIdentity(ph, cfg);
  } catch { /* analytics must never throw */ }
}

/** Reset PostHog identity on logout and restore anonymous super properties. */
export async function resetAnalytics(): Promise<void> {
  if (!hasWindow()) return;
  try {
    lastPagePath = null;
    basePagePath = null;
    basePageProps = undefined;
    if (!ph) return;
    ph.reset();
    const cfg = await fetchConfig();
    if (cfg) {
      lastCfg = cfg;
      ph.register({
        ...(cfg.super ?? {}),
        ...(cfg.install_id ? { install_id: cfg.install_id } : {}),
        surface: "web",
      });
    }
  } catch { /* analytics must never throw */ }
}

/** Read the current telemetry config state for the Settings toggle. */
export async function getAnalyticsStatus(): Promise<{ enabled: boolean; has_key: boolean }> {
  const cfg = await fetchConfig();
  if (cfg) lastCfg = cfg;
  return {
    enabled: !!cfg?.enabled,
    has_key: !!cfg?.key,
  };
}

/** Persist the user's opt-in/out choice and update PostHog immediately. */
export async function setAnalyticsOpt(next: boolean): Promise<{ ok: boolean; enabled: boolean; has_key: boolean }> {
  try {
    await api("POST", "/telemetry/opt", { enabled: next });
  } catch {
    return { ok: false, enabled, has_key: !!lastCfg?.key };
  }

  if (!next) {
    enabled = false;
    initialized = true;
    clearQueue();
    try { ph?.opt_out_capturing(); } catch { /* ignore */ }
    return { ok: true, enabled: false, has_key: !!lastCfg?.key };
  }

  const ready = await initAnalytics(true);
  if (ready && ph) {
    try { ph.opt_in_capturing(); } catch { /* ignore */ }
  }
  return { ok: true, enabled: ready, has_key: !!lastCfg?.key };
}

/** True when analytics is on and the person hasn't yet seen the first-run notice (session replay waits for it). */
export async function needsAnalyticsNotice(): Promise<boolean> {
  await initAnalytics();
  return !!(enabled && lastCfg && !lastCfg.notice_seen);
}

/** The first-run notice was dismissed: remember it and start session replay (inputs stay masked). */
export async function acknowledgeAnalyticsNotice(): Promise<void> {
  try {
    await api("POST", "/telemetry/notice");
    if (lastCfg) lastCfg.notice_seen = true;
    if (enabled && ph) ph.startSessionRecording();
  } catch { /* analytics must never throw */ }
}

export function isAnalyticsEnabled(): boolean {
  return enabled;
}

/** Capture an explicit product analytics event with property scrubbing. */
export function track(event: string, props?: Record<string, unknown>): void {
  const cleaned = scrubProps(props);
  enqueueOrRun(() => {
    ph?.capture(event, cleaned);
  });
}

/** Capture a synthetic $pageview for the active screen, tab, drawer or modal. */
export function page(path: string, props?: Record<string, unknown>): void {
  if (!hasWindow()) return;
  const norm = path.startsWith("/") ? path : `/${path}`;
  if (norm === lastPagePath) return;
  lastPagePath = norm;
  const cleaned = scrubProps(props);
  enqueueOrRun(() => {
    const url = `${window.location.origin}${norm}`;
    ph?.capture("$pageview", {
      $current_url: url,
      $pathname: norm,
      screen: norm,
      ...cleaned,
    });
  });
}

/** Remember the current underlying dashboard route and capture its $pageview. */
export function setBasePage(path: string, props?: Record<string, unknown>): void {
  basePagePath = path.startsWith("/") ? path : `/${path}`;
  basePageProps = props;
  page(basePagePath, props);
}

/** Restore the underlying dashboard route's $pageview when a drawer or modal closes. */
export function restoreBasePage(): void {
  if (basePagePath) page(basePagePath, basePageProps);
}

/** Record time-to-first-action once per page load. */
export function trackFirstAction(action: string): void {
  if (!hasWindow() || firstActionSent) return;
  firstActionSent = true;
  const base = appMountMs ?? 0;
  const duration_ms = Math.max(0, Math.round(performance.now() - base));
  track("ui_first_action", { action, duration_ms });
}

/** Deterministic salted SHA-256 hash prefix for Reddit usernames so raw handles are never sent. */
export async function hashValue(raw: string): Promise<string> {
  const key = raw.trim().toLowerCase();
  const cached = hashCache.get(key);
  if (cached) return cached;
  try {
    if (typeof crypto !== "undefined" && crypto.subtle) {
      const data = new TextEncoder().encode(`pigeon-analytics-v1:${key}`);
      const buf = await crypto.subtle.digest("SHA-256", data);
      const hex = Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("").slice(0, 16);
      hashCache.set(key, hex);
      return hex;
    }
  } catch { /* fall back below */ }
  let h = 2166136261;
  for (let i = 0; i < key.length; i++) {
    h ^= key.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  const hex = (h >>> 0).toString(16).padStart(8, "0");
  hashCache.set(key, hex);
  return hex;
}
