// Pigeon for VS Code: chat panels that drive the Claude Code CLI with the Pigeon MCP server attached.
// No build step. Each turn runs `claude -p --output-format stream-json`, resuming the chat's session id, and
// forwards the event stream to the webview, which renders it in Pigeon's own UI.
//
//   Store    – every chat on disk (globalStorage/chats/<id>.json + index.json), so history survives closed tabs and restarts
//   Chat     – one conversation: its Claude session id, its event log, and its own `claude` process. Chats run in parallel.
//   Binding  – one webview (an editor tab or the sidebar) and the chat it is showing right now. Switching chats rebinds it.
const vscode = require('vscode');
const cp = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');
const http = require('http');

const cfg = () => vscode.workspace.getConfiguration('pigeon');
const lib = require('./lib');
const compose = require('./media/compose');
const { SCOPE_PROMPT, MODE_PROMPT, MODES } = lib;

// Claude runs in its own empty folder so it never sees the user's repo, git status or CLAUDE.md files.
const RUN_DIR = path.join(os.tmpdir(), 'pigeon-chat');

// A folder attached as context: the files in it (relative, capped), so Claude knows what there is to Read.
const SKIP_DIRS = new Set(['node_modules', '.git', '.venv', 'dist', '.output', '__pycache__', '.wxt']);
function folderListing(dir, cap = 80) {
  const out = [];
  (function walk(d, rel) {
    let ents = [];
    try { ents = fs.readdirSync(d, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name)); } catch { return; }
    for (const e of ents) {
      if (out.length >= cap) return;
      if (e.isDirectory()) { if (!SKIP_DIRS.has(e.name)) walk(path.join(d, e.name), rel + e.name + '/'); } else out.push(rel + e.name);
    }
  })(dir, '');
  if (out.length >= cap) out.push('… (more files not listed)');
  return out;
}

function resolvePigeon(dir) {
  const set = cfg().get('command');
  if (set) return set;
  for (const p of [path.join(dir, '.venv', 'bin', 'pigeon'), path.join(dir, 'loft', '.venv', 'bin', 'pigeon')]) if (fs.existsSync(p)) return p;
  return 'pigeon';
}
const workspaceDir = () => vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || os.homedir();
const mode = () => lib.modeOf(k => cfg().get(k));
const VERSION = require('./package.json').version;
const uiState = running => ({ type: 'state', v: served.version, running, mode: mode(), model: cfg().get('model') || '' });

// ---------------------------------------------------------------------------------------------------------------------
class Store {
  constructor(dir) {
    this.dir = dir;
    fs.mkdirSync(dir, { recursive: true });
    this.indexPath = path.join(dir, 'index.json');
    this.index = new Map();
    try { for (const m of JSON.parse(fs.readFileSync(this.indexPath, 'utf8'))) this.index.set(m.id, m); } catch { /* first run */ }
    this.timers = new Map();
  }
  file(id) { return path.join(this.dir, `${id}.json`); }
  load(id) {
    try { return JSON.parse(fs.readFileSync(this.file(id), 'utf8')).log || []; } catch { return []; }
  }
  save(chat, now) { // debounced per chat; `now` flushes immediately (end of turn, deactivate)
    if (!chat.meta.title) return; // a chat joins history once it has a first message
    this.index.set(chat.id, chat.meta);
    clearTimeout(this.timers.get(chat.id));
    const write = () => {
      this.timers.delete(chat.id);
      fs.writeFileSync(this.file(chat.id), JSON.stringify({ meta: chat.meta, log: chat.log }));
      fs.writeFileSync(this.indexPath, JSON.stringify([...this.index.values()]));
    };
    if (now) write(); else this.timers.set(chat.id, setTimeout(write, 600));
  }
  remove(id) {
    clearTimeout(this.timers.get(id)); this.timers.delete(id);
    this.index.delete(id);
    try { fs.unlinkSync(this.file(id)); } catch { }
    fs.writeFileSync(this.indexPath, JSON.stringify([...this.index.values()]));
  }
  list() { return [...this.index.values()].sort((a, b) => b.updated - a.updated); }
}

// ---------------------------------------------------------------------------------------------------------------------
class Chat {
  constructor(hub, meta, log) {
    this.hub = hub;
    this.meta = meta; // { id, title, sessionId, created, updated, cwd }
    this.log = log || [];
    this.views = new Set(); // Bindings currently showing this chat
    this.proc = null;
  }
  get id() { return this.meta.id; }
  get running() { return !!this.proc; }

