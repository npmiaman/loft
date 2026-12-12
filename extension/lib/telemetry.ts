// Extension telemetry facade for all three surfaces (extension_bg, extension_panel, extension_content).
// Background owns the batcher and all network transport; panel and content script send events via chrome.runtime.sendMessage.
import { inLoft } from './loft';
import {
  classifyError,
  DEFAULT_POSTHOG_HOST,
  hashWithSalt,
  normalizePosthogHost,
  normalizeRedditUsername,
  scrubProperties,
  TelemetryBatcher,
  type Surface,
  type TelemetryConfig,
  type TelemetryEvent,
} from './telemetry-core';

export { classifyError, scrubProperties, type Surface };

const INSTALL_ID_KEY = 'ph_install_id';
const QUEUE_KEY = 'ph_queue';

// Pigeon's PostHog project. A project key (phc_) is write-only and made to ship in clients. WXT_POSTHOG_KEY overrides it at build
// time; an empty value turns analytics off.
const DEFAULT_POSTHOG_KEY = 'phc_Cw4bveTq7dzh8JLymRKChaihrDSQqXtoaNXGRdrFDA78';

function posthogKey(): string {
  try {
    const env = (import.meta as unknown as { env?: Record<string, string | undefined> }).env;
    const v = env?.WXT_POSTHOG_KEY;
    return (v === undefined ? DEFAULT_POSTHOG_KEY : v).trim();
  } catch {
    return DEFAULT_POSTHOG_KEY;
  }
}

function getEnvVar(name: string): string {
  try {
    const env = (import.meta as unknown as { env?: Record<string, string | undefined> }).env;
    return (env?.[name] ?? '').trim();
  } catch {
    return '';
  }
}

function getBrowserName(): 'chrome' | 'firefox' {
  try {
    const env = (import.meta as unknown as { env?: Record<string, string | undefined> }).env;
    if (env?.BROWSER === 'firefox') return 'firefox';
    if (typeof chrome !== 'undefined' && chrome.runtime?.getURL?.('').startsWith('moz-extension://')) return 'firefox';
    if (typeof navigator !== 'undefined' && /firefox/i.test(navigator.userAgent)) return 'firefox';
  } catch {
    // ignore
  }
  return 'chrome';
}

function getExtensionVersion(): string {
  try {
    if (typeof chrome !== 'undefined' && chrome.runtime?.getManifest) {
      return chrome.runtime.getManifest().version || '0.0.0';
    }
  } catch {
    // ignore
  }
  return '0.0.0';
}

function getEnvMode(): 'dev' | 'prod' {
  try {
    const env = (import.meta as unknown as { env?: Record<string, string | undefined> }).env;
    return env?.MODE === 'development' ? 'dev' : 'prod';
  } catch {
    return 'prod';
  }
}

function makeUuid(): string {
  try {
    if (typeof globalThis.crypto?.randomUUID === 'function') return globalThis.crypto.randomUUID();
  } catch {
    // fallback below
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
  });
}

let currentSurface: Surface = 'extension_bg';
let isBackground = false;
let cachedInstallId: string | null = null;
let cachedEnabled: boolean | null = null;
let cachedInLoft: boolean | null = null;
let batcher: TelemetryBatcher | null = null;
let storageListenerAttached = false;

export function setTelemetrySurface(surface: Surface): void {
  currentSurface = surface;
  ensureSettingsWatcher();
}

function ensureSettingsWatcher(): void {
  if (storageListenerAttached) return;
  if (typeof chrome === 'undefined' || !chrome.storage?.local || !chrome.storage?.onChanged) return;
  storageListenerAttached = true;
  try {
    chrome.storage.local.get('settings').then((r) => {
      const s = r?.settings as { telemetry?: boolean } | undefined;
      cachedEnabled = s?.telemetry !== false;
    }).catch(() => {});
    chrome.storage.onChanged.addListener((ch, area) => {
      if (area === 'local' && ch.settings) {
        const s = ch.settings.newValue as { telemetry?: boolean } | undefined;
        const next = s?.telemetry !== false;
        cachedEnabled = next;
        if (!next && batcher) void batcher.clear();
      }
    });
  } catch {
    // ignore
  }
}

export async function getInstallId(): Promise<string> {
  if (cachedInstallId) return cachedInstallId;
  try {
    if (typeof chrome !== 'undefined' && chrome.storage?.local) {
      const r = await chrome.storage.local.get(INSTALL_ID_KEY);
      const existing = r?.[INSTALL_ID_KEY];
      if (typeof existing === 'string' && existing) {
        cachedInstallId = existing;
        return existing;
      }
      const created = makeUuid();
      cachedInstallId = created;
      await chrome.storage.local.set({ [INSTALL_ID_KEY]: created }).catch(() => {});
      return created;
    }
  } catch {
    // ignore
  }
  cachedInstallId = makeUuid();
  return cachedInstallId;
}

export async function hashUser(username: string): Promise<string> {
  const norm = normalizeRedditUsername(username);
  if (!norm) return '';
  const salt = await getInstallId();
  return hashWithSalt(salt, norm);
}

