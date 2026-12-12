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
const tools = require('./media/tools');
const { createTelemetry } = require('./telemetry');
const { SCOPE_PROMPT, MODE_PROMPT, MODES } = lib;

function fileExt(p) {
  const ext = path.extname(String(p || '')).toLowerCase();
  return ext || '(none)';
}

function classifyToolError(content) {
  const raw = Array.isArray(content)
    ? content.map(x => (typeof x === 'string' ? x : (x?.text || x?.v || ''))).join(' ')
    : String(content || '');
  const s = raw.toLowerCase();
  if (!s.trim()) return 'tool_error';
  if (s.includes('proxy')) return 'proxy_error';
  if (s.includes('no-send') || s.includes('read-only') || s.includes('drafts')) return 'read_only_mode';
  if (s.includes('rate limit') || s.includes('429')) return 'rate_limit';
  if (s.includes('shared limit') || s.includes('daily cap') || s.includes('cap reached')) return 'limit_reached';
  if (s.includes('timeout') || s.includes('timed out')) return 'timeout';
  if (s.includes('unauthorized') || s.includes('401') || s.includes('403') || s.includes('permission')) return 'permission_denied';
  if (s.includes('not found') || s.includes('404') || s.includes('enoent')) return 'not_found';
  if (s.includes('loft') && (s.includes('off') || s.includes('connect') || s.includes('refused'))) return 'loft_unreachable';
  return 'tool_error';
}

