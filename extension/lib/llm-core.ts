// DeepSeek client (OpenAI-compatible), with no browser or storage in it: used by the extension (llm.ts) and by the backend.
// Docs: https://api-docs.deepseek.com/
import { LlmError } from './llm-error';

const DEEPSEEK = 'https://api.deepseek.com/chat/completions';
const OPENROUTER = 'https://openrouter.ai/api/v1/chat/completions';
// The same DeepSeek models, by OpenRouter's names (checked against openrouter.ai/api/v1/models, Dec 2026).
const OPENROUTER_MODELS: Record<string, string> = { 'deepseek-flash': 'deepseek/deepseek-v4.1-flash', 'deepseek-v4-pro': 'deepseek/deepseek-v4-pro' };

// Pigeon's own model key, put in at build time (WXT_PIGEON_LLM_KEY in extension/.env.local, never committed): nobody has to bring
// a key. A key the person adds in Settings is used instead. Anyone with the built extension can read this key: fine on our own
// machines; before handing the build to others, move model calls behind a server that keeps it.
const env = ((import.meta as unknown as { env?: Record<string, string | undefined> }).env ?? {});
export const BUILTIN_KEY = (env.WXT_PIGEON_LLM_KEY ?? '').trim();
export const hasBuiltinKey = () => !!BUILTIN_KEY;
/** The key a call uses: the person's own if they added one, else Pigeon's. */
export const modelKeyOf = (s: { deepseekKey?: string }) => (s.deepseekKey ?? '').trim() || BUILTIN_KEY;
export const hasModel = (s: { deepseekKey?: string }) => !!modelKeyOf(s);

/** Where a key goes: OpenRouter keys (sk-or-...) to OpenRouter with its model names, anything else to DeepSeek. */
export function route(key: string, model: string): { url: string; model: string; openrouter: boolean; name: string } {
  if (key.startsWith('sk-or-')) return { url: OPENROUTER, model: OPENROUTER_MODELS[model] ?? model, openrouter: true, name: 'The model service' };
  return { url: DEEPSEEK, model, openrouter: false, name: 'DeepSeek' };
}

export interface ChatOpts {
  system: string;
  user: string;
  json?: boolean;
  maxTokens?: number;
  temperature?: number;
  /** Thinking is OFF unless asked for: it is slower and these tasks are mostly classification/writing. */
  thinking?: boolean;
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export async function chatWith(s: { deepseekKey: string; model: string }, o: ChatOpts): Promise<string> {
  const key = modelKeyOf(s);
  if (!key) throw new LlmError('No model key.');
  const r = route(key, s.model);
  const ENDPOINT = r.url;

  const body: Record<string, unknown> = {
    model: r.model,
    stream: false,
    max_tokens: o.maxTokens ?? 4000,
    // the same switch, in each service's own words
    ...(r.openrouter ? { reasoning: { enabled: !!o.thinking } } : { thinking: { type: o.thinking ? 'enabled' : 'disabled' } }),
    messages: [
      { role: 'system', content: o.system },
      { role: 'user', content: o.user },
    ],
  };
  if (o.json) body.response_format = { type: 'json_object' };
  // temperature is ignored (no error) in thinking mode, so only send it otherwise
  if (!o.thinking) body.temperature = o.temperature ?? (o.json ? 0.2 : 0.8);

  let lastErr: unknown;
  for (let attempt = 0; attempt < 4; attempt++) {
    try {
      const res = await fetch(ENDPOINT, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${key}`, ...(r.openrouter ? { 'X-Title': 'Pigeon' } : {}) },
        body: JSON.stringify(body),
      });
      if (res.status === 401) throw new LlmError(`${r.name} rejected the API key (401).`, 401);
      if (res.status === 402) throw new LlmError(`${r.name} account has insufficient balance (402).`, 402);
      if (res.status === 429 || res.status >= 500) {
        lastErr = new LlmError(`${r.name} ${res.status}`, res.status);
        await sleep(1500 * 2 ** attempt);
        continue;
      }
      if (!res.ok) throw new LlmError(`${r.name} ${res.status}: ${(await res.text()).slice(0, 300)}`, res.status);
      const data = await res.json();
      const content: string = data?.choices?.[0]?.message?.content ?? '';
      // JSON mode can return blank content when the model emits invalid JSON; retry.
      if (o.json && !content.trim()) {
        lastErr = new LlmError(`${r.name} returned empty JSON content`);
        continue;
      }
      return content;
    } catch (e) {
      if (e instanceof LlmError && e.status && e.status < 500 && e.status !== 429) throw e;
      lastErr = e;
      await sleep(1000 * 2 ** attempt);
    }
  }
  throw lastErr instanceof Error ? lastErr : new LlmError(`${r.name} request failed`);
}


export async function chatJsonWith<T>(s: { deepseekKey: string; model: string }, o: Omit<ChatOpts, 'json'>): Promise<T> {
  const text = await chatWith(s, { ...o, json: true });
  try {
    return JSON.parse(text) as T;
  } catch {
    const m = text.match(/\{[\s\S]*\}/);
    if (m) return JSON.parse(m[0]) as T;
    throw new LlmError('Could not parse JSON from DeepSeek: ' + text.slice(0, 200));
  }
}
