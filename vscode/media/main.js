(function () {
  const vscode = acquireVsCodeApi();
  const track = (event, properties) => {
    try { vscode.postMessage({ type: 'telemetry', event, properties: properties || {} }); } catch {}
  };
  const $ = (h) => { const t = document.createElement('template'); t.innerHTML = h.trim(); return t.content.firstChild; };
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));


  const BASE = document.currentScript.src;
  const MASCOT = { idle: 'standing.png', working: 'scooter.png', reading: 'emote-1.png', happy: 'emote-2.png', delivering: 'emote-3.png', tired: 'emote-4.png', done: 'emote-5.png', alarmed: 'emote-6.png' };
  const mascotUrl = k => new URL(MASCOT[k] || MASCOT.idle, BASE).href;
  const pigeonImg = (h, id) => `<img ${id ? `id="${id}" ` : ''}src="${mascotUrl('idle')}" height="${h}" alt="Pigeon" style="height:${h}px;width:auto">`;
  let mascotTimer = null, mascotState = 'idle';
  function mascot(state, resetMs) {
    mascotState = state; clearTimeout(mascotTimer);
    document.querySelectorAll('img[data-mascot],#hmas').forEach(i => { i.src = mascotUrl(state); });
    if (resetMs) mascotTimer = setTimeout(() => mascot(running ? 'working' : 'idle'), resetMs);
  }

  const PLUS_SVG = '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"><path d="M8 3v10M3 8h10"/></svg>';
  const SLASH_SVG = '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"><rect x="2.5" y="2.5" width="11" height="11" rx="2"/><path d="M9.6 5L6.4 11"/></svg>';
  const app = document.getElementById('app');
  app.innerHTML = `
    <header><span class="ctitle untitled" id="ctitle" title="Click to rename">Untitled</span><span class="sp"></span>
      <span class="chip" id="fleet" hidden></span>
      <span class="chip bad" id="conn" hidden></span>
      <button class="ib" id="hist" title="Chat history"><svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.3"><circle cx="8" cy="8" r="6"/><path d="M8 4.5V8l2.5 1.5"/></svg></button>
      <button class="ib" id="new" title="New chat (opens a new tab)"><svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.3"><path d="M8 3v10M3 8h10"/></svg></button></header>
    <div id="histPanel" hidden><input id="histQ" placeholder="Search chats…"><div id="histList"></div></div>
    <div id="stale" hidden>Pigeon was updated. Reload the window to finish. <button>Reload window</button></div>
    <div id="log"></div>
    <footer><div class="box"><div id="atts"></div><textarea id="in" rows="1" placeholder="Ask Pigeon… @ for files and folders, @browser: to browse the web"></textarea>
      <div class="bar">
        <button class="ib" id="plus" title="Attach files, add context, browse the web">${PLUS_SVG}</button>
        <button class="ib" id="slash" title="Commands (type /)">${SLASH_SVG}</button>
        <button class="model" id="model" title="Switch model"></button><span class="sp"></span>
        <button class="mode" id="send"><span class="mi"></span><span class="ml"></span></button>
        <button class="go" id="go" title="Send">↑</button></div></div>
    <div id="modeMenu" hidden></div>
    <div id="atMenu" class="pop at" hidden></div><div id="plusMenu" class="pop" hidden></div><div id="slashMenu" class="pop" hidden></div><div id="modelMenu" class="pop" hidden></div></footer>`;
  const log = document.getElementById('log'), input = document.getElementById('in'), go = document.getElementById('go');
  let lastFailed = false, running = false, cur = null, working = null, cards = {}, hidden = {};

  // --- tool presentation -------------------------------------------------------------------------------------------
  // every tool's icon, title and LIVE rule come from tools.js (also what the node tests and the server-drift test read)
  const { present, arg: catalogArg, isLive, short } = window.PigeonTools;
  const pretty = n => n.replace(/^mcp__pigeon__/, '').replace(/_/g, ' ');
  function fmtInput(i) { try { return JSON.stringify(i, null, 2); } catch { return String(i); } }
  // Claude Code style: a short argument next to the tool name, and the real input (not JSON) in the IN block.
  const base = f => String(f || '').split('/').pop();
  function toolArg(name, i = {}) {
    if (name === 'Read') return base(i.file_path);
    if (name === 'Bash') return i.description || String(i.command || '').split('\n')[0];
    if (name === 'WebSearch') return i.query || '';
    if (name === 'WebFetch') { try { return new URL(i.url).host; } catch { return i.url || ''; } }
    if (name === 'Glob' || name === 'Grep') return i.pattern || '';
    return catalogArg(name, i);
  }
  function toolIn(name, i = {}) {
    if (name === 'Bash') return i.command || '';
    if (name === 'Read') return i.file_path || '';
    if (name === 'WebSearch') return i.query || '';
    if (name === 'WebFetch') return i.url || '';
    return Object.keys(i).length ? fmtInput(i) : '';
  }

  // --- tiny markdown -----------------------------------------------------------------------------------------------
  // Decision options: Claude ends a message with <options question="…">- label | detail</options>; we render buttons.
  const OPT_RE = /<options(?:\s+question="([^"]*)")?\s*>([\s\S]*?)<\/options>/i;
  function splitOptions(src) {
    const m = src.match(OPT_RE);
    if (!m) return { body: src.replace(/<options[\s\S]*$/i, '').trimEnd(), opts: null }; // hide a half-streamed block
    const items = m[2].split('\n').map(l => l.replace(/^\s*(?:[-*•]|\d+[.)])\s*/, '').trim()).filter(Boolean).map(l => {
      const [label, ...rest] = l.split(/\s+[|—–]\s+|\s+-\s+/);
      return { label: label.replace(/\*\*/g, '').trim(), detail: rest.join(' — ').trim() };
    }).filter(o => o.label).slice(0, 6);
    return { body: src.replace(OPT_RE, '').trimEnd(), opts: items.length ? { q: (m[1] || '').trim(), items } : null };
  }
  let openOpts = null; // the latest unanswered options card
  function renderOptions(o) {
    track('ui_options_shown', { option_count: o.items.length });
    const el = $(`<div class="opts tline">${o.q ? `<div class="oq">${esc(o.q)}</div>` : ''}
      ${o.items.map((it, i) => `<button class="oi" data-label="${esc(it.label)}"><span class="on">${i + 1}</span><span class="ot"><b>${esc(it.label)}</b>${it.detail ? `<small>${esc(it.detail)}</small>` : ''}</span></button>`).join('')}
      <div class="oi other" role="button" tabindex="0"><span class="on">${o.items.length + 1}</span><span class="ot"><b>Something else…</b><small>Type your own answer</small>
        <input class="oin" type="text" placeholder="Type your answer, then Enter" hidden></span></div></div>`);
    el._q = o.q;
    const other = el.querySelector('.other'), oin = other.querySelector('.oin');
    const closeOther = () => { other.classList.remove('editing'); oin.hidden = true; oin.value = ''; };
    other._open = () => { other.classList.add('editing'); oin.hidden = false; oin.focus(); track('ui_options_other_opened'); };
    el.addEventListener('click', e => {
      if (el.classList.contains('done') || running || e.target === oin) return;
      const b = e.target.closest('.oi'); if (!b) return;
      if (b === other) { other._open(); return; }
      const idx = [...el.querySelectorAll('.oi')].indexOf(b);
      const via = b._via || 'click';
      delete b._via;
      track('ui_option_selected', { option_index: idx, is_other: false, via });
      vscode.postMessage({ type: 'send', text: b.dataset.label, attachments: [], web: false, source: 'option_button' });
    });
    oin.addEventListener('keydown', e => {
      e.stopPropagation(); // keep digits and Enter out of the global shortcuts
      if (e.key === 'Escape') { e.preventDefault(); closeOther(); input.focus(); }
      else if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        const t = oin.value.trim(); if (!t || running) return;
        track('ui_option_selected', { option_index: o.items.length, is_other: true, via: 'enter' });
        vscode.postMessage({ type: 'send', text: t, attachments: [], web: false, source: 'option_other' });
      }
    });
    return el;
  }
  function settleOptions(answer) {
    if (!openOpts) return;
    const el = openOpts; openOpts = null;
    // Fold the answered card into one line: the question and what was chosen.
    const label = [...el.querySelectorAll('.oi[data-label]')].find(b => b.dataset.label === answer)?.dataset.label || answer;
    const CHECK = '<svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 8.5l3 3 6-7"/></svg>';
    el.className = 'opts tline answered';
    el.innerHTML = `${el._q ? `<span class="aq">${esc(el._q)}</span>` : '<span class="aq">You chose</span>'}<span class="aa">${CHECK}${esc(label || 'Answered')}</span>`;
  }


  // Markdown subset: fenced code, paragraphs, - and 1. lists, headings, rules, **bold**, *italic*, `code`, r/ and u/ mentions.
  function md(src) {
    const inl = t => esc(t).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
      .replace(/(^|[\s(])\*([^*\s][^*]*?)\*(?=[\s).,;:!?]|$)/g, '$1<i>$2</i>');
    function block(text) {
      const out = []; let para = [], list = null, kind = '';
      const flushP = () => { if (para.length) { out.push(`<p>${para.map(inl).join('<br>')}</p>`); para = []; } };
      const flushL = () => { if (list) { out.push(`<${kind}>${list.map(x => `<li>${inl(x)}</li>`).join('')}</${kind}>`); list = null; } };
      for (const line of text.split('\n')) {
        let m;
        if (!line.trim()) { flushP(); flushL(); }
        else if ((m = line.match(/^\s*[-*•] +(.*)/))) { flushP(); if (kind !== 'ul') flushL(); kind = 'ul'; (list = list || []).push(m[1]); }
        else if ((m = line.match(/^\s*\d+[.)] +(.*)/))) { flushP(); if (kind !== 'ol') flushL(); kind = 'ol'; (list = list || []).push(m[1]); }
        else if ((m = line.match(/^#{1,6} +(.*)/))) { flushP(); flushL(); out.push(`<h4>${inl(m[1])}</h4>`); }
        else if (/^\s*([-*_])\1{2,}\s*$/.test(line)) { flushP(); flushL(); out.push('<hr>'); }
        else if (list && /^\s{2,}\S/.test(line)) list[list.length - 1] += ' ' + line.trim(); // wrapped list item
        else { flushL(); para.push(line); }
      }
      flushP(); flushL();
      return out.join('');
    }
    return src.split(/```(?:[\w-]*)\n?([\s\S]*?)(?:```|$)/g)
      .map((p, i) => i % 2 ? `<pre><code>${esc(p.replace(/\n$/, ''))}</code></pre>` : block(p)).join('');
  }

  // --- rendering ---------------------------------------------------------------------------------------------------
  // Follow new output only while the reader is at the bottom. Any upward scroll (wheel, trackpad, keys, scrollbar)
  // releases it; scrolling back to the bottom re-attaches. Sending a message re-attaches too.
  let stick = true, lastTop = 0;
  const scroll = () => { log.scrollTop = log.scrollHeight; lastTop = log.scrollTop; };
  const nearBottom = () => stick;
  function setStick(next, trigger) {
    if (next === stick) return;
    stick = next;
    track(next ? 'ui_scroll_to_bottom' : 'ui_scroll_detached', { trigger: trigger || 'scroll' });
  }
  log.addEventListener('wheel', e => { if (e.deltaY < 0) setStick(false, 'wheel'); }, { passive: true });
  log.addEventListener('scroll', () => {
    const gap = log.scrollHeight - log.scrollTop - log.clientHeight;
    if (log.scrollTop < lastTop - 1) setStick(false, 'scroll');
    if (gap < 6) setStick(true, 'scroll');
    lastTop = log.scrollTop;
  });
  log.addEventListener('toggle', e => {
    const el = e.target;
    if (!el || el.tagName !== 'DETAILS') return;
    if (el._knownOpen === el.open) return;
    el._knownOpen = el.open;
    if (el.classList.contains('card')) {
      track('ui_card_toggled', { card_kind: 'tool', is_open: el.open, tool_name: short(el._tool || ''), badge: el._badge || 'none' });
    } else if (el.classList.contains('acts')) {
      track('ui_card_toggled', { card_kind: 'activity_group', is_open: el.open });
    } else if (el.classList.contains('thought')) {
      track('ui_card_toggled', { card_kind: 'thought', is_open: el.open });
    }
  }, true);
  // Each user message starts a turn; everything until the next message goes inside it, so the message can stay
  // pinned to the top while you read its reply (like Claude Code) and hand over to the next one.
  let turn = null, grp = null;
  // Consecutive thinking + tool calls collapse into one activity row ("Read 4 files, ran 7 commands, thought 14s").
  // The active group stays open so the work is visible live; it folds up as soon as the reply starts.
  const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;
  function inGroup(el) {
    if (!grp) {
      grp = add($('<details class="acts tline" open><summary><span class="as"></span><span class="chev">›</span></summary><div class="al"></div></details>'));
      grp._knownOpen = true;
    }
    grp.querySelector('.al').appendChild(el);
    updGroup(grp);
    if (nearBottom()) scroll();
    return el;
  }
  function updGroup(g) {
    if (!g) return;
    let ms = 0, read = 0, bash = 0, web = 0, pig = 0, other = 0, failed = 0;
    for (const it of g.querySelector('.al').children) {
      if (it.classList.contains('thought')) ms += it._ms || 0;
      else if (it._tool) {
        const n = it._tool;
        if (n === 'Read') read++; else if (n === 'Bash') bash++; else if (n === 'WebSearch' || n === 'WebFetch') web++;
        else if (n.startsWith('mcp__pigeon__')) pig++; else other++;
        if (it.classList.contains('error')) failed++;
      }
    }
    const parts = [];
    if (pig) parts.push(plural(pig, 'Pigeon step'));
    if (read) parts.push(`read ${plural(read, 'file')}`);
    if (bash) parts.push(`ran ${plural(bash, 'command')}`);
    if (web) parts.push(`searched the web${web > 1 ? ` ${web}×` : ''}`);
    if (other) parts.push(`used ${plural(other, 'tool')}`);
    if (ms) parts.push(parts.length ? `thought ${fmtDur(ms)}` : `Thought for ${fmtDur(ms)}`);
    let t = parts.join(', ') || 'Working';
    t = t.charAt(0).toUpperCase() + t.slice(1);
    g.querySelector('.as').innerHTML = esc(t) + (failed ? ` <span class="afail">· ${failed} failed</span>` : '');
    g.classList.toggle('failed', !!failed);
  }
  function closeGroup() { if (grp) { grp.open = false; grp._knownOpen = false; grp = null; } }
  function add(el) {
    const nb = nearBottom(), parent = turn || log;
    if (working && el !== working && working.parentNode === parent) parent.insertBefore(el, working); else parent.appendChild(el);
    if (nb) scroll(); return el;
  }
  function clearEmpty() { log.querySelector('.empty')?.remove(); }
  function showEmpty() {
    const sug = ['What\'s hot in r/webdev right now?', 'Check the status of my browser profile', 'Read this thread and draft a reply: <url>'];
    const e = add($(`<div class="empty"><div class="big"><span class="pg bob">${pigeonImg(150)}</span></div><h1 class="hero">Pigeon</h1><div class="sug">${sug.map(s => `<button>${esc(s)}</button>`).join('')}</div></div>`));
    track('ui_empty_state_shown');
    e.querySelectorAll('button').forEach((b, i) => b.onclick = () => {
      track('ui_suggestion_clicked', { suggestion_index: i });
      input.value = sug[i]; input.focus();
    });
  }
  // Claude Code-style spinner: cycling glyph, rotating verb, elapsed time for the whole turn.
  const GLYPHS = ['·', '✢', '✳', '✶', '✻', '✽', '✻', '✶', '✳', '✢'];
  const VERBS = ['Thinking', 'Cogitating', 'Combobulating', 'Pondering', 'Ruminating', 'Percolating', 'Noodling', 'Mulling',
    'Brewing', 'Conjuring', 'Musing', 'Wrangling', 'Schlepping', 'Discombobulating', 'Contemplating', 'Deliberating',
    'Simmering', 'Marinating', 'Puzzling', 'Spelunking', 'Cooing', 'Pecking', 'Fluttering', 'Homing', 'Flapping', 'Strutting'];
  let turnStart = Date.now(), spinTimer = null, verbTimer = null, verb = 'Thinking', turnTokens = 0, thinkingNow = false, curThink = null, lastThought = null;
  const PAST = ['Brewed', 'Cooked', 'Baked', 'Churned', 'Crunched', 'Simmered', 'Marinated', 'Noodled', 'Pondered', 'Flew'];
  const fmtTok = n => n >= 1000 ? (n / 1000).toFixed(1).replace(/\.0$/, '') + 'k' : String(n);
  const fmtDur = ms => { const t = Math.max(1, Math.round(ms / 1000)); return t < 60 ? `${t}s` : `${Math.floor(t / 60)}m ${t % 60}s`; };
  const pickVerb = () => { let v; do { v = VERBS[Math.floor(Math.random() * VERBS.length)]; } while (v === verb); verb = v; };
  function paintSpinner() {
    if (!working) return;
    const secs = Math.floor((Date.now() - turnStart) / 1000);
    working.querySelector('.v').textContent = verb + '…';
    working.querySelector('.t').textContent = `(${fmtDur(Date.now() - turnStart)}${turnTokens ? ` · ↓ ${fmtTok(turnTokens)} tokens` : ''}${thinkingNow ? ' · thinking' : ''} · esc to interrupt)`;
  }
  function setWorking(on) {
    if (on && working) return;
    clearInterval(spinTimer); clearInterval(verbTimer); spinTimer = verbTimer = null;
    working?.remove(); working = null;
    if (!on) return;
    working = $('<div class="working tline"><span class="g">✻</span><span class="v"></span><span class="t"></span></div>');
    add(working);
    let i = 0;
    spinTimer = setInterval(() => { if (working) working.querySelector('.g').textContent = GLYPHS[i++ % GLYPHS.length]; paintSpinner(); }, 120);
    verbTimer = setInterval(() => { pickVerb(); paintSpinner(); }, 3500);
    paintSpinner();
  }
  function endBot() { cur = null; }

  // Click the chat name to rename it (Enter saves, Esc cancels).
  function startRename() {
    const el = document.getElementById('ctitle');
    if (el.querySelector('input')) return;
    track('ui_chat_title_rename_started');
    const old = el.classList.contains('untitled') ? '' : el.textContent;
    const inp = document.createElement('input');
    inp.className = 'ctin'; inp.value = old; inp.placeholder = 'Name this chat';
    el.textContent = ''; el.appendChild(inp); inp.focus(); inp.select();
    let done = false;
    const finish = save => {
      if (done) return; done = true;
      const t = inp.value.replace(/\s+/g, ' ').trim();
      const saved = Boolean(save && t && t !== old);
      track('ui_chat_title_renamed', { saved, title_len: (save && t) ? t.length : 0 });
      setTitle(save && t ? t : old);
      if (saved) vscode.postMessage({ type: 'rename', title: t });
    };
    inp.addEventListener('keydown', e => { e.stopPropagation(); if (e.key === 'Enter') { e.preventDefault(); finish(true); } else if (e.key === 'Escape') { e.preventDefault(); finish(false); } });
    inp.addEventListener('blur', () => finish(true));
  }
  function setTitle(t) { const el = document.getElementById('ctitle'); el.textContent = t || 'Untitled'; el.title = 'Click to rename'; el.classList.toggle('untitled', !t); }
  const handlers = {
    title(m) { setTitle(m.title); },
    chatInfo(m) { setTitle(m.title); liveModel = ''; chatId = m.id; vscode.setState({ chatId: m.id }); document.getElementById('conn').hidden = true; closeHist(); },
    history(m) { histItems = m.items; chatId = m.current || chatId; if (!histPanel.hidden) renderHist(); },
    reset() { setWorking(false); turn = null; grp = null; openOpts = null; log.innerHTML = ''; cards = {}; cur = null; showEmpty(); },
    state(m) {
      running = m.running; go.textContent = running ? '■' : '↑'; go.classList.toggle('stop', running); go.title = running ? 'Stop' : 'Send'; if (running) mascot('working');
      const wasStaleHidden = stale.hidden;
      stale.hidden = m.v === UI_VERSION;
      if (wasStaleHidden && !stale.hidden) track('ui_stale_banner_shown', { host_version: m.v, ui_version: UI_VERSION });
      ui = { mode: MODE_INFO[m.mode] ? m.mode : (m.allowSend ? 'sends' : 'drafts'), model: m.model || '' }; renderMode();
      if (!running) setWorking(false);
    },
    user(m) { settleOptions(m.text); clearEmpty(); endBot(); stick = true; if (document.getElementById('ctitle').classList.contains('untitled')) setTitle((m.text || '').replace(/\s+/g, ' ').slice(0, 80));
      const chips = (m.attachments || []).map(a => `<span class="att">${a.kind === 'file' ? '📄' : a.kind === 'folder' ? '📁' : '✂️'} ${esc(a.label)}</span>`).join('') + (m.web ? '<span class="att">🌐 web</span>' : '');
      setWorking(false); grp = null;
      turn = $('<div class="turn"></div>'); log.appendChild(turn);
      add($(`<div class="uhead"><div class="msg user">${esc(m.text)}${chips ? `<div class="uatts">${chips}</div>` : ''}</div></div>`)); turnStart = Date.now(); verb = 'Thinking'; turnTokens = 0; thinkingNow = false; setWorking(true); },
    init(m) {
      liveModel = m.model || liveModel; renderMode();
      const c = document.getElementById('conn'); // only shown when something is wrong
      c.hidden = m.pigeon === 'connected';
      if (!c.hidden) {
        c.textContent = 'pigeon: ' + m.pigeon;
        c.title = 'The Pigeon MCP server did not start. Is the Loft app running (`pigeon app --no-window`) and the pigeon.command setting right?';
        track('ui_connection_error_chip_shown', { status: m.pigeon || 'unknown' });
      }
    },
    fleet(m) { // the Loft app, seen from the extension host: up/down, browsers running, any running profile with no proxy
      const c = document.getElementById('fleet');
      if (m.remote) { c.hidden = false; c.className = 'chip ok'; c.textContent = 'hosted'; c.title = 'Connected to a Pigeon server over HTTPS (pigeon.remoteUrl)'; return; }
      if (!m.up) { c.hidden = false; c.className = 'chip bad'; c.textContent = 'Loft app off'; c.title = 'The Loft app is not answering on 127.0.0.1:4410. Start it with `pigeon app --no-window`.'; return; }
      c.hidden = !m.running;
      c.className = 'chip ' + (m.noProxy ? 'bad' : 'ok');
      c.textContent = m.running + (m.running === 1 ? ' browser' : ' browsers') + (m.noProxy ? ` · ${m.noProxy} no proxy` : '');
      c.title = m.noProxy ? 'A running profile has no proxy: Reddit sees your own IP. Ask Pigeon to check the proxy.' : 'Loft browsers running now';
    },
    blockStart() { thinkingNow = false; closeGroup(); cur = add($('<div class="msg bot tline"></div>')); cur._raw = ''; },
    delta(m) { if (!cur) handlers.blockStart(); cur._raw += m.text; cur.innerHTML = md(splitOptions(cur._raw).body); if (nearBottom()) scroll(); },
    text(m) {
      closeGroup(); if (!cur) cur = add($('<div class="msg bot tline"></div>'));
      const { body, opts } = splitOptions(m.text);
      cur.innerHTML = md(body); if (!body.trim()) cur.remove();
      endBot();
      if (opts) { settleOptions(); openOpts = add(renderOptions(opts)); }
    },
    thinkStart() {
      endBot(); thinkingNow = true; verb = 'Thinking'; paintSpinner();
      curThink = inGroup($('<details class="thought tline" open><summary><span class="tg">✻</span><span class="tl">Thinking…</span></summary><div class="tb"></div></details>'));
      curThink._knownOpen = true;
      curThink._raw = '';
    },
    thinkDelta(m) {
      if (!curThink) handlers.thinkStart();
      curThink._raw += m.text; curThink.querySelector('.tb').textContent = curThink._raw.trim();
      if (nearBottom()) scroll();
    },
    thought(m) {
      const el = curThink || inGroup($('<details class="thought tline"><summary><span class="tg">✻</span><span class="tl"></span></summary><div class="tb"></div></details>'));
      const txt = (m.text || el._raw || '').trim();
      el.querySelector('.tb').textContent = txt;
      if (!txt) el.classList.add('empty-thought');
      el._label = `Thought for ${fmtDur(m.ms || 0)}`;
      el.querySelector('.tl').textContent = el._label;
      el._ms = m.ms || 0; el.open = false; el._knownOpen = false; lastThought = el; curThink = null; thinkingNow = false; paintSpinner();
      updGroup(el.closest('.acts'));
    },
    thinkTokens(m) { if (lastThought) lastThought.querySelector('.tl').textContent = `${lastThought._label} · ${fmtTok(m.n)} tokens`; },
    tokens(m) { turnTokens = m.out; paintSpinner(); },
    tool(m) {
      if (m.name === 'ToolSearch') { hidden[m.id] = 1; return; }
      endBot();
      const p = present(m.name, m.input);
      mascot(p.live ? 'delivering' : p.kind === 'read' ? 'reading' : 'working');
      const arg = toolArg(m.name, m.input), inp = toolIn(m.name, m.input);
      const badge = p.live ? 'live' : p.dry ? 'dry_run' : p.kind === 'fleet' ? 'fleet' : p.kind === 'proxy' ? 'network' : 'none';
      const c = inGroup($(`<details class="card tline run${p.live ? ' sendy' : ''}"><summary><span class="ico">${p.ico}</span><span class="ttl">${esc(p.title)}</span>${arg ? `<span class="targ">${esc(arg)}</span>` : ''}${p.live ? '<span class="badge live">LIVE</span>' : p.dry ? '<span class="badge">dry run</span>' : p.kind === 'fleet' ? '<span class="badge">fleet</span>' : p.kind === 'proxy' ? '<span class="badge">network</span>' : ''}<span class="st"></span></summary><div class="body">${inp ? `<div class="io"><span class="iol">IN</span><pre>${esc(inp)}</pre></div>` : ''}</div></details>`));
      c._tool = m.name; c._badge = badge; c._knownOpen = false; cards[m.id] = c; updGroup(c.closest('.acts'));
    },
    toolResult(m) {
      if (hidden[m.id]) return;
      const c = cards[m.id]; if (!c) return;
      c.classList.remove('run'); if (m.error) { c.classList.add('error'); mascot('alarmed', 2500); } else if (running) mascot('working');
      c.querySelector('.st').textContent = m.error ? 'failed' : 'done';
      const body = c.querySelector('.body');
      const out = $('<div class="io"><span class="iol">OUT</span><div class="ioc"></div></div>'), oc = out.querySelector('.ioc');
      for (const x of m.content) {
        if (x.t === 'image') oc.appendChild($(`<img src="${x.v}">`));
        else { let v = x.v; try { v = JSON.stringify(JSON.parse(v), null, 2); } catch {} if (v.trim()) oc.appendChild($(`<pre>${esc(v.slice(0, 6000))}</pre>`)); }
      }
      if (oc.childNodes.length) body.appendChild(out);
      if (!body.childNodes.length) c.classList.add('nobody');
      updGroup(c.closest('.acts'));
      setWorking(running);
    },
    result(m) { if (m.error) { lastFailed = true; mascot('tired', 4000); } if (m.error) add($(`<div class="msg err">${esc(m.error)}</div>`)); },
    error(m) { lastFailed = true; mascot('tired', 4000); setWorking(false); add($(`<div class="msg err">${esc(m.text)}</div>`)); },
    done(m) { setWorking(false); endBot(); closeGroup(); if (m.ms) add($(`<div class="worked">✻ ${PAST[Math.floor(Math.random() * PAST.length)]} for ${fmtDur(m.ms)}${m.tokens ? ` · ↓ ${fmtTok(m.tokens)} tokens` : ''}${m.thinking ? ` (${fmtTok(m.thinking)} thinking)` : ''}</div>`)); if (!lastFailed) mascot('done', 3500); lastFailed = false; },
  };
  window.addEventListener('message', e => handlers[e.data.type]?.(e.data));

  // --- input -------------------------------------------------------------------------------------------------------
  let pendingSlash = null;
  function submit() {
    if (running) {
      track('ui_button_clicked', { button: 'stop' });
      return vscode.postMessage({ type: 'stop', source: 'button' });
    }
    const { text: t, web } = takeWeb(input.value); if (!t && !attachments.length) return;
    if (t.startsWith('/') && runSlash(t, 'submit')) return;
    input.value = ''; input.style.height = 'auto'; closeAt('sent');
    const slashCommand = pendingSlash;
    pendingSlash = null;
    vscode.postMessage({ type: 'send', text: t, attachments, web, source: 'composer', slashCommand });
    attachments = []; renderAtts();
  }
  go.onclick = submit;
  document.addEventListener('keydown', e => {
    if (!openOpts || running || input.value || e.metaKey || e.ctrlKey || e.altKey || !/^[1-9]$/.test(e.key)) return;
    const b = openOpts.querySelectorAll('.oi')[+e.key - 1]; if (!b) return;
    e.preventDefault();
    if (b.classList.contains('other')) b._open();
    else { b._via = 'number_key'; b.click(); }
  });
  document.addEventListener('keydown', e => { if (e.key !== 'Escape') return; if (!atMenu.hidden) return closeAt('escape'); if (!menu.hidden) return closeMenu(); if (!histPanel.hidden) return closeHist(); if (running) vscode.postMessage({ type: 'stop', source: 'escape' }); });
  input.addEventListener('keydown', e => { if (atKey(e)) return; if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit(); } });
  const grow = () => { input.style.height = 'auto'; input.style.height = input.scrollHeight + 'px'; };
  input.addEventListener('input', () => { grow(); if (!input.value.trim()) pendingSlash = null; });
  document.getElementById('ctitle').onclick = startRename;
  document.getElementById('new').onclick = () => { track('ui_button_clicked', { button: 'new_tab' }); vscode.postMessage({ type: 'newTab' }); };

  // --- chat history dropdown ---------------------------------------------------------------------------------------
  let chatId = null, histItems = [], histSearchTimer = null;
  const histPanel = document.getElementById('histPanel'), histQ = document.getElementById('histQ'), histList = document.getElementById('histList');
  const ago = t => { const s = (Date.now() - t) / 1000; return s < 60 ? 'now' : s < 3600 ? `${Math.floor(s / 60)}m` : s < 86400 ? `${Math.floor(s / 3600)}h` : `${Math.floor(s / 86400)}d`; };
  function renderHist() {
    const q = histQ.value.trim().toLowerCase();
    const items = histItems.filter(i => !q || i.title.toLowerCase().includes(q));
    histList.innerHTML = items.length ? items.map(i => `<div class="hi${i.id === chatId ? ' cur' : ''}" data-id="${i.id}">
        <span class="hd">${i.running ? '<span class="hr">✻</span>' : i.open ? '<span class="ho">●</span>' : ''}</span>
        <span class="ht">${esc(i.title)}</span><span class="ha">${ago(i.updated)}</span>
        <button class="hx" data-del="${i.id}" title="Delete chat">×</button></div>`).join('')
      : `<div class="hempty">${histItems.length ? 'No matches' : 'No chats yet'}</div>`;
    return items.length;
  }
  function openHist() {
    const wasHidden = histPanel.hidden;
    histPanel.hidden = false; histQ.value = ''; renderHist(); histQ.focus();
    if (wasHidden) track('ui_history_opened', { item_count: histItems.length });
  }
  function closeHist() {
    if (!histPanel.hidden) track('ui_history_closed');
    histPanel.hidden = true;
  }
  document.getElementById('hist').onclick = e => {
    e.stopPropagation();
    track('ui_button_clicked', { button: 'history' });
    histPanel.hidden ? openHist() : closeHist();
  };
  histQ.oninput = () => {
    const count = renderHist();
    clearTimeout(histSearchTimer);
    histSearchTimer = setTimeout(() => {
      track('ui_history_searched', { query_len: histQ.value.trim().length, result_count: count });
    }, 300);
  };
  histList.onclick = e => {
    const del = e.target.closest('[data-del]');
    if (del) { e.stopPropagation(); track('ui_history_item_deleted'); vscode.postMessage({ type: 'delete', id: del.dataset.del }); return; }
    const row = e.target.closest('.hi');
    if (row) { track('ui_history_item_selected', { via: 'click' }); vscode.postMessage({ type: 'open', id: row.dataset.id }); closeHist(); }
  };
  histPanel.onclick = e => e.stopPropagation();
  document.addEventListener('click', closeHist);
  histQ.addEventListener('keydown', e => {
    if (e.key === 'Escape') { closeHist(); input.focus(); }
    if (e.key === 'Enter') { const first = histList.querySelector('.hi'); if (first) { track('ui_history_item_selected', { via: 'enter' }); vscode.postMessage({ type: 'open', id: first.dataset.id }); closeHist(); } }
  });
  // --- mode menu (like Claude Code's) ---------------------------------------------------------------------
  const IC = {
    plan: '<path d="M4.5 2.5h7v11h-7z"/><path d="M6.5 5.5h3M6.5 8h3M6.5 10.5h2"/>',
    drafts: '<path d="M3 13l.9-3.4 6.6-6.6 2.5 2.5-6.6 6.6z"/><path d="M9.3 4.2l2.5 2.5"/>',
    sends: '<path d="M2.5 7.6l11-5.1-5.1 11-1.6-4.3z"/><path d="M6.8 9.2l6.7-6.7"/>',
    check: '<path d="M3.5 8.5l3 3 6-7"/>',
  };
  const svg = (k, n = 16) => `<svg viewBox="0 0 16 16" width="${n}" height="${n}" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round">${IC[k]}</svg>`;
  const MODE_ORDER = ['drafts', 'plan', 'sends']; // Shift+Tab order; must match extension.js MODES
  const MODE_INFO = {
    drafts: ['Drafts only', 'Reads Reddit and drafts comments and DMs. Nothing is posted.'],
    plan: ['Plan', 'Explores and lays out a plan first. Takes no actions.'],
    sends: ['Sends on', 'Can post real comments and DMs from your profile.'],
  };
  let ui = { mode: 'drafts', model: '' }, liveModel = '', menuIdx = 0;
  const menu = document.getElementById('modeMenu');
  const prettyModel = id => {
    if (!id) return 'Default';
    const p = id.replace(/\[.*\]$/, '').replace(/^claude-/, '').replace(/-\d{8}$/, '').split('-');
    const name = p.find(x => /^[a-z]+$/i.test(x)) || p[0];
    const ver = p.filter(x => /^\d+$/.test(x)).join('.');
    return name.charAt(0).toUpperCase() + name.slice(1) + (ver ? ' ' + ver : '');
  };
  function renderMode() {
    const btn = document.getElementById('send');
    btn.className = 'mode m-' + ui.mode;
    btn.querySelector('.mi').innerHTML = svg(ui.mode, 14);
    btn.querySelector('.ml').textContent = MODE_INFO[ui.mode][0];
    btn.title = MODE_INFO[ui.mode][1] + ' (⇧Tab to switch)';
    document.getElementById('model').innerHTML = `${esc(ui.model ? prettyModel(ui.model) : liveModel ? prettyModel(liveModel) : 'Default model')} <span class="car">▾</span>`;
    if (!menu.hidden) renderMenu();
  }
  function renderMenu() {
    menu.innerHTML = `<div class="mh"><span>Mode</span><span><kbd>⇧</kbd><kbd>Tab</kbd> to switch</span></div>
      ${MODE_ORDER.map((k, i) => `<div class="mo${k === ui.mode ? ' sel' : ''}${i === menuIdx ? ' hot' : ''} m-${k}" data-mode="${k}">
        <span class="moi">${svg(k, 18)}</span>
        <span class="mot"><b>${MODE_INFO[k][0]}${k === 'sends' ? ' <i>LIVE</i>' : ''}</b><small>${MODE_INFO[k][1]}</small></span>
        <span class="mok">${k === ui.mode ? svg('check', 16) : ''}</span></div>`).join('')}
      <div class="mf">↑↓ choose · Enter select · Esc close</div>`;
  }
  function setMode(k, trigger) { // optimistic: the button updates now, the host persists and confirms
    if (!MODE_INFO[k]) return;
    ui.mode = k; renderMode();
    track('ui_mode_selected', { mode: k, trigger: trigger || 'menu' });
    vscode.postMessage({ type: 'setMode', mode: k, trigger: trigger || 'menu' });
  }
  const cycleMode = () => setMode(MODE_ORDER[(MODE_ORDER.indexOf(ui.mode) + 1) % MODE_ORDER.length], 'shift_tab');
  const openMenu = () => {
    if (typeof closePops === "function") closePops();
    menuIdx = Math.max(0, MODE_ORDER.indexOf(ui.mode));
    renderMenu();
    if (menu.hidden) track('ui_mode_menu_opened', { current_mode: ui.mode });
    menu.hidden = false;
  };
  const closeMenu = () => { if (!menu.hidden) track('ui_mode_menu_closed'); menu.hidden = true; };
  document.getElementById('send').onclick = e => { e.stopPropagation(); track('ui_button_clicked', { button: 'mode' }); menu.hidden ? openMenu() : closeMenu(); };
  menu.onclick = e => {
    e.stopPropagation();
    const mo = e.target.closest('[data-mode]');
    if (mo) { setMode(mo.dataset.mode, 'menu_click'); closeMenu(); input.focus(); }
  };
  document.addEventListener('click', closeMenu);
  // Shift+Tab works wherever focus is (textarea, buttons, menu), like Claude Code.
  document.addEventListener('keydown', e => {
    if (e.key === 'Tab' && e.shiftKey) {
      e.preventDefault(); e.stopPropagation();
      if (!menu.hidden) { menuIdx = (menuIdx + 1) % MODE_ORDER.length; setMode(MODE_ORDER[menuIdx], 'shift_tab'); }
      else cycleMode();
      return;
    }
    if (menu.hidden) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault(); menuIdx = (menuIdx + (e.key === 'ArrowDown' ? 1 : MODE_ORDER.length - 1)) % MODE_ORDER.length; renderMenu();
    } else if (e.key === 'Enter') { e.preventDefault(); setMode(MODE_ORDER[menuIdx], 'menu_enter'); closeMenu(); input.focus(); }
  }, true);

  // The webview files load fresh from disk, but the extension host only updates on a window reload.
  // If they disagree, say so instead of silently half-working.
  const UI_VERSION = '0.7.0';
  const stale = document.getElementById('stale');
  stale.querySelector('button').onclick = () => { track('ui_button_clicked', { button: 'reload_stale' }); vscode.postMessage({ type: 'reload' }); };

  // --- composer toolbar: + menu, / commands, model picker -------------------------------------------------------------
  let attachments = [];
  const { atToken, hasWeb, withWeb, takeWeb, removeToken } = window.PigeonCompose;
  const attIcon = k => (k === 'file' ? '📄' : k === 'folder' ? '📁' : '✂️');
  const atts = document.getElementById('atts');
  function renderAtts() { // attachments only: web browsing is the inline @browser: token in the text box
    atts.innerHTML = attachments.map((a, i) => `<span class="att">${attIcon(a.kind)} ${esc(a.label)}<button data-rm="${i}" title="Remove">×</button></span>`).join('');
    atts.hidden = !atts.innerHTML;
  }
  atts.onclick = e => {
    const r = e.target.closest('[data-rm]'); if (!r) return;
    const [removed] = attachments.splice(+r.dataset.rm, 1);
    if (removed) track('ui_attachment_removed', { kind: removed.kind });
    renderAtts(); input.focus();
  };
  handlers.attach = m => { for (const it of m.items) if (!attachments.some(a => a.label === it.label && a.path === it.path)) attachments.push(it); renderAtts(); input.focus(); };
  const toggleWeb = () => { input.value = withWeb(input.value, !hasWeb(input.value)); input.focus(); input.setSelectionRange(input.value.length, input.value.length); grow(); };

  const pops = ['plusMenu', 'slashMenu', 'modelMenu', 'atMenu'].map(id => document.getElementById(id));
  const [plusMenu, slashMenu, modelMenu, atMenu] = pops;
  const closePops = () => pops.forEach(p => { p.hidden = true; });
  function openPop(p, html) { closePops(); closeMenu(); p.innerHTML = html; p.hidden = false; }
  pops.forEach(p => { p.onclick = e => e.stopPropagation(); });
  document.addEventListener('click', closePops);

  const PICON = {
    upload: '<path d="M8 10.5V2.5M5 5.5l3-3 3 3"/><path d="M2.5 10v2.5a1 1 0 0 0 1 1h9a1 1 0 0 0 1-1V10"/>',
    context: '<path d="M4 2.5h5.5l2.5 2.5v8.5H4z"/><path d="M6 8.5c.7-.7 1.3.7 2 0s1.3.7 2 0M6 11c.7-.7 1.3.7 2 0s1.3.7 2 0"/>',
    web: '<circle cx="8" cy="8" r="5.5"/><path d="M2.5 8h11M8 2.5c-2 2-2 9 0 11M8 2.5c2 2 2 9 0 11"/>',
  };
  const picon = k => `<svg viewBox="0 0 16 16" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.15" stroke-linecap="round" stroke-linejoin="round">${PICON[k]}</svg>`;
  document.getElementById('plus').onclick = e => {
    e.stopPropagation();
    track('ui_button_clicked', { button: 'plus' });
    if (!plusMenu.hidden) return closePops();
    track('ui_plus_menu_opened', { has_web: hasWeb(input.value) });
    openPop(plusMenu, `<div class="pi" data-act="files">${picon('upload')}<span>Upload from computer</span></div>
      <div class="pi" data-act="context">${picon('context')}<span>Add context</span></div>
      <div class="pi" data-act="web">${picon('web')}<span>Browse the web</span>${hasWeb(input.value) ? '<span class="pk">on</span>' : ''}</div>`);
  };
  plusMenu.addEventListener('click', e => {
    const a = e.target.closest('[data-act]')?.dataset.act; if (!a) return;
    closePops();
    track('ui_plus_menu_selected', { action: a, web_enabled: a === 'web' ? !hasWeb(input.value) : undefined });
    if (a === 'files') vscode.postMessage({ type: 'pickFiles' });
    else if (a === 'context') vscode.postMessage({ type: 'pickContext' });
    else toggleWeb();
  });


  // --- the @ picker: type @ for files, folders, the editor's selection, or @browser: to let Claude browse the web ------------
  const AT_ICON = {
    folder: '<path d="M2 4.5a1 1 0 0 1 1-1h3l1.5 1.5H13a1 1 0 0 1 1 1V12a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1z"/>',
    file: '<path d="M4 2h5l3 3v9H4z"/><path d="M9 2v3h3M6 8.5c.7-.7 1.3.7 2 0M6 11c.7-.7 1.3.7 2 0"/>',
    web: PICON.web, selection: '<path d="M3 4h10M3 8h6M3 12h10"/>',
  };
  const atIcon = k => `<svg viewBox="0 0 16 16" width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.1" stroke-linecap="round" stroke-linejoin="round">${AT_ICON[k] || AT_ICON.file}</svg>`;
  let at = { tok: null, items: [], idx: 0, seq: 0, timer: null };
  const closeAt = (reason) => {
    clearTimeout(at.timer);
    if (!atMenu.hidden && reason !== 'picked') track('ui_at_picker_closed', { reason: reason || 'dismissed' });
    at.tok = null; at.items = []; atMenu.hidden = true;
  };
  function renderAt() {
    if (!at.items.length) return closeAt('empty');
    const wasHidden = atMenu.hidden;
    openPop(atMenu, at.items.map((it, i) => `<div class="pi at-i${i === at.idx ? ' hot' : ''}" data-i="${i}">${atIcon(it.kind)}<span class="an">${esc(it.name)}${it.kind === 'folder' ? '/' : ''}</span><span class="ad">${esc(it.dir || '')}</span></div>`).join(''));
    if (wasHidden) track('ui_at_picker_opened', { query_len: at.tok?.q?.length || 0, result_count: at.items.length });
    atMenu.querySelector('.hot')?.scrollIntoView({ block: 'nearest' });
  }
  function updateAt() {
    const tok = atToken(input.value, input.selectionStart);
    if (!tok || input.value.startsWith('/')) return closeAt('cleared');
    at.tok = tok; clearTimeout(at.timer);
    at.timer = setTimeout(() => vscode.postMessage({ type: 'atQuery', q: tok.q, seq: ++at.seq }), 50);
  }
  handlers.atItems = m => { if (m.seq !== at.seq || !at.tok) return; at.items = m.items || []; at.idx = 0; renderAt(); };
  function chooseAt(i) {
    const it = at.items[i], tok = at.tok; if (!it || !tok) return;
    track('ui_at_picker_picked', { kind: it.kind, query_len: tok.q.length, result_count: at.items.length });
    closeAt('picked');
    if (it.kind === 'web') { // becomes the inline @browser: token
      input.value = input.value.slice(0, tok.start) + '@browser: ' + input.value.slice(tok.end).replace(/^ /, '');
      input.setSelectionRange(tok.start + 10, tok.start + 10);
    } else {
      const r = removeToken(input.value, tok);
      input.value = r.text; input.setSelectionRange(r.caret, r.caret);
      const a = it.kind === 'selection' ? { kind: 'snippet', label: it.label, text: it.text, lang: it.lang } : { kind: it.kind, path: it.path, label: it.label };
      if (!attachments.some(x => x.kind === a.kind && x.path === a.path && x.label === a.label)) attachments.push(a);
      renderAtts();
    }
    input.focus(); grow();
  }
  // true when the key was the picker's
  function atKey(e) {
    if (atMenu.hidden || !at.items.length) return false;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); at.idx = (at.idx + (e.key === 'ArrowDown' ? 1 : -1) + at.items.length) % at.items.length; renderAt(); return true; }
    if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); chooseAt(at.idx); return true; }
    return false;
  }
  atMenu.addEventListener('mousedown', e => e.preventDefault()); // keep the caret in the text box
  atMenu.addEventListener('click', e => { const it = e.target.closest('[data-i]'); if (it) chooseAt(+it.dataset.i); });
  input.addEventListener('input', updateAt);
  input.addEventListener('click', updateAt);
  input.addEventListener('blur', () => setTimeout(() => { if (document.activeElement !== input) closeAt('blur'); }, 120));

  // models: ids from the current Claude family; '' = whatever the claude CLI defaults to
  const MODELS = [['', 'Default', 'Your Claude Code default'], ['claude-opus-5-5', 'Opus 5.5', 'Most capable'], ['claude-sonnet-5-5', 'Sonnet 5.5', 'Fast and capable'],
    ['claude-haiku-5-5', 'Haiku 5.5', 'Fastest'], ['claude-fable-5-2', 'Fable 5.2', '']];
  function openModelMenu() {
    track('ui_model_menu_opened', { current_model: ui.model || 'default' });
    openPop(modelMenu, `<div class="ph">Model</div>` + MODELS.map(([id, name, d]) => `<div class="pi${id === ui.model ? ' sel' : ''}" data-model="${id}">
      <span class="pm"><b>${name}</b>${d ? `<small>${d}</small>` : ''}</span>${id === ui.model ? svg('check', 15) : ''}</div>`).join('')
      + `<div class="mf">Applies from the next message</div>`);
  }
  document.getElementById('model').onclick = e => { e.stopPropagation(); track('ui_button_clicked', { button: 'model' }); modelMenu.hidden ? openModelMenu() : closePops(); };
  modelMenu.addEventListener('click', e => {
    const it = e.target.closest('[data-model]'); if (!it) return;
    ui.model = it.dataset.model; liveModel = ''; renderMode(); closePops(); input.focus();
    track('ui_model_selected', { model: ui.model || 'default' });
    vscode.postMessage({ type: 'setModel', model: ui.model });
  });

  // slash commands: actions run at once; prompts drop a starter into the box
  const COMMANDS = [
    ['new', 'Start a new chat in a new tab', () => vscode.postMessage({ type: 'newTab' })],
    ['history', 'Open chat history', () => setTimeout(openHist)],
    ['model', 'Switch model', () => setTimeout(openModelMenu)],
    ['drafts', 'Mode: drafts only', () => setMode('drafts', 'slash')],
    ['plan', 'Mode: plan first', () => setMode('plan', 'slash')],
    ['sends', 'Mode: sends on (live)', () => setMode('sends', 'slash')],
    ['web', 'Turn web browsing on or off', toggleWeb],
    ['attach', 'Upload files from your computer', () => vscode.postMessage({ type: 'pickFiles' })],
    ['context', 'Add a file or selection as context', () => vscode.postMessage({ type: 'pickContext' })],
    ['status', 'Is my profile ready to run the agent?', 'Check my Pigeon profile status and tell me whether the agent can run.'],
    ['feed', "What's hot in a subreddit", "What's hot in r/"],
    ['draft', 'Read a thread and draft a reply', 'Read this thread and draft a reply: '],
    ['dm', 'Draft a DM to someone', 'Draft a DM to u/'],
    ['leads', 'Find people to reach out to', 'Find people on Reddit to reach out to for '],
    ['stop', 'Stop the current run', () => vscode.postMessage({ type: 'stop', source: 'slash' })],
  ];
  let slashIdx = 0, slashList = [];
  function renderSlash(q, trigger) {
    slashList = COMMANDS.filter(([n, d]) => n.startsWith(q) || (q.length > 1 && d.toLowerCase().includes(q)));
    if (!slashList.length) return closePops();
    slashIdx = Math.min(slashIdx, slashList.length - 1);
    const wasHidden = slashMenu.hidden;
    openPop(slashMenu, `<div class="ph">Commands</div>` + slashList.map(([n, d, f], i) => `<div class="pi${i === slashIdx ? ' hot' : ''}" data-cmd="${n}">
      <span class="sn">/${n}</span><span class="sd">${esc(d)}</span>${typeof f === 'string' ? '<span class="pk">prompt</span>' : ''}</div>`).join(''));
    if (wasHidden) track('ui_slash_menu_opened', { trigger: trigger || 'typing' });
    slashMenu.querySelector('.hot')?.scrollIntoView({ block: 'nearest' });
  }
  function choose(cmd, trigger) {
    const c = COMMANDS.find(x => x[0] === cmd); if (!c) return false;
    closePops();
    const isPrompt = typeof c[2] === 'string';
    track('ui_slash_command_executed', { command: cmd, kind: isPrompt ? 'prompt' : 'action', trigger: trigger || 'menu_click' });
    if (isPrompt) { pendingSlash = cmd; input.value = c[2]; input.focus(); input.setSelectionRange(input.value.length, input.value.length); }
    else { input.value = ''; c[2](); }
    input.dispatchEvent(new Event('input'));
    return true;
  }
  function runSlash(t, trigger) { return /^\/\w+$/.test(t) && choose(t.slice(1).toLowerCase(), trigger); }
  document.getElementById('slash').onclick = e => {
    e.stopPropagation();
    track('ui_button_clicked', { button: 'slash' });
    if (!slashMenu.hidden) return closePops();
    input.value = '/'; input.focus(); slashIdx = 0; renderSlash('', 'button');
  };
  slashMenu.addEventListener('click', e => { const it = e.target.closest('[data-cmd]'); if (it) choose(it.dataset.cmd, 'menu_click'); });
  input.addEventListener('input', () => {
    const m = input.value.match(/^\/(\w*)$/);
    if (m) renderSlash(m[1].toLowerCase(), 'typing'); else if (!slashMenu.hidden) closePops();
  });
  document.addEventListener('keydown', e => {
    if (slashMenu.hidden) { if (e.key === 'Escape' && pops.some(p => !p.hidden)) { e.preventDefault(); e.stopPropagation(); closePops(); } return; }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault(); e.stopPropagation();
      slashIdx = (slashIdx + (e.key === 'ArrowDown' ? 1 : slashList.length - 1)) % slashList.length;
      renderSlash((input.value.match(/^\/(\w*)$/) || [, ''])[1].toLowerCase(), 'typing');
    } else if ((e.key === 'Enter' && !e.shiftKey) || (e.key === 'Tab' && !e.shiftKey)) {
      e.preventDefault(); e.stopPropagation(); choose(slashList[slashIdx][0], 'menu_key');
    } else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closePops(); }
  }, true);
  renderAtts();

  showEmpty();
  vscode.postMessage({ type: 'ready' });
})();