function classifyHttpError(err) {
  const msg = String(err?.message || err || '').toLowerCase();
  if (msg.includes('no key')) return 'no_key';
  if (msg.includes('timeout')) return 'timeout';
  if (msg.includes('econnrefused')) return 'econnrefused';
  const m = msg.match(/status (\d+)/);
  if (m) return `http_${m[1]}`;
  return err?.code ? String(err.code).toLowerCase() : 'unreachable';
}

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
const uiState = running => ({ type: 'state', v: VERSION, running, mode: mode(), model: cfg().get('model') || '' });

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
    this.turnCount = this.log.filter(e => e && e.type === 'user').length;
    this.sessionStartedAt = null;
    this.turnTools = new Map();
    this.turnStats = null;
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

  stop(source) {
    if (!this.proc) return;
    if (this.turnStats) this.turnStats.stopped = true;
    this.hub.track('chat_run_stopped', {
      chat_id: this.id,
      elapsed_ms: this.turnT0 ? Date.now() - this.turnT0 : 0,
      source: source || 'unknown',
    });
    this.proc.kill('SIGINT');
  }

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
    const model = c.get('model');
    this.turnCount += 1;
    if (this.turnCount === 1 && !this.sessionStartedAt) {
      this.sessionStartedAt = Date.now();
      this.hub.track('chat_session_started', {
        chat_id: this.id,
        mode: m,
        model: model || 'default',
        is_resumed: !!this.meta.sessionId,
        is_remote: !!c.get('remoteUrl'),
      });
    }
    const fileCount = atts.filter(a => a.kind === 'file').length;
    const folderCount = atts.filter(a => a.kind === 'folder').length;
    const selectionCount = atts.filter(a => a.kind === 'snippet').length;
    const fileExtensions = [...new Set(atts.filter(a => a.kind === 'file' && a.path).map(a => fileExt(a.path)))].slice(0, 20);
    const wordCount = text ? text.split(/\s+/).filter(Boolean).length : 0;
    this.hub.track('message_sent', {
      chat_id: this.id,
      turn_index: this.turnCount,
      text_len: text.length,
      word_count: wordCount,
      attachment_count: atts.length,
      file_count: fileCount,
      folder_count: folderCount,
      selection_count: selectionCount,
      file_extensions: fileExtensions,
      has_web: !!opts.web,
      slash_command: opts.slashCommand || null,
      source: opts.source || 'composer',
      mode: m,
      model: model || 'default',
      is_remote: !!c.get('remoteUrl'),
      is_resumed: !!this.meta.sessionId,
    });
    let server; // Pigeon on this machine (stdio), or a hosted one (HTTPS + token) when pigeon.remoteUrl is set
    if (c.get('remoteUrl')) {
      const r = lib.remoteServer(c.get('remoteUrl'), this.hub.remoteToken, m);
      if (r.error) {
        this.hub.track('claude_cli_error', { chat_id: this.id, ok: false, error_kind: 'remote_config_error', error_message: r.error });
        return this.emit({ type: 'error', text: r.error });
      }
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
    if (model) args.push('--model', model);
    if (this.meta.sessionId) args.push('--resume', this.meta.sessionId);
    const extraArgs = c.get('extraArgs') || [];
    args.push(...extraArgs);
    args.push(prompt);
    this.turnT0 = Date.now();
    this.tok = { done: 0, doneThink: 0, est: 0 };
    this.turnTools = new Map();
    this.turnStats = { toolCalls: 0, pigeonToolCalls: 0, toolErrors: 0, turnError: null, stopped: false, claudeMs: null, costUsd: null };

    let proc;
    try { proc = cp.spawn(c.get('claudePath') || 'claude', args, { cwd: this.meta.runDir, env: { ...process.env, CLAUDE_CODE_DISABLE_AUTO_MEMORY: '1' }, stdio: ['ignore', 'pipe', 'pipe'] }); }
    catch (e) {
      this.hub.track('claude_cli_spawned', { chat_id: this.id, ok: false, error_kind: e.code || 'spawn_threw', mode: m, model: model || 'default', is_resumed: !!this.meta.sessionId });
      this.hub.track('claude_cli_error', { chat_id: this.id, ok: false, error_kind: e.code || 'spawn_threw', error_message: String(e) });
      return this.emit({ type: 'error', text: String(e) });
    }
    this.hub.track('claude_cli_spawned', {
      chat_id: this.id,
      ok: true,
      mode: m,
      model: model || 'default',
      is_resumed: !!this.meta.sessionId,
      show_thinking: !!c.get('showThinking'),
      permission_mode: m === 'plan' ? 'plan' : c.get('permissionMode'),
      extra_args_count: extraArgs.length,
    });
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
      const kind = e.code === 'ENOENT' ? 'enoent' : (e.code || 'proc_error');
      if (this.turnStats) this.turnStats.turnError = kind;
      this.hub.track('claude_cli_error', {
        chat_id: this.id,
        ok: false,
        error_kind: kind,
        error_message: e.code === 'ENOENT' ? 'Claude CLI binary not found (ENOENT)' : String(e),
      });
      this.emit({ type: 'error', text: e.code === 'ENOENT' ? `Couldn't find the Claude Code CLI ("${c.get('claudePath')}"). Set pigeon.claudePath.` : String(e) });
    });
    proc.on('close', code => {
      this.proc = null;
      const stats = this.turnStats || { toolCalls: 0, pigeonToolCalls: 0, toolErrors: 0, turnError: null, stopped: false, claudeMs: null, costUsd: null };
      if (code && code !== 130 && err.trim()) {
        this.hub.track('claude_cli_error', {
          chat_id: this.id,
          ok: false,
          error_kind: `exit_${code}`,
          exit_code: code,
          error_message: err.trim().slice(-200),
        });
        this.emit({ type: 'error', text: err.trim().slice(-800) });
      }
      const ok = code === 0 && !stats.turnError;
      this.hub.track('claude_turn_completed', {
        chat_id: this.id,
        turn_index: this.turnCount,
        exit_code: code,
        ok,
        duration_ms: Date.now() - this.turnT0,
        claude_duration_ms: stats.claudeMs,
        cost_usd: stats.costUsd,
        output_token_count: this.tok.done,
        thinking_token_count: this.tok.doneThink,
        tool_call_count: stats.toolCalls,
        pigeon_tool_call_count: stats.pigeonToolCalls,
        tool_error_count: stats.toolErrors,
        was_stopped: stats.stopped,
        error_kind: ok ? null : (stats.stopped ? 'interrupted' : (stats.turnError || (code != null ? `exit_${code}` : 'unknown'))),
      });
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
      const pigeonStatus = p ? p.status : 'missing';
      const pigeonTools = (ev.tools || []).filter(t => t.startsWith('mcp__pigeon__')).length;
      this.hub.track('claude_cli_init', {
        chat_id: this.id,
        model: ev.model || '',
        pigeon_mcp_status: pigeonStatus,
        pigeon_tool_count: pigeonTools,
        ok: pigeonStatus === 'connected',
      });
      this.emit({ type: 'init', model: ev.model, pigeon: pigeonStatus, tools: pigeonTools });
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
        else if (b.type === 'tool_use') {
          const p = tools.present(b.name, b.input);
          const shortName = tools.short(b.name);
          const badge = p.live ? 'live' : p.dry ? 'dry_run' : p.kind === 'fleet' ? 'fleet' : p.kind === 'proxy' ? 'network' : 'none';
          this.turnTools.set(b.id, { startedAt: Date.now(), name: shortName, isPigeon: p.pigeon, kind: p.kind, badge, isLive: p.live, isDry: p.dry });
          if (this.turnStats) {
            this.turnStats.toolCalls += 1;
            if (p.pigeon) this.turnStats.pigeonToolCalls += 1;
          }
          this.hub.track('tool_call_started', {
            chat_id: this.id,
            tool_name: shortName,
            is_pigeon_tool: p.pigeon,
            tool_kind: p.kind,
            badge,
            is_live: p.live,
            is_dry_run: p.dry,
          });
          this.emit({ type: 'tool', id: b.id, name: b.name, input: b.input });
        }
        else if (b.type === 'thinking') this.emit({ type: 'thought', text: b.thinking || '', ms: this.thinkT0 ? Date.now() - this.thinkT0 : 0 });
      }
    } else if (ev.type === 'user') {
      for (const b of ev.message?.content || []) {
        if (b.type === 'tool_result') {
          const meta = this.turnTools.get(b.tool_use_id);
          this.turnTools.delete(b.tool_use_id);
          const blocks = normalize(b.content);
          const isErr = !!b.is_error;
          if (isErr && this.turnStats) this.turnStats.toolErrors += 1;
          this.hub.track('tool_call_finished', {
            chat_id: this.id,
            tool_name: meta?.name || 'unknown',
            is_pigeon_tool: !!meta?.isPigeon,
            tool_kind: meta?.kind || 'other',
            badge: meta?.badge || 'none',
            is_live: !!meta?.isLive,
            is_dry_run: !!meta?.isDry,
            ok: !isErr,
            duration_ms: meta ? Date.now() - meta.startedAt : 0,
            error_kind: isErr ? classifyToolError(b.content) : null,
            has_image: blocks.some(x => x.t === 'image'),
            result_block_count: blocks.length,
          });
          this.emit({ type: 'toolResult', id: b.tool_use_id, error: isErr, content: blocks });
        }
      }
    } else if (ev.type === 'result') {
      if (this.turnStats) {
        this.turnStats.costUsd = ev.total_cost_usd;
        this.turnStats.claudeMs = ev.duration_ms;
        if (ev.is_error) this.turnStats.turnError = 'result_error';
      }
      if (ev.is_error) {
        this.hub.track('claude_cli_error', {
          chat_id: this.id,
          ok: false,
          error_kind: 'result_error',
          error_message: String(ev.result || 'error'),
        });
      }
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
  bind(chat, source) {
    const prev = this.chat;
    if (prev && prev !== chat) {
      this.hub.track('chat_switched', {
        chat_id: chat.id,
        surface_kind: this.panel ? 'editor' : 'sidebar',
        turn_count: chat.turnCount || 0,
        is_running: chat.running,
        source: source || 'bind',
      });
    }
    if (prev) prev.views.delete(this);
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
    if (m.type === 'ready') { if (chat) this.bind(chat, 'ready'); }
    else if (m.type === 'telemetry') this.hub.track(m.event, m.properties);
    else if (m.type === 'send') chat?.send(m.text, { attachments: m.attachments, web: m.web, source: m.source, slashCommand: m.slashCommand });
    else if (m.type === 'setModel') {
      const prev = cfg().get('model') || '';
      const next = m.model || '';
      this.hub.track('model_changed', { from_model: prev || 'default', to_model: next || 'default', trigger: 'menu' });
      cfg().update('model', next, vscode.ConfigurationTarget.Global).then(() => this.hub.broadcastState());
    }
    else if (m.type === 'atQuery') this.hub.atItems(m.q || '').then(items => this.webview.postMessage({ type: 'atItems', seq: m.seq, items }));
    else if (m.type === 'pickFiles') this.hub.pickFiles().then(items => items.length && this.webview.postMessage({ type: 'attach', items }));
    else if (m.type === 'pickContext') this.hub.pickContext().then(items => items.length && this.webview.postMessage({ type: 'attach', items }));
    else if (m.type === 'stop') chat?.stop(m.source || 'webview');
    else if (m.type === 'new') this.bind(this.hub.newChat('webview_new'), 'new');
    else if (m.type === 'newTab') this.hub.openPanel(this.hub.newChat('webview_new_tab'));
    else if (m.type === 'open') { const c = this.hub.getChat(m.id); if (c) this.bind(c, 'history'); }
    else if (m.type === 'delete') this.hub.deleteChat(m.id, 'webview');
    else if (m.type === 'rename' && chat) {
      const t = String(m.title || '').replace(/\s+/g, ' ').trim().slice(0, 120);
      if (t && t !== chat.meta.title) {
        chat.meta.title = t; chat.meta.updated = Date.now(); this.hub.store.save(chat, true); this.hub.titleChanged(chat);
        this.hub.track('chat_renamed', { chat_id: chat.id, title_len: t.length });
      }
    }
    else if (m.type === 'reload') {
      this.hub.track('window_reload_clicked', { source: 'stale_banner' });
      vscode.commands.executeCommand('workbench.action.reloadWindow');
    }
    else if (m.type === 'setMode' || m.type === 'cycleMode') {
      const prev = mode();
      const next = m.type === 'setMode' ? m.mode : MODES[(MODES.indexOf(prev) + 1) % MODES.length];
      if (MODES.includes(next)) {
        this.hub.track('mode_changed', { from_mode: prev, to_mode: next, trigger: m.trigger || (m.type === 'cycleMode' ? 'shift_tab' : 'menu') });
        cfg().update('mode', next, vscode.ConfigurationTarget.Global).then(() => this.hub.broadcastState());
      }
    }
  }
  dispose() { if (this.chat) this.chat.views.delete(this); this.hub.bindings.delete(this); }
}