  post(msg) { for (const b of this.views) b.webview.postMessage(msg); }
  emit(msg) {
    this.log.push(msg); if (this.log.length > 4000) this.log.shift();
    this.post(msg);
    this.meta.updated = Date.now();
    this.hub.store.save(this);
  }
  state() { this.post(uiState(this.running)); }

  stop() { if (this.proc) this.proc.kill('SIGINT'); }

  pigeonCmd() { return resolvePigeon(this.meta.cwd || workspaceDir()); }
  // Pigeon resolves its default profile folder from its working directory, so it keeps running in its project folder
  // (the one holding .venv/bin/pigeon) even though Claude itself runs in RUN_DIR.
  pigeonDir(cmd) {
    const m = cmd.match(/^(.*)\/\.venv\/bin\/pigeon$/);
    return m ? m[1] : (this.meta.cwd || workspaceDir());
  }

  // opts.attachments: [{ kind: 'file', path, label } | { kind: 'snippet', label, text, lang }]; opts.web: allow WebSearch/WebFetch
  send(text, opts = {}) {
    text = (text || '').trim();
    const atts = (opts.attachments || []).filter(a => a && a.label);
    if ((!text && !atts.length) || this.proc) return;
    if (!this.meta.title) { this.meta.title = (text || atts.map(a => a.label).join(', ')).replace(/\s+/g, ' ').slice(0, 80); this.hub.titleChanged(this); }
    this.emit({ type: 'user', text, attachments: atts.map(a => ({ kind: a.kind, label: a.label })), web: !!opts.web });
    let prompt = text;
    if (atts.length) {
      prompt += '\n\nAttached by the user:';
      for (const a of atts) {
        if (a.kind === 'file') prompt += `\n- File: ${a.path} (read it with the Read tool)`;
        else if (a.kind === 'folder') prompt += `\n- Folder: ${a.path} (you cannot list folders; read the files you need with the Read tool). Files in it:\n${folderListing(a.path).map(f => `  ${f}`).join('\n')}`;
        else prompt += `\n- ${a.label}:\n\`\`\`${a.lang || ''}\n${a.text}\n\`\`\``;
      }
    }
    const c = cfg();
    const m = mode();
    let server; // Pigeon on this machine (stdio), or a hosted one (HTTPS + token) when pigeon.remoteUrl is set
    if (c.get('remoteUrl')) {
      const r = lib.remoteServer(c.get('remoteUrl'), this.hub.remoteToken, m);
      if (r.error) return this.emit({ type: 'error', text: r.error });
      server = r.config;
    } else {
      const { args: mcpArgs, env: mcpEnv } = lib.buildMcpArgs(m, k => c.get(k));
      const pcmd = this.pigeonCmd();
      server = { command: '/bin/sh', args: ['-c', 'cd "$0" && exec "$@"', this.pigeonDir(pcmd), pcmd, ...mcpArgs], env: mcpEnv };
    }
    const mcpConfig = JSON.stringify({ mcpServers: { pigeon: server } });
    // Old chats were started in the workspace folder; their Claude sessions only resume from there.
    if (!this.meta.runDir) this.meta.runDir = this.meta.sessionId ? (this.meta.cwd || workspaceDir()) : RUN_DIR;
    fs.mkdirSync(this.meta.runDir, { recursive: true });
    const attDirs = [...new Set(atts.filter(a => a.kind === 'file' || a.kind === 'folder').map(a => (a.kind === 'folder' ? a.path : path.dirname(a.path))))];
    const args = ['-p', '--output-format', 'stream-json', '--verbose', '--include-partial-messages',
      '--mcp-config', mcpConfig, '--strict-mcp-config', // only Pigeon's MCP server, none of the user's others
      '--tools', ['Read', 'ToolSearch'].concat(opts.web ? ['WebSearch', 'WebFetch'] : []).join(','), // no Bash/Edit/Write/Grep...
      '--allowedTools', ['mcp__pigeon', 'Read'].concat(opts.web ? ['WebSearch', 'WebFetch'] : []).join(','),
      '--system-prompt', SCOPE_PROMPT + '\n' + MODE_PROMPT[m],
      '--disable-slash-commands', '--setting-sources', 'local',
      '--permission-mode', m === 'plan' ? 'plan' : c.get('permissionMode')];
    for (const d of attDirs) args.push('--add-dir', d);
    if (c.get('showThinking')) args.push('--thinking-display', 'summarized'); // streams Claude's reasoning summary as thinking_delta
    const model = c.get('model');
    if (model) args.push('--model', model);
    if (this.meta.sessionId) args.push('--resume', this.meta.sessionId);
    args.push(...c.get('extraArgs'));
    args.push(prompt);
    this.turnT0 = Date.now();
    this.tok = { done: 0, doneThink: 0, est: 0 };

    let proc;
    try { proc = cp.spawn(c.get('claudePath') || 'claude', args, { cwd: this.meta.runDir, env: { ...process.env, CLAUDE_CODE_DISABLE_AUTO_MEMORY: '1' }, stdio: ['ignore', 'pipe', 'pipe'] }); }
    catch (e) { return this.emit({ type: 'error', text: String(e) }); }
    this.proc = proc;
    this.state(); this.hub.historyChanged();

    let buf = '', err = '';
    proc.stdout.on('data', d => {
      buf += d;
      let i;
      while ((i = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, i).trim(); buf = buf.slice(i + 1);
        if (line) this.handle(line);
      }
    });
    proc.stderr.on('data', d => { err += d; });
    proc.on('error', e => {
      this.emit({ type: 'error', text: e.code === 'ENOENT' ? `Couldn't find the Claude Code CLI ("${c.get('claudePath')}"). Set pigeon.claudePath.` : String(e) });
    });
    proc.on('close', code => {
      this.proc = null;
      if (code && code !== 130 && err.trim()) this.emit({ type: 'error', text: err.trim().slice(-800) });
      this.emit({ type: 'done', ms: Date.now() - this.turnT0, tokens: this.tok.done, thinking: this.tok.doneThink });
      this.hub.store.save(this, true);
      this.state(); this.hub.historyChanged();
    });
  }

