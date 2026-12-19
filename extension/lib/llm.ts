// DeepSeek client (OpenAI-compatible). Docs: https://api-docs.deepseek.com/
import { getSettings } from './storage';
import { chatJsonWith, chatWith, hasModel, route, type ChatOpts } from './llm-core';


import { LlmError } from './llm-error';
export { LlmError };

export type { ChatOpts };

export async function chat(o: ChatOpts): Promise<string> {
  const s = await getSettings();
  if (!hasModel(s)) throw new LlmError('Add a model key in Settings first.');
  return chatWith(s, o);
}

export async function chatJson<T>(o: Omit<ChatOpts, 'json'>): Promise<T> {
  const s = await getSettings();
  if (!hasModel(s)) throw new LlmError('Add a model key in Settings first.');
  return chatJsonWith<T>(s, o);
}

/** "Test key": one tiny request, no retries, so the user gets a clear answer fast. */
export async function testKey(key: string, model: string): Promise<{ ok: boolean; status?: number; error?: string }> {
  if (!key) return { ok: false, error: 'No key entered' };
  try {
    const r = route(key, model);
    const res = await fetch(r.url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${key}` },
      body: JSON.stringify({ model: r.model, stream: false, max_tokens: 1, ...(r.openrouter ? {} : { thinking: { type: 'disabled' } }), messages: [{ role: 'user', content: 'ping' }] }),
    });
    if (res.ok) return { ok: true };
    return { ok: false, status: res.status, error: `HTTP ${res.status}` };
  } catch (e) {
    return { ok: false, error: (e as Error).message };
  }
}
