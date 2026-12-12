// DeepSeek client (OpenAI-compatible). Docs: https://api-docs.deepseek.com/
import { getSettings } from './storage';
import { chatJsonWith, chatWith, setLlmTelemetry, type ChatOpts } from './llm-core';
import { classifyError, track } from './telemetry';

const ENDPOINT = 'https://api.deepseek.com/chat/completions';

import { LlmError } from './llm-error';
export { LlmError };

export type { ChatOpts };

setLlmTelemetry((ev) => {
  track('llm_call_finished', ev as unknown as Record<string, unknown>);
});

export async function chat(o: ChatOpts): Promise<string> {
  const s = await getSettings();
  if (!s.deepseekKey) throw new LlmError('Add your DeepSeek API key in Settings first.');
  return chatWith(s, o);
}

export async function chatJson<T>(o: Omit<ChatOpts, 'json'>): Promise<T> {
  const s = await getSettings();
  if (!s.deepseekKey) throw new LlmError('Add your DeepSeek API key in Settings first.');
  return chatJsonWith<T>(s, o);
}

/** "Test key": one tiny request, no retries, so the user gets a clear answer fast. */
export async function testKey(key: string, model: string): Promise<{ ok: boolean; status?: number; error?: string }> {
  if (!key) return { ok: false, error: 'No key entered' };
  const started = Date.now();
  try {
    const res = await fetch(ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${key}` },
      body: JSON.stringify({ model, stream: false, max_tokens: 1, thinking: { type: 'disabled' }, messages: [{ role: 'user', content: 'ping' }] }),
    });
    const duration_ms = Date.now() - started;
    if (res.ok) {
      track('llm_key_tested', { ok: true, model, status: res.status, duration_ms });
      return { ok: true };
    }
    track('llm_key_tested', { ok: false, model, status: res.status, duration_ms, error_kind: `http_${res.status}` });
    return { ok: false, status: res.status, error: `HTTP ${res.status}` };
  } catch (e) {
    track('llm_key_tested', { ok: false, model, duration_ms: Date.now() - started, ...classifyError(e) });
    return { ok: false, error: (e as Error).message };
  }
}