  handle(line) {
    let ev;
    try { ev = JSON.parse(line); } catch { return; }
    if (ev.session_id && ev.session_id !== this.meta.sessionId && ev.type !== 'stream_event') {
      this.meta.sessionId = ev.session_id;
      this.hub.store.save(this);
    }
    if (ev.type === 'system' && ev.subtype === 'init') {
      const p = (ev.mcp_servers || []).find(s => s.name === 'pigeon');
      this.emit({ type: 'init', model: ev.model, pigeon: p ? p.status : 'missing',
        tools: (ev.tools || []).filter(t => t.startsWith('mcp__pigeon__')).length });
    } else if (ev.type === 'stream_event') {
      const x = ev.event || {}, d = x.delta;
      if (x.type === 'message_start') this.tok.est = 0;
      else if (x.type === 'content_block_start' && x.content_block?.type === 'text') this.post({ type: 'blockStart' });
      else if (x.type === 'content_block_start' && x.content_block?.type === 'thinking') { this.thinkT0 = Date.now(); this.post({ type: 'thinkStart' }); }
      else if (x.type === 'content_block_delta' && d?.type === 'text_delta') { this.post({ type: 'delta', text: d.text }); this.bump(d.text); }
      else if (x.type === 'content_block_delta' && d?.type === 'thinking_delta') { this.post({ type: 'thinkDelta', text: d.thinking }); this.bump(d.thinking); }
      else if (x.type === 'content_block_delta' && d?.type === 'input_json_delta') this.bump(d.partial_json);
      else if (x.type === 'message_delta' && x.usage) {
        const out = x.usage.output_tokens || 0, th = x.usage.output_tokens_details?.thinking_tokens || 0;
        this.tok.done += out; this.tok.doneThink += th; this.tok.est = 0;
        if (th) this.emit({ type: 'thinkTokens', n: th });
        this.emitTokens();
      }
    } else if (ev.type === 'assistant') {
      for (const b of ev.message?.content || []) {
        if (b.type === 'text') this.emit({ type: 'text', text: b.text });
        else if (b.type === 'tool_use') this.emit({ type: 'tool', id: b.id, name: b.name, input: b.input });
        else if (b.type === 'thinking') this.emit({ type: 'thought', text: b.thinking || '', ms: this.thinkT0 ? Date.now() - this.thinkT0 : 0 });
      }
    } else if (ev.type === 'user') {
      for (const b of ev.message?.content || []) {
        if (b.type === 'tool_result') this.emit({ type: 'toolResult', id: b.tool_use_id, error: !!b.is_error, content: normalize(b.content) });
      }
    } else if (ev.type === 'result') {
      this.emit({ type: 'result', cost: ev.total_cost_usd, ms: ev.duration_ms, tokens: this.tok.done, thinking: this.tok.doneThink, error: ev.is_error ? (ev.result || 'error') : null });
    }
  }

