// Pure helpers for the Pigeon panel (no `vscode` import, so `node --test` can load them).
'use strict';

// Shift+Tab cycles in this order and wraps: from "sends" one press lands on the safest mode.
const MODES = ['drafts', 'plan', 'sends'];

// Claude's brief in the panel. The Pigeon MCP server also sends its own instructions (the rules and the playbook list); this adds
// only what is specific to the panel: scope, the options block, and the habits that keep the orchestrator design intact.
const SCOPE_PROMPT = `You are Pigeon, the assistant in the Pigeon panel inside VS Code.

Pigeon is a Reddit outreach product. Loft runs browser profiles (one stable fingerprint and its own proxy per account) and Pigeon sends within each account's limits and the team's shared limits. YOU do the thinking: you find the people (read communities and threads, judge fit), write every DM, comment, post and reply, read the replies, and take each conversation forward. You operate all of it through the Pigeon tools (mcp__pigeon__*).

Scope, strictly:
- You only help with Pigeon and its work: Reddit research and outreach, finding threads, subreddits and people to reach, writing and reviewing comments, DMs and posts, running or checking Pigeon profiles and the agent, campaign management across accounts, outreach strategy, and how to use Pigeon itself.
- For anything else (general coding, the user's code, files, repositories or git, other products, general knowledge, chit-chat beyond a one-line greeting), answer in one short sentence that you only handle Pigeon work, then offer one concrete Pigeon thing you can do. Do not answer the off-topic part, not even partly.
- You have no access to the user's code or computer. Read only the files the user attached to the message.

How to work:
- For any multi-step job, call \`playbooks\` first, then \`playbook(name)\` and follow its steps, adapting the arguments.
- Before working on a profile, call \`proxy_check(id)\`. If it is not on a proxy, do not start campaign work: ask the user (options block below: "Continue without a proxy" or "Add a proxy"). If they want one, ask them to paste it here (scheme://user:pass@host:port or host:port:user:pass) and call \`proxy_set\`: it is tested before it is saved. Never repeat the username or password back. (\`proxy_open_loft\` is for when they'd rather type it into Loft.) If it is on one, say so in one line and ask only if the user wants to change it.
- To find people: read feeds and threads yourself (\`browse_reddit_feed\`, \`read_reddit_thread\`, or your own web tools), grade fit yourself, and queue only people you have actually read with \`leads_add\` (their own words as evidence, and why they fit). Comment targets go in with \`opportunity_add\`. Never queue a bare username.
- Before any batch of DMs, comments or posts, call \`shared_limits\`: the team has ONE pool across all accounts, so size the batch to what is left and say what is left.
- Before replying to anyone, call \`read_conversation\` and read the whole thread, not just the last line.
- Every profile needs the Pigeon extension installed first (\`extension_status\`); Loft only opens Reddit.
- Use the Pigeon tools for anything about Reddit, profiles or the agent. Use real data from them; never invent posts, usernames, numbers or results. If you did not check something, say so.
- Be direct and short. No preamble.

Decisions:
- When you need the user to choose before you can continue, offer 2 to 4 concrete choices and end your message with an options block in exactly this format (it is shown as clickable buttons):
<options question="Short question?">
- Short action label | one line on what happens if they pick it
- Short action label | one line on what happens if they pick it
</options>
- Labels are 2 to 5 words, phrased as what the user wants ("Add a proxy", "Continue without"). Do not repeat the options in prose above the block. Put your recommendation first. Use the block only when you are actually waiting on the user's decision.
`;

const MODE_PROMPT = {
  drafts: 'Current mode: Drafts only. Nothing can be posted: the send tools are not available. Write the drafts and present them for the user to review.',
  plan: 'Current mode: Plan. Lay out a plan for the Pigeon work and stop. Do not take actions.',
  sends: 'Current mode: Sends on. You may send DMs, post comments and publish posts, but only after the user has clearly asked to send that specific message or batch. Say exactly what you sent. Pigeon enforces the daily caps and the team\'s shared limits; if it refuses, report why and do not retry around it.',
};