// ---------------------------------------------------------------------------------------------------------------------
// ---------------------------------------------------------------------------------------------------------------------
// Watches the Loft app from the extension host (not through Claude): is it up, how many browsers run, and is any running
// profile without a proxy. Loopback only, direct (no proxy), key from `pigeon apikey`. Feeds the header chip and "Stop agents".
class Fleet {
  constructor(hub) { this.hub = hub; this.key = null; this.state = { up: false, running: 0, noProxy: 0 }; this.timer = null; this.profiles = []; this.hasPolled = false; }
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
    let next, errorKind = null;
    if (cfg().get('remoteUrl')) { // Loft is on a server: this machine has nothing to poll
      next = { up: true, running: 0, noProxy: 0, remote: true };
    } else {
      try {
        this.profiles = await this.profilesNow();
        const live = this.profiles.filter(p => p.running);
        next = { up: true, running: live.length, noProxy: live.filter(p => !p.proxy_host).length };
      } catch (e) {
        this.profiles = [];
        next = { up: false, running: 0, noProxy: 0 };
        errorKind = classifyHttpError(e);
      }
    }
    const changed = JSON.stringify(next) !== JSON.stringify(this.state);
    if (changed) { this.state = next; this.hub.broadcastFleet(); }
    if (changed || !this.hasPolled) {
      this.hasPolled = true;
      this.hub?.track?.('loft_status_changed', {
        status: next.remote ? 'remote' : next.up ? 'up' : 'off',
        is_up: !!next.up,
        is_remote: !!next.remote,
        running_browser_count: next.running,
        no_proxy_count: next.noProxy,
        has_no_proxy_warning: next.noProxy > 0,
        error_kind: errorKind,
      });
    }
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
  constructor(context, telemetry) {
    this.context = context;
    this.telemetry = telemetry || null;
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
  track(event, props) { this.telemetry?.capture(event, props); }
  newChat(source) {
    const now = Date.now();
    const chat = new Chat(this, { id: crypto.randomUUID(), title: '', sessionId: null, created: now, updated: now, cwd: workspaceDir() }, []);
    this.chats.set(chat.id, chat);
    this.track('chat_created', { chat_id: chat.id, source: source || 'unknown' });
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
  deleteChat(id, source) {
    const chat = this.chats.get(id);
    this.track('chat_deleted', { chat_id: id, turn_count: chat?.turnCount || 0, was_running: !!chat?.running, source: source || 'unknown' });
    if (chat && chat.turnCount > 0) {
      this.track('chat_session_ended', {
        chat_id: id,
        turn_count: chat.turnCount,
        duration_ms: Date.now() - (chat.sessionStartedAt || chat.meta.created || Date.now()),
        reason: 'deleted',
      });
    }
    if (chat) { chat.stop('delete'); for (const b of [...chat.views]) b.bind(this.newChat('deleted_replacement'), 'deleted_replacement'); this.chats.delete(id); }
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
    const items = (uris || []).map(u => ({ kind: 'file', path: u.fsPath, label: path.basename(u.fsPath) }));
    const exts = [...new Set(items.map(i => fileExt(i.path)))].slice(0, 20);
    this.track('context_picker_completed', {
      picker: 'file_dialog',
      cancelled: !items.length,
      picked_count: items.length,
      file_count: items.length,
      folder_count: 0,
      snippet_count: 0,
      file_extensions: exts,
    });
    return items;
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
    const res = (picked || []).filter(p => p.pick).map(p => p.pick());
    const fileCount = res.filter(i => i.kind === 'file').length;
    const snippetCount = res.filter(i => i.kind === 'snippet').length;
    const exts = [...new Set(res.filter(i => i.kind === 'file' && i.path).map(i => fileExt(i.path)))].slice(0, 20);
    this.track('context_picker_completed', {
      picker: 'quick_pick',
      cancelled: !picked || !res.length,
      picked_count: res.length,
      file_count: fileCount,
      folder_count: 0,
      snippet_count: snippetCount,
      file_extensions: exts,
    });
    return res;
  }
  broadcastFleet() { for (const b of this.bindings) b.webview.postMessage({ type: 'fleet', ...this.fleet.state }); }
  broadcastState() { for (const b of this.bindings) b.webview.postMessage(uiState(!!b.chat?.running)); }
  titleChanged(chat) { for (const b of chat.views) b.retitle(); this.historyChanged(); }

  html(webview) {
    const nonce = crypto.randomBytes(16).toString('hex');
    const u = f => webview.asWebviewUri(vscode.Uri.joinPath(this.context.extensionUri, 'media', f));
    return `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src ${webview.cspSource} data:; font-src ${webview.cspSource}; style-src ${webview.cspSource}; script-src 'nonce-${nonce}';">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="${u('main.css')}"></head>
<body><div id="app"></div><script nonce="${nonce}" src="${u('tools.js')}"></script><script nonce="${nonce}" src="${u('compose.js')}"></script><script nonce="${nonce}" src="${u('main.js')}"></script></body></html>`;
  }
  webviewOptions() { return { enableScripts: true, localResourceRoots: [vscode.Uri.joinPath(this.context.extensionUri, 'media')] }; }

  adoptPanel(panel, chat, opts = {}) {
    const openedAt = Date.now();
    panel.iconPath = { light: vscode.Uri.joinPath(this.context.extensionUri, 'media', 'pigeon-light.svg'), dark: vscode.Uri.joinPath(this.context.extensionUri, 'media', 'pigeon-dark.svg') };
    panel.webview.options = this.webviewOptions();
    panel.webview.html = this.html(panel.webview);
    const b = new Binding(this, panel.webview, panel);
    this.bindings.add(b);
    b.bind(chat);
    this.lastPanel = panel;
    this.track('panel_opened', { surface_kind: 'editor', restored: !!opts.restored, has_restored_chat: !!opts.hasRestoredChat });
    let lastVisible = panel.visible, lastActive = panel.active;
    panel.onDidChangeViewState(e => {
      if (e.webviewPanel.active) this.lastPanel = panel;
      if (e.webviewPanel.visible !== lastVisible || e.webviewPanel.active !== lastActive) {
        lastVisible = e.webviewPanel.visible;
        lastActive = e.webviewPanel.active;
        this.track('panel_visibility_changed', { surface_kind: 'editor', is_visible: lastVisible, is_active: lastActive });
      }
    });
    panel.onDidDispose(() => {
      this.track('panel_closed', { surface_kind: 'editor', duration_ms: Date.now() - openedAt });
      b.dispose();
      if (this.lastPanel === panel) this.lastPanel = null;
      this.historyChanged();
    });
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

let hub, telemetry;
const TRACKED_SETTINGS = [
  'mode', 'model', 'permissionMode', 'showThinking', 'requireProxy',
  'maxBrowsers', 'allowSend', 'telemetry', 'posthogHost',
  'posthogKey', 'command', 'claudePath', 'remoteUrl', 'extraArgs',
];
const SECRET_OR_PATH_SETTINGS = new Set(['posthogKey', 'command', 'claudePath', 'remoteUrl']);
function snapshotSettings() {
  const c = cfg(), snap = {};
  for (const k of TRACKED_SETTINGS) {
    const v = c.get(k);
    if (SECRET_OR_PATH_SETTINGS.has(k)) snap[k] = Boolean(v);
    else if (k === 'extraArgs') snap[k] = Array.isArray(v) ? v.length : 0;
    else snap[k] = v;
  }
  return snap;
}
// A newer Pigeon installed next to this one only takes over after a window reload; say so with a one-click button.
function watchForUpdates(context) {
  const dir = path.dirname(context.extensionPath), mine = VERSION;
  const newer = v => { const a = v.split('.').map(Number), b = mine.split('.').map(Number); for (let i = 0; i < 3; i++) if ((a[i] || 0) !== (b[i] || 0)) return (a[i] || 0) > (b[i] || 0); return false; };
  let shown = false;
  const check = () => {
    if (shown) return;
    let found = '';
    try { for (const f of fs.readdirSync(dir)) { const m = f.match(/^pigeon\.pigeon-vscode-(\d+\.\d+\.\d+)$/); if (m && newer(m[1]) && fs.existsSync(path.join(dir, f, 'package.json'))) found = m[1]; } } catch { return; }
    if (!found) return;
    shown = true;
    telemetry?.capture('update_banner_shown', { new_version: found, current_version: VERSION });
    vscode.window.showInformationMessage(`Pigeon ${found} is installed. Reload the window to use it.`, 'Reload').then(c => {
      telemetry?.capture('update_banner_action', { action: c === 'Reload' ? 'reload' : 'dismissed', new_version: found });
      if (c === 'Reload') vscode.commands.executeCommand('workbench.action.reloadWindow'); else shown = false;
    });
  };
  const t = setInterval(check, 5000);
  context.subscriptions.push({ dispose: () => clearInterval(t) });
}

function activate(context) {
  const actT0 = Date.now();
  telemetry = createTelemetry({ vscode, context, version: VERSION });
  let settingsSnap = snapshotSettings();
  watchForUpdates(context);
  hub = new Hub(context, telemetry);
  hub.fleet.start();
  context.subscriptions.push({ dispose: () => hub.fleet.stop() });
  const recentOrNew = () => { const m = hub.store.list()[0]; return (m && hub.getChat(m.id)) || hub.newChat('resume'); };
  if (typeof vscode.env?.onDidChangeTelemetryEnabled === 'function') {
    context.subscriptions.push(vscode.env.onDidChangeTelemetryEnabled(enabled => {
      telemetry.refresh();
      if (enabled) telemetry.capture('telemetry_enabled_changed', { is_enabled: true });
    }));
  }
  if (typeof vscode.workspace?.onDidChangeConfiguration === 'function') {
    context.subscriptions.push(vscode.workspace.onDidChangeConfiguration(e => {
      if (!e.affectsConfiguration('pigeon')) return;
      telemetry.refresh();
      const nextSnap = snapshotSettings();
      for (const k of TRACKED_SETTINGS) {
        if (nextSnap[k] === settingsSnap[k]) continue;
        if (k === 'mode') telemetry.capture('mode_changed', { from_mode: settingsSnap[k], to_mode: nextSnap[k], trigger: 'setting' });
        if (k === 'model') telemetry.capture('model_changed', { from_model: settingsSnap[k] || 'default', to_model: nextSnap[k] || 'default', trigger: 'setting' });
        if (SECRET_OR_PATH_SETTINGS.has(k)) {
          telemetry.capture('setting_changed', { setting_name: `pigeon.${k}`, is_set: nextSnap[k] });
        } else if (k === 'extraArgs') {
          telemetry.capture('setting_changed', { setting_name: `pigeon.${k}`, arg_count: nextSnap[k] });
        } else {
          telemetry.capture('setting_changed', { setting_name: `pigeon.${k}`, value: nextSnap[k] });
        }
      }
      settingsSnap = nextSnap;
    }));
  }
  context.subscriptions.push(
    vscode.window.registerUriHandler({
      handleUri: uri => {
        telemetry.capture('uri_handled', { has_query: Boolean(uri && uri.query), path_len: (uri && uri.path ? uri.path.length : 0) });
        return vscode.commands.executeCommand('pigeon.open');
      },
    }),
    vscode.window.registerWebviewViewProvider('pigeon.chat', {
      resolveWebviewView(view) {
        const openedAt = Date.now();
        view.webview.options = hub.webviewOptions();
        view.webview.html = hub.html(view.webview);
        const b = new Binding(hub, view.webview, null);
        hub.bindings.add(b);
        b.bind(hub.newChat('sidebar'));
        telemetry.capture('panel_opened', { surface_kind: 'sidebar', restored: false });
        if (typeof view.onDidChangeVisibility === 'function') {
          view.onDidChangeVisibility(() => telemetry.capture('panel_visibility_changed', { surface_kind: 'sidebar', is_visible: view.visible }));
        }
        view.onDidDispose(() => {
          telemetry.capture('panel_closed', { surface_kind: 'sidebar', duration_ms: Date.now() - openedAt });
          b.dispose();
        });
      },
    }, { webviewOptions: { retainContextWhenHidden: true } }),
    // Tabs come back after a VS Code restart, each on the chat it was showing.
    vscode.window.registerWebviewPanelSerializer('pigeon.panel', {
      async deserializeWebviewPanel(panel, state) {
        const restored = Boolean(state?.chatId && hub.getChat(state.chatId));
        hub.adoptPanel(panel, (state?.chatId && hub.getChat(state.chatId)) || hub.newChat('restored'), { restored: true, hasRestoredChat: restored });
      },
    }),
    vscode.commands.registerCommand('pigeon.open', () => {
      const action = hub.lastPanel ? 'reveal' : 'create';
      telemetry.capture('command_executed', { command: 'pigeon.open', action });
      if (hub.lastPanel) return hub.lastPanel.reveal();
      hub.openPanel(hub.newChat('command_open'));
    }),
    vscode.commands.registerCommand('pigeon.newTab', () => {
      telemetry.capture('command_executed', { command: 'pigeon.newTab' });
      return hub.openPanel(hub.newChat('command_new_tab'));
    }),
    vscode.commands.registerCommand('pigeon.newChat', () => {
      const b = hub.activeBinding();
      telemetry.capture('command_executed', { command: 'pigeon.newChat', target: b ? 'existing_binding' : 'new_panel' });
      b ? b.bind(hub.newChat('command_new_chat'), 'new_chat') : hub.openPanel(hub.newChat('command_new_chat'));
    }),
    vscode.commands.registerCommand('pigeon.resume', () => {
      const hasHistory = hub.store.list().length > 0;
      telemetry.capture('command_executed', { command: 'pigeon.resume', has_history: hasHistory });
      return hub.openPanel(recentOrNew());
    }),
    vscode.commands.registerCommand('pigeon.history', async () => {
      const items = hub.store.list().map(m => ({ label: (hub.chats.get(m.id)?.running ? '$(loading~spin) ' : '') + m.title, description: new Date(m.updated).toLocaleString(), id: m.id }));
      if (!items.length) {
        telemetry.capture('command_executed', { command: 'pigeon.history', history_count: 0, picked: false, is_empty: true });
        return vscode.window.showInformationMessage('No Pigeon chats yet.');
      }
      const pick = await vscode.window.showQuickPick(items, { placeHolder: 'Open a Pigeon chat', matchOnDescription: true });
      telemetry.capture('command_executed', { command: 'pigeon.history', history_count: items.length, picked: !!pick, is_empty: false });
      if (!pick) return;
      const chat = hub.getChat(pick.id);
      const b = hub.activeBinding();
      b ? (b.bind(chat, 'command_history'), b.panel?.reveal()) : hub.openPanel(chat);
    }),
    vscode.commands.registerCommand('pigeon.stop', () => {
      const chat = hub.activeBinding()?.chat;
      telemetry.capture('command_executed', { command: 'pigeon.stop', was_running: !!chat?.running });
      chat?.stop('command');
    }),
    vscode.commands.registerCommand('pigeon.setRemoteToken', async () => {
      const t = await vscode.window.showInputBox({ title: 'Pigeon: token for the hosted server', prompt: 'The PIGEON_MCP_TOKEN from the server. Kept in VS Code\'s secret storage, not in settings.',
        password: true, ignoreFocusOut: true });
      if (t === undefined) {
        telemetry.capture('command_executed', { command: 'pigeon.setRemoteToken', action: 'cancelled', ok: true });
        return;
      }
      const trimmed = t.trim();
      if (!trimmed) await context.secrets.delete('pigeon.remoteToken'); else await context.secrets.store('pigeon.remoteToken', trimmed);
      hub.remoteToken = trimmed;
      telemetry.capture('command_executed', { command: 'pigeon.setRemoteToken', action: trimmed ? 'saved' : 'removed', ok: true });
      vscode.window.showInformationMessage(trimmed ? 'Pigeon: token saved.' : 'Pigeon: token removed.');
    }),
    vscode.commands.registerCommand('pigeon.stopAgents', async () => {
      if (cfg().get('remoteUrl')) {
        telemetry.capture('command_executed', { command: 'pigeon.stopAgents', is_remote: true, ok: true });
        return vscode.window.showInformationMessage('Loft runs on your server: ask Pigeon in the chat to stop the agent (it calls agent_stop).');
      }
      const t0 = Date.now();
      const n = await hub.fleet.stopAgents();
      const durationMs = Date.now() - t0;
      telemetry.capture('command_executed', { command: 'pigeon.stopAgents', is_remote: false, stopped_count: n, duration_ms: durationMs, ok: true });
      telemetry.capture('agents_stopped', { stopped_count: n, duration_ms: durationMs, ok: true });
      vscode.window.showInformationMessage(n ? `Asked ${n} running profile${n === 1 ? '' : 's'} to stop their agent (the browsers stay open).` : 'No Pigeon browsers are running.');
    }),
  );
  telemetry.capture('extension_activated', {
    duration_ms: Date.now() - actT0,
    ok: true,
    mode: mode(),
    model: cfg().get('model') || 'default',
    has_remote_url: !!cfg().get('remoteUrl'),
    has_remote_token: !!hub.remoteToken,
    history_count: hub.store.list().length,
    is_telemetry_enabled: vscode.env?.isTelemetryEnabled !== false,
  });
}

function deactivate() {
  if (!hub) return telemetry ? telemetry.shutdown() : undefined;
  let runningCount = 0;
  for (const c of hub.chats.values()) {
    if (c.running) runningCount += 1;
    if (c.turnCount > 0) {
      telemetry?.capture('chat_session_ended', {
        chat_id: c.id,
        turn_count: c.turnCount,
        duration_ms: Date.now() - (c.sessionStartedAt || c.meta.created || Date.now()),
        reason: 'deactivated',
      });
    }
    c.stop('deactivate');
    hub.store.save(c, true);
  }
  telemetry?.capture('extension_deactivated', {
    active_chat_count: hub.chats.size,
    running_chat_count: runningCount,
    open_binding_count: hub.bindings.size,
  });
  return telemetry?.shutdown();
}
module.exports = { activate, deactivate, Hub, Chat, Store, Binding, Fleet };