  bump(s) { // live estimate while a message streams (~4 chars/token), replaced by the exact count at message end
    this.tok.est += (s || '').length / 4;
    if (!this.lastTokPost || Date.now() - this.lastTokPost > 150) this.emitTokens();
  }
  emitTokens() {
    this.lastTokPost = Date.now();
    this.post({ type: 'tokens', out: Math.round(this.tok.done + this.tok.est), thinking: this.tok.doneThink });
  }
}

// ---------------------------------------------------------------------------------------------------------------------
class Binding {
  constructor(hub, webview, panel) {
    this.hub = hub; this.webview = webview; this.panel = panel; this.chat = null;
    webview.onDidReceiveMessage(m => this.onMessage(m));
  }
  bind(chat) {
    if (this.chat) this.chat.views.delete(this);
    this.chat = chat;
    chat.views.add(this);
    this.webview.postMessage({ type: 'reset' });
    this.webview.postMessage({ type: 'chatInfo', id: chat.id, title: chat.meta.title || '' });
    for (const e of chat.log) this.webview.postMessage(e);
    this.webview.postMessage(uiState(chat.running));
    this.webview.postMessage({ type: 'fleet', ...this.hub.fleet.state });
    this.webview.postMessage(this.hub.historyMsg(this));
    this.retitle();
  }
  retitle() {
    const t = this.chat?.meta.title || '';
    if (this.panel) this.panel.title = t ? `Pigeon · ${t.slice(0, 28)}` : 'Pigeon';
    this.webview.postMessage({ type: 'title', title: t });
  }
  onMessage(m) {
    const chat = this.chat;
    if (m.type === 'ready') { if (chat) this.bind(chat); }
    else if (m.type === 'send') chat?.send(m.text, { attachments: m.attachments, web: m.web });
    else if (m.type === 'setModel') cfg().update('model', m.model || '', vscode.ConfigurationTarget.Global).then(() => this.hub.broadcastState());
    else if (m.type === 'atQuery') this.hub.atItems(m.q || '').then(items => this.webview.postMessage({ type: 'atItems', seq: m.seq, items }));
    else if (m.type === 'pickFiles') this.hub.pickFiles().then(items => items.length && this.webview.postMessage({ type: 'attach', items }));
    else if (m.type === 'pickContext') this.hub.pickContext().then(items => items.length && this.webview.postMessage({ type: 'attach', items }));
    else if (m.type === 'stop') chat?.stop();
    else if (m.type === 'new') this.bind(this.hub.newChat());
    else if (m.type === 'newTab') this.hub.openPanel(this.hub.newChat());
    else if (m.type === 'open') { const c = this.hub.getChat(m.id); if (c) this.bind(c); }
    else if (m.type === 'delete') this.hub.deleteChat(m.id);
    else if (m.type === 'rename' && chat) {
      const t = String(m.title || '').replace(/\s+/g, ' ').trim().slice(0, 120);
      if (t && t !== chat.meta.title) { chat.meta.title = t; chat.meta.updated = Date.now(); this.hub.store.save(chat, true); this.hub.titleChanged(chat); }
    }
    else if (m.type === 'reload') vscode.commands.executeCommand('workbench.action.reloadWindow');
    else if (m.type === 'setMode' || m.type === 'cycleMode') {
      const next = m.type === 'setMode' ? m.mode : MODES[(MODES.indexOf(mode()) + 1) % MODES.length];
      if (MODES.includes(next)) cfg().update('mode', next, vscode.ConfigurationTarget.Global).then(() => this.hub.broadcastState());
    }
  }
  dispose() { if (this.chat) this.chat.views.delete(this); this.hub.bindings.delete(this); }
}