export async function hashHost(urlOrHost: string): Promise<string> {
  const raw = (urlOrHost ?? '').trim();
  if (!raw) return '';
  let host = raw.toLowerCase();
  try {
    const withScheme = /^https?:\/\//i.test(raw) ? raw : `https://${raw}`;
    host = new URL(withScheme).hostname.toLowerCase();
  } catch {
    host = raw.replace(/^https?:\/\//i, '').split('/')[0]?.toLowerCase() ?? '';
  }
  if (!host) return '';
  const salt = await getInstallId();
  return hashWithSalt(salt, host);
}

async function getConfig(): Promise<TelemetryConfig> {
  if (cachedInLoft === null) {
    cachedInLoft = await inLoft().catch(() => false);
  }
  if (cachedEnabled === null) {
    try {
      if (typeof chrome !== 'undefined' && chrome.storage?.local) {
        const r = await chrome.storage.local.get('settings');
        const s = r?.settings as { telemetry?: boolean } | undefined;
        cachedEnabled = s?.telemetry !== false;
      } else {
        cachedEnabled = true;
      }
    } catch {
      cachedEnabled = true;
    }
  }
  const installId = await getInstallId();
  return {
    inLoft: cachedInLoft,
    enabled: cachedEnabled,
    posthogKey: posthogKey(),
    posthogHost: normalizePosthogHost(getEnvVar('WXT_POSTHOG_HOST') || DEFAULT_POSTHOG_HOST),
    installId,
    extensionVersion: getExtensionVersion(),
    browser: getBrowserName(),
    env: getEnvMode(),
  };
}

function createBackgroundBatcher(): TelemetryBatcher {
  return new TelemetryBatcher({
    getConfig,
    loadQueue: async () => {
      try {
        if (typeof chrome === 'undefined' || !chrome.storage?.local) return [];
        const r = await chrome.storage.local.get(QUEUE_KEY);
        return Array.isArray(r?.[QUEUE_KEY]) ? (r[QUEUE_KEY] as TelemetryEvent[]) : [];
      } catch {
        return [];
      }
    },
    saveQueue: async (q: TelemetryEvent[]) => {
      try {
        if (typeof chrome === 'undefined' || !chrome.storage?.local) return;
        await chrome.storage.local.set({ [QUEUE_KEY]: q });
      } catch {
        // ignore storage quota errors
      }
    },
  });
}

export function initBackgroundTelemetry(): void {
  isBackground = true;
  currentSurface = 'extension_bg';
  ensureSettingsWatcher();
  if (!batcher) {
    batcher = createBackgroundBatcher();
  }
  // Pre-warm config and flush any persisted events from an earlier run.
  void getConfig().then((cfg) => {
    if (!cfg.enabled) void batcher?.clear();
    else if (cfg.inLoft || cfg.posthogKey) void batcher?.flush();
  }).catch(() => {});
  try {
    if (typeof chrome !== 'undefined' && chrome.alarms) {
      chrome.alarms.create('ph-flush', { periodInMinutes: 1 });
    }
  } catch {
    // ignore
  }
}

export function flushBackgroundTelemetry(): Promise<void> {
  if (!batcher) return Promise.resolve();
  return batcher.flush();
}

export function handleTelemetryMessage(msg: unknown): void {
  try {
    const m = msg as { type?: string; event?: string; properties?: Record<string, unknown>; timestamp?: string; surface?: Surface } | null;
    if (!m || m.type !== 'ph' || typeof m.event !== 'string' || !m.event) return;
    if (!batcher) batcher = createBackgroundBatcher();
    const surface: Surface =
      m.surface === 'extension_panel' || m.surface === 'extension_content' || m.surface === 'extension_bg'
        ? m.surface
        : 'extension_panel';
    void batcher.enqueue({
      event: m.event,
      properties: m.properties,
      timestamp: m.timestamp,
      surface,
    });
  } catch {
    // never throw
  }
}

/**
 * Emit a product analytics event. Never throws, never blocks user actions.
 * In background: enqueues directly. In panel/content script: forwards to background via chrome.runtime.sendMessage.
 */
export function track(event: string, properties?: Record<string, unknown>, surfaceOverride?: Surface): void {
  try {
    if (!event) return;
    if (cachedEnabled === false) return;
    const surface = surfaceOverride ?? currentSurface;
    if (isBackground) {
      if (!batcher) batcher = createBackgroundBatcher();
      void batcher.enqueue({ event, properties, surface });
      return;
    }
    if (typeof chrome === 'undefined' || !chrome.runtime?.sendMessage) return;
    const cleanProps = scrubProperties(properties);
    void chrome.runtime.sendMessage({
      type: 'ph',
      event,
      properties: cleanProps,
      timestamp: new Date().toISOString(),
      surface,
    }).catch(() => {});
  } catch {
    // never throw
  }
}

/** Emit an event whose properties require async hashing (e.g. SHA-256 + install salt for usernames or URL hosts). */
export function trackAsync(
  event: string,
  buildProps: (h: { hashUser: typeof hashUser; hashHost: typeof hashHost }) => Promise<Record<string, unknown>> | Record<string, unknown>,
  surfaceOverride?: Surface,
): void {
  try {
    if (!event || cachedEnabled === false) return;
    void Promise.resolve()
      .then(() => buildProps({ hashUser, hashHost }))
      .then((props) => track(event, props, surfaceOverride))
      .catch(() => {});
  } catch {
    // never throw
  }
}