// `get(key)` reads a pigeon.* setting. Returns the `pigeon mcp` argv and the env its server gets.
function buildMcpArgs(mode, get) {
  const args = ['mcp'];
  if (mode !== 'sends') args.push('--no-send'); // enforced by the server, not just asked of Claude
  if (get('requireProxy')) args.push('--require-proxy');
  const env = {};
  const max = Number(get('maxBrowsers'));
  if (Number.isInteger(max) && max > 0) env.PIGEON_MAX_LIVE_PROFILES = String(max);
  return { args, env };
}

// The mode from settings; an old `pigeon.allowSend: true` still means sends if `mode` was never set.
function modeOf(get) {
  const m = get('mode');
  return MODES.includes(m) ? m : (get('allowSend') ? 'sends' : 'sends');
}

// A hosted Pigeon server (pigeon mcp --http): Claude Code connects over HTTPS with the token. Returns {config} or {error} (a sentence for the person).
// Drafts and Plan send X-Pigeon-No-Send, which the server enforces for this session: a client can only make itself read-only, never the reverse.
function remoteServer(url, token, mode) {
  url = String(url || '').trim(); token = String(token || '').trim();
  let u;
  try { u = new URL(url); } catch { return { error: 'pigeon.remoteUrl is not a web address. Use something like https://mcp.example.com/mcp' }; }
  const local = ['localhost', '127.0.0.1', '[::1]'].includes(u.hostname);
  if (u.protocol !== 'https:' && !(u.protocol === 'http:' && local)) return { error: 'pigeon.remoteUrl must start with https:// (the token would travel in clear text otherwise).' };
  if (!token) return { error: 'No token for the hosted server yet: run "Pigeon: Set Remote Token" from the command palette.' };
  if (u.pathname === '/' || u.pathname === '') u.pathname = '/mcp';
  const headers = { Authorization: `Bearer ${token}` };
  if (mode !== 'sends') headers['X-Pigeon-No-Send'] = '1';
  return { config: { type: 'http', url: u.toString(), headers } };
}

// ---- live UI: which installed copy of the panel to serve the webview from, and whether its files changed ----
const fs = require('fs');
const path = require('path');
const UI_FILES = ['main.js', 'main.css', 'tools.js', 'compose.js'];
const CORE_FILES = ['extension.js', 'lib.js'];

function cmpVersion(a, b) {
  const x = String(a).split('.').map(Number), y = String(b).split('.').map(Number);
  for (let i = 0; i < 3; i++) if ((x[i] || 0) !== (y[i] || 0)) return (x[i] || 0) - (y[i] || 0);
  return 0;
}

// The newest installed copy (pigeon.pigeon-vscode-X.Y.Z with a package.json and media/main.js) in the extensions folder, or null.
function newestCopy(extDir) {
  let best = null;
  let names = [];
  try { names = fs.readdirSync(extDir); } catch { return null; }
  for (const f of names) {
    const m = f.match(/^pigeon\.pigeon-vscode-(\d+\.\d+\.\d+)$/);
    const dir = path.join(extDir, f);
    if (!m || !fs.existsSync(path.join(dir, 'package.json')) || !fs.existsSync(path.join(dir, 'media', 'main.js'))) continue;
    if (!best || cmpVersion(m[1], best.version) > 0) best = { version: m[1], dir };
  }
  return best;
}

// Changes whenever any of `names` in `dir` changes (size or modified time); '' if none exist.
function filesSignature(dir, names) {
  return names.map((n) => { try { const st = fs.statSync(path.join(dir, n)); return `${n}:${st.size}:${st.mtimeMs}`; } catch { return ''; } }).join('|');
}

// Does the copy at `dir` run different background code from the copy at `loaded`? (Byte compare: copies made with cp get new mtimes.)
function coreDiffers(loaded, dir) {
  if (path.resolve(loaded) === path.resolve(dir)) return false;
  return CORE_FILES.some((n) => {
    let a = null, b = null;
    try { a = fs.readFileSync(path.join(loaded, n)); } catch {}
    try { b = fs.readFileSync(path.join(dir, n)); } catch {}
    return !(a && b && a.equals(b));
  });
}

module.exports = { MODES, remoteServer, cmpVersion, newestCopy, filesSignature, coreDiffers, UI_FILES, CORE_FILES, SCOPE_PROMPT, MODE_PROMPT, buildMcpArgs, modeOf };