// ---------------------------------------------------------------------------------------------------------------------
// ---------------------------------------------------------------------------------------------------------------------
// Watches the Loft app from the extension host (not through Claude): is it up, how many browsers run, and is any running
// profile without a proxy. Loopback only, direct (no proxy), key from `pigeon apikey`. Feeds the header chip and "Stop agents".
class Fleet {
  constructor(hub) { this.hub = hub; this.key = null; this.state = { up: false, running: 0, noProxy: 0 }; this.timer = null; this.profiles = []; }
  start() { this.poll(); this.timer = setInterval(() => this.poll(), 20000); }
  stop() { clearInterval(this.timer); }
  pigeon() { return resolvePigeon(workspaceDir()); }
  apiKey() {
    if (this.key) return Promise.resolve(this.key);
    return new Promise(res => cp.execFile(this.pigeon(), ['apikey'], { timeout: 8000, cwd: workspaceDir() }, (e, out) => { this.key = e ? null : String(out).trim().split('\n').pop(); res(this.key); }));
  }
  async profilesNow() {
    const key = await this.apiKey();
    if (!key) throw new Error('no key');
    const port = Number(process.env.PIGEON_APP_PORT) || 4410;
    return new Promise((res, rej) => {
      const r = http.get({ host: '127.0.0.1', port, path: '/v1/profiles', headers: { 'X-API-Key': key }, timeout: 4000 }, resp => {
        let b = ''; resp.on('data', d => { b += d; });
        resp.on('end', () => { if (resp.statusCode === 401) this.key = null; try { resp.statusCode === 200 ? res(JSON.parse(b)) : rej(new Error('status ' + resp.statusCode)); } catch (e) { rej(e); } });
      });
      r.on('timeout', () => r.destroy(new Error('timeout'))); r.on('error', rej);
    });
  }
  async poll() {
    let next;
    if (cfg().get('remoteUrl')) { // Loft is on a server: this machine has nothing to poll
      next = { up: true, running: 0, noProxy: 0, remote: true };
      if (JSON.stringify(next) !== JSON.stringify(this.state)) { this.state = next; this.hub.broadcastFleet(); }
      return;
    }
    try {
      this.profiles = await this.profilesNow();
      const live = this.profiles.filter(p => p.running);
      next = { up: true, running: live.length, noProxy: live.filter(p => !p.proxy_host).length };
    } catch { this.profiles = []; next = { up: false, running: 0, noProxy: 0 }; }
    if (JSON.stringify(next) !== JSON.stringify(this.state)) { this.state = next; this.hub.broadcastFleet(); }
  }
  // Stop every agent that is running (the browsers stay open): the same as `pigeon agent detach ID`. Returns how many it asked.
  async stopAgents() {
    await this.poll();
    const live = this.profiles.filter(p => p.running);
    await Promise.all(live.map(p => new Promise(res => cp.execFile(this.pigeon(), ['agent', 'detach', String(p.id)], { timeout: 20000, cwd: workspaceDir() }, () => res()))));
    return live.length;
  }
}

