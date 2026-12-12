// DeepSeek client (OpenAI-compatible), with no browser or storage in it: used by the extension (llm.ts) and by the backend.
// Docs: https://api-docs.deepseek.com/
import { LlmError } from './llm-error';

const ENDPOINT = 'https://api.deepseek.com/chat/completions';

export interface ChatOpts {
  system: string;
  user: string;
  json?: boolean;
  maxTokens?: number;
  temperature?: number;
  /** Thinking is OFF unless asked for: it is slower and these tasks are mostly classification/writing. */
  thinking?: boolean;
}

export interface LlmTelemetryEvent {
  model: string;
  ok: boolean;
  duration_ms: number;
  is_json: boolean;
  thinking: boolean;
  attempts_count: number;
  status?: number;
  prompt_tokens?: number;
  completion_tokens?: number;
  total_tokens?: number;
  error_kind?: string;
}

let onLlmTelemetry: ((ev: LlmTelemetryEvent) => void) | null = null;
export function setLlmTelemetry(fn: ((ev: LlmTelemetryEvent) => void) | null): void {
  onLlmTelemetry = fn;
}
function emitLlm(ev: LlmTelemetryEvent): void {
  try {
    onLlmTelemetry?.(ev);
  } catch {
    // never throw
  }
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export async function chatWith(s: { deepseekKey: string; model: string }, o: ChatOpts): Promise<string> {
  if (!s.deepseekKey) throw new LlmError('No DeepSeek API key.');

  const started = Date.now();
  const body: Record<string, unknown> = {
    model: s.model,
    stream: false,
    max_tokens: o.maxTokens ?? 4000,
    thinking: { type: o.thinking ? 'enabled' : 'disabled' },
    messages: [
      { role: 'system', content: o.system },
      { role: 'user', content: o.user },
    ],
  };
  if (o.json) body.response_format = { type: 'json_object' };
  // temperature is ignored (no error) in thinking mode, so only send it otherwise
  if (!o.thinking) body.temperature = o.temperature ?? (o.json ? 0.2 : 0.8);

  let lastErr: unknown;
  let lastStatus: number | undefined;
  let attempts = 0;
  try {
    for (let attempt = 0; attempt < 4; attempt++) {
      attempts = attempt + 1;
      try {
        const res = await fetch(ENDPOINT, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${s.deepseekKey}` },
          body: JSON.stringify(body),
        });
        lastStatus = res.status;
        if (res.status === 401) throw new LlmError('DeepSeek rejected the API key (401).', 401);
        if (res.status === 402) throw new LlmError('DeepSeek account has insufficient balance (402).', 402);
        if (res.status === 429 || res.status >= 500) {
          lastErr = new LlmError(`DeepSeek ${res.status}`, res.status);
          await sleep(1500 * 2 ** attempt);
          continue;
        }
        if (!res.ok) throw new LlmError(`DeepSeek ${res.status}: ${(await res.text()).slice(0, 300)}`, res.status);
        const data = await res.json();
        const content: string = data?.choices?.[0]?.message?.content ?? '';
        // JSON mode can return blank content when the model emits invalid JSON; retry.
        if (o.json && !content.trim()) {
          lastErr = new LlmError('DeepSeek returned empty JSON content');
          continue;
        }
        const usage = data?.usage as { prompt_tokens?: number; completion_tokens?: number; total_tokens?: number } | undefined;
        emitLlm({
          model: s.model,
          ok: true,
          duration_ms: Date.now() - started,
          is_json: !!o.json,
          thinking: !!o.thinking,
          attempts_count: attempts,
          status: res.status,
          prompt_tokens: typeof usage?.prompt_tokens === 'number' ? usage.prompt_tokens : undefined,
          completion_tokens: typeof usage?.completion_tokens === 'number' ? usage.completion_tokens : undefined,
          total_tokens: typeof usage?.total_tokens === 'number' ? usage.total_tokens : undefined,
        });
        return content;
      } catch (e) {
        if (e instanceof LlmError && e.status && e.status < 500 && e.status !== 429) throw e;
        lastErr = e;
        await sleep(1000 * 2 ** attempt);
      }
    }
    throw lastErr instanceof Error ? lastErr : new LlmError('DeepSeek request failed');
  } catch (e) {
    const st = e instanceof LlmError ? e.status : lastStatus;
    emitLlm({
      model: s.model,
      ok: false,
      duration_ms: Date.now() - started,
      is_json: !!o.json,
      thinking: !!o.thinking,
      attempts_count: attempts || 1,
      status: st,
      error_kind: st ? `http_${st}` : (e instanceof LlmError ? 'llm_error' : 'network_error'),
    });
    throw e;
  }
}


export async function chatJsonWith<T>(s: { deepseekKey: string; model: string }, o: Omit<ChatOpts, 'json'>): Promise<T> {
  const text = await chatWith(s, { ...o, json: true });
  try {
    return JSON.parse(text) as T;
  } catch {
    const m = text.match(/\{[\s\S]*\}/);
    if (m) return JSON.parse(m[0]) as T;
    emitLlm({
      model: s.model,
      ok: false,
      duration_ms: 0,
      is_json: true,
      thinking: !!o.thinking,
      attempts_count: 1,
      error_kind: 'json_parse_error',
    });
    throw new LlmError('Could not parse JSON from DeepSeek: ' + text.slice(0, 200));
  }
}