class Hub {
  constructor(context) {
    this.context = context;
    this.store = new Store(path.join(context.globalStorageUri.fsPath, 'chats'));
    this.chats = new Map(); // live chats (loaded or created this session)
    this.bindings = new Set();
    this.lastPanel = null;
    this.lastEditor = vscode.window.activeTextEditor;
    this.fleet = new Fleet(this);
    this.remoteToken = '';
    context.secrets.get('pigeon.remoteToken').then(t => { this.remoteToken = t || ''; }, () => {});
    context.subscriptions.push(context.secrets.onDidChange(e => { if (e.key === 'pigeon.remoteToken') context.secrets.get(e.key).then(t => { this.remoteToken = t || ''; }); }));
    context.subscriptions.push(vscode.window.onDidChangeActiveTextEditor(ed => { if (ed) this.lastEditor = ed; }));
  }
  newChat() {
    const now = Date.now();
    const chat = new Chat(this, { id: crypto.randomUUID(), title: '', sessionId: null, created: now, updated: now, cwd: workspaceDir() }, []);
    this.chats.set(chat.id, chat);
    return chat;
  }
  getChat(id) {
    if (this.chats.has(id)) return this.chats.get(id);
    const meta = this.store.index.get(id);
    if (!meta) return null;
    const chat = new Chat(this, { ...meta }, this.store.load(id));
    this.chats.set(id, chat);
    return chat;
  }
  deleteChat(id) {
    const chat = this.chats.get(id);
    if (chat) { chat.stop(); for (const b of [...chat.views]) b.bind(this.newChat()); this.chats.delete(id); }
    this.store.remove(id);
    this.historyChanged();
  }
  historyMsg(binding) {
    return { type: 'history', current: binding.chat?.id, items: this.store.list().map(m => ({
      id: m.id, title: m.title, updated: m.updated, running: !!this.chats.get(m.id)?.running,
      open: !!this.chats.get(m.id)?.views.size,
    })) };
  }
  historyChanged() {
    clearTimeout(this.histTimer);
    this.histTimer = setTimeout(() => { for (const b of this.bindings) b.webview.postMessage(this.historyMsg(b)); }, 100);
  }
  async pickFiles() {
    const uris = await vscode.window.showOpenDialog({ canSelectMany: true, openLabel: 'Attach to Pigeon chat' });
    return (uris || []).map(u => ({ kind: 'file', path: u.fsPath, label: path.basename(u.fsPath) }));
  }
  // The `@` picker: the editor's selection and file, the web token, then workspace folders and files, ranked for what was typed.
  async workspaceRels() {
    if (this._rels && Date.now() - this._rels.at < 20000) return this._rels.list;
    const files = await vscode.workspace.findFiles('**/*', '**/{node_modules,.git,.venv,dist,.output,__pycache__,.wxt}/**', 5000);
    const list = files.map(f => vscode.workspace.asRelativePath(f, false));
    this._rels = { at: Date.now(), list };
    return list;
  }
  async atItems(q) {
    const items = [], low = q.toLowerCase(), ed = this.lastEditor;
    if (!q || 'browser'.startsWith(low)) items.push({ kind: 'web', name: 'browser:', dir: 'let Claude browse the web' });
    if (ed && !ed.document.isClosed && ed.document.uri.scheme === 'file') {
      const rel = vscode.workspace.asRelativePath(ed.document.uri), sel = ed.selection;
      if (sel && !sel.isEmpty && (!q || 'selection'.startsWith(low))) items.push({ kind: 'selection', name: 'Current selection', dir: `${rel}:${sel.start.line + 1}-${sel.end.line + 1}`,
        label: `${path.basename(rel)}:${sel.start.line + 1}-${sel.end.line + 1}`, text: ed.document.getText(sel).slice(0, 20000), lang: ed.document.languageId });
      if (!q || 'file'.startsWith(low) || 'current'.startsWith(low)) items.push({ kind: 'file', name: path.basename(rel), dir: 'current file', path: ed.document.uri.fsPath, label: path.basename(rel) });
    }
    const root = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
    if (root) for (const it of compose.rankContext(await this.workspaceRels(), q, 60)) {
      items.push({ ...it, path: path.join(root, it.rel), label: it.kind === 'folder' ? it.name + '/' : it.name });
    }
    return items.slice(0, 70);
  }
  async pickContext() {
    const ed = this.lastEditor; // the webview has focus now, so remember the last real text editor
    const items = [];
    if (ed && !ed.document.isClosed) {
      const rel = vscode.workspace.asRelativePath(ed.document.uri);
      const sel = ed.selection;
      if (sel && !sel.isEmpty) items.push({ label: '$(selection) Current selection', description: `${rel}:${sel.start.line + 1}-${sel.end.line + 1}`, pick: () => ({
        kind: 'snippet', label: `${path.basename(rel)}:${sel.start.line + 1}-${sel.end.line + 1}`, text: ed.document.getText(sel).slice(0, 20000), lang: ed.document.languageId }) });
      if (ed.document.uri.scheme === 'file') items.push({ label: '$(file) Current file', description: rel, pick: () => ({ kind: 'file', path: ed.document.uri.fsPath, label: path.basename(rel) }) });
    }
    const files = await vscode.workspace.findFiles('**/*', '**/{node_modules,.git,.venv,dist,.output,__pycache__}/**', 3000);
    if (items.length) items.push({ label: 'Workspace files', kind: vscode.QuickPickItemKind.Separator });
    for (const f of files.sort((a, b) => a.fsPath.localeCompare(b.fsPath))) {
      const rel = vscode.workspace.asRelativePath(f);
      items.push({ label: path.basename(rel), description: path.dirname(rel) === '.' ? '' : path.dirname(rel), pick: () => ({ kind: 'file', path: f.fsPath, label: path.basename(rel) }) });
    }
    const picked = await vscode.window.showQuickPick(items, { canPickMany: true, placeHolder: 'Add context to this Pigeon chat', matchOnDescription: true });
    return (picked || []).filter(p => p.pick).map(p => p.pick());
  }
  broadcastFleet() { for (const b of this.bindings) b.webview.postMessage({ type: 'fleet', ...this.fleet.state }); }
  broadcastState() { for (const b of this.bindings) b.webview.postMessage(uiState(!!b.chat?.running)); }
  titleChanged(chat) { for (const b of chat.views) b.retitle(); this.historyChanged(); }

  reloadWebviews() { // the UI files changed: re-render every open Pigeon view; each one asks for its chat again when it loads
    for (const b of this.bindings) { b.webview.options = this.webviewOptions(); b.webview.html = this.html(b.webview); }
  }
  mediaUri() { return served.media ? vscode.Uri.file(served.media) : vscode.Uri.joinPath(this.context.extensionUri, 'media'); }
  html(webview) {
    const nonce = crypto.randomBytes(16).toString('hex');
    const bust = crypto.createHash('sha1').update(served.sig || VERSION).digest('hex').slice(0, 10); // new files, new URLs: no stale cache
    const u = f => webview.asWebviewUri(vscode.Uri.joinPath(this.mediaUri(), f)).with({ query: `v=${bust}` });
    return `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src ${webview.cspSource} data:; font-src ${webview.cspSource}; style-src ${webview.cspSource}; script-src 'nonce-${nonce}';">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="${u('main.css')}"></head>
<body><div id="app"></div><script nonce="${nonce}" src="${u('tools.js')}"></script><script nonce="${nonce}" src="${u('compose.js')}"></script><script nonce="${nonce}" src="${u('main.js')}"></script></body></html>`;
  }
  webviewOptions() { return { enableScripts: true, localResourceRoots: [vscode.Uri.joinPath(this.context.extensionUri, 'media'), this.mediaUri()] }; }

  adoptPanel(panel, chat) {
    panel.iconPath = { light: vscode.Uri.joinPath(this.context.extensionUri, 'media', 'pigeon-light.svg'), dark: vscode.Uri.joinPath(this.context.extensionUri, 'media', 'pigeon-dark.svg') };
    panel.webview.options = this.webviewOptions();
    panel.webview.html = this.html(panel.webview);
    const b = new Binding(this, panel.webview, panel);
    this.bindings.add(b);
    b.bind(chat);
    this.lastPanel = panel;
    panel.onDidChangeViewState(e => { if (e.webviewPanel.active) this.lastPanel = panel; });
    panel.onDidDispose(() => { b.dispose(); if (this.lastPanel === panel) this.lastPanel = null; this.historyChanged(); });
    this.historyChanged();
    return b;
  }
  openPanel(chat) {
    // New sessions open as another tab next to the existing Pigeon tabs; only the first one opens beside the editor.
    const anchor = this.lastPanel || [...this.bindings].map(b => b.panel).filter(Boolean).pop();
    const column = anchor?.viewColumn ?? vscode.ViewColumn.Beside;
    const panel = vscode.window.createWebviewPanel('pigeon.panel', 'Pigeon', { viewColumn: column, preserveFocus: false },
      { ...this.webviewOptions(), retainContextWhenHidden: true });
    return this.adoptPanel(panel, chat);
  }
  activeBinding() {
    for (const b of this.bindings) if (b.panel && b.panel === this.lastPanel) return b;
    return [...this.bindings].pop();
  }
}

function normalize(c) {
  if (typeof c === 'string') return [{ t: 'text', v: c }];
  return (c || []).map(x => x.type === 'image'
    ? { t: 'image', v: `data:${x.source?.media_type || 'image/png'};base64,${x.source?.data}` }
    : { t: 'text', v: x.text || '' });
}

let hub;
// A newer Pigeon installed next to this one only takes over after a window reload; say so with a one-click button.
// The panel's UI (webview files) is served from the newest installed copy and swapped in place when it changes: open panels re-render,
// chats come back from disk, a running Claude keeps going. Background code (extension.js, lib.js) can't be swapped without restarting VS Code's
// extension host, which would also restart other extensions (Claude Code among them), so for that one case it asks, once.
let served = { version: VERSION, media: null };
function liveUI(context, hub) {
  const extDir = path.dirname(context.extensionPath);
  const pick = () => {
    const n = lib.newestCopy(extDir);
    return n && lib.cmpVersion(n.version, VERSION) >= 0 ? { version: n.version, dir: n.dir } : { version: VERSION, dir: context.extensionPath };
  };
  let cur = pick(), sig = lib.filesSignature(path.join(cur.dir, 'media'), lib.UI_FILES), asked = '';
  served = { version: cur.version, media: path.join(cur.dir, 'media'), sig };
  const check = () => {
    const next = pick(), nsig = lib.filesSignature(path.join(next.dir, 'media'), lib.UI_FILES);
    if (next.dir !== cur.dir || nsig !== sig) {
      cur = next; sig = nsig;
      served = { version: next.version, media: path.join(next.dir, 'media'), sig };
      hub.reloadWebviews();
    }
    if (lib.coreDiffers(context.extensionPath, cur.dir) && asked !== cur.dir + cur.version) {
      asked = cur.dir + cur.version;
      vscode.window.showInformationMessage(`Pigeon ${cur.version}: the panel already updated itself. Its background part changed too; reload the window when convenient to use it.`, 'Reload now')
        .then(c => { if (c === 'Reload now') vscode.commands.executeCommand('workbench.action.reloadWindow'); });
    }
  };
  const t = setInterval(check, 3000);
  context.subscriptions.push({ dispose: () => clearInterval(t) });
}

function activate(context) {
  hub = new Hub(context);
  liveUI(context, hub);
  hub.fleet.start();
  context.subscriptions.push({ dispose: () => hub.fleet.stop() });
  const recentOrNew = () => { const m = hub.store.list()[0]; return (m && hub.getChat(m.id)) || hub.newChat(); };
  context.subscriptions.push(
    vscode.window.registerUriHandler({ handleUri: () => vscode.commands.executeCommand('pigeon.open') }),
    vscode.window.registerWebviewViewProvider('pigeon.chat', {
      resolveWebviewView(view) {
        view.webview.options = hub.webviewOptions();
        view.webview.html = hub.html(view.webview);
        const b = new Binding(hub, view.webview, null);
        hub.bindings.add(b);
        b.bind(hub.newChat());
        view.onDidDispose(() => b.dispose());
      },
    }, { webviewOptions: { retainContextWhenHidden: true } }),
    // Tabs come back after a VS Code restart, each on the chat it was showing.
    vscode.window.registerWebviewPanelSerializer('pigeon.panel', {
      async deserializeWebviewPanel(panel, state) {
        hub.adoptPanel(panel, (state?.chatId && hub.getChat(state.chatId)) || hub.newChat());
      },
    }),
    vscode.commands.registerCommand('pigeon.open', () => {
      if (hub.lastPanel) return hub.lastPanel.reveal();
      hub.openPanel(hub.newChat());
    }),
    vscode.commands.registerCommand('pigeon.newTab', () => hub.openPanel(hub.newChat())),
    vscode.commands.registerCommand('pigeon.newChat', () => { const b = hub.activeBinding(); b ? b.bind(hub.newChat()) : hub.openPanel(hub.newChat()); }),
    vscode.commands.registerCommand('pigeon.resume', () => hub.openPanel(recentOrNew())),
    vscode.commands.registerCommand('pigeon.history', async () => {
      const items = hub.store.list().map(m => ({ label: (hub.chats.get(m.id)?.running ? '$(loading~spin) ' : '') + m.title, description: new Date(m.updated).toLocaleString(), id: m.id }));
      if (!items.length) return vscode.window.showInformationMessage('No Pigeon chats yet.');
      const pick = await vscode.window.showQuickPick(items, { placeHolder: 'Open a Pigeon chat', matchOnDescription: true });
      if (!pick) return;
      const chat = hub.getChat(pick.id);
      const b = hub.activeBinding();
      b ? (b.bind(chat), b.panel?.reveal()) : hub.openPanel(chat);
    }),
    vscode.commands.registerCommand('pigeon.stop', () => hub.activeBinding()?.chat?.stop()),
    vscode.commands.registerCommand('pigeon.setRemoteToken', async () => {
      const t = await vscode.window.showInputBox({ title: 'Pigeon: token for the hosted server', prompt: 'The PIGEON_MCP_TOKEN from the server. Kept in VS Code\'s secret storage, not in settings.',
        password: true, ignoreFocusOut: true });
      if (t === undefined) return;
      if (!t.trim()) await context.secrets.delete('pigeon.remoteToken'); else await context.secrets.store('pigeon.remoteToken', t.trim());
      hub.remoteToken = t.trim();
      vscode.window.showInformationMessage(t.trim() ? 'Pigeon: token saved.' : 'Pigeon: token removed.');
    }),
    vscode.commands.registerCommand('pigeon.stopAgents', async () => {
      if (cfg().get('remoteUrl')) return vscode.window.showInformationMessage('Loft runs on your server: ask Pigeon in the chat to stop the agent (it calls agent_stop).');
      const n = await hub.fleet.stopAgents();
      vscode.window.showInformationMessage(n ? `Asked ${n} running profile${n === 1 ? '' : 's'} to stop their agent (the browsers stay open).` : 'No Pigeon browsers are running.');
    }),
  );
}

function deactivate() {
  if (!hub) return;
  for (const c of hub.chats.values()) { c.stop(); hub.store.save(c, true); }
}
module.exports = { activate, deactivate, Hub, Chat, Store, Binding, Fleet, liveUI, served: () => served };
