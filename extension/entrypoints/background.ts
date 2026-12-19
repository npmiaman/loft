import { defineBackground } from 'wxt/utils/define-background';
import { checkReplies, postOpportunity, postWarmupItem, scanActivePage, scheduledTick, sendLeadNow, startAgent, stopAgent } from '../lib/agent';
import * as store from '../lib/storage';
import { resumeDms } from '../lib/governor';
import { testKey } from '../lib/llm';
import { redditJson } from '../lib/brain';
import { postsFromProblems, resumeScout, scoutRunning, startScout, stopScout, thinkOnly, writeForQueued } from '../lib/scout/run';
import { isRunning } from '../lib/agent';
import { reloadIfUpdated, startupBuild } from '../lib/loft';

// Firefox has no chrome.sidePanel; its equivalent is sidebarAction (opened from a user gesture such as a click).
const sidebar = (globalThis as any).browser?.sidebarAction as { open(): Promise<void>; toggle(): Promise<void> } | undefined;

/** The signed-in Reddit account. Asked from inside an open Reddit tab first (a request as the page, with its cookies); from here
 *  only if no tab can answer. `error` says why when neither could tell: an empty name alone means "signed out". */
async function whoAmI(): Promise<{ name: string; error?: string }> {
  let why = '';
  const tabs = await chrome.tabs.query({ url: ['*://www.reddit.com/*', '*://old.reddit.com/*'] }).catch(() => []);
  for (const t of tabs) {
    if (t.id == null) continue;
    const r = await chrome.tabs.sendMessage(t.id, { target: 'page', cmd: 'me' }).catch(() => null) as { ok: boolean; name?: string; error?: string } | null;
    if (r?.ok) return { name: r.name ?? '' };
    if (r?.error) why = r.error;
  }
  try {
    const j = await redditJson('/api/me.json');
    return { name: (j?.data?.name ?? j?.name ?? '') as string };
  } catch (e) {
    return { name: '', error: why || `couldn't ask Reddit (${(e as Error).message})` };
  }
}

export default defineBackground(() => {
  resumeScout().catch(() => {});
  // Inside Loft: when Loft installs a newer Pigeon build, reload into it by itself (never in the middle of a run or a scout).
  startupBuild().catch(() => {});
  const busy = () => isRunning() || scoutRunning();
  chrome.alarms.create('pigeon-build', { periodInMinutes: 0.5 });
  chrome.sidePanel?.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});
  // The toolbar button: on a Reddit tab, the floating Pigeon window over the page; anywhere else, the side panel (Firefox needs the
  // sidebar call made right away, inside the click, so the choice is made from the tab's address without waiting on anything).
  chrome.action.onClicked.addListener((tab) => {
    if (tab?.id != null && /^https:\/\/([a-z0-9-]+\.)?reddit\.com\//.test(tab.url ?? '')) {
      chrome.tabs.sendMessage(tab.id, { target: 'page', cmd: 'float-toggle' }).catch(() => { sidebar?.open().catch(() => {}); });
      return;
    }
    sidebar?.toggle().catch(() => {}); // Chrome opens the panel via setPanelBehavior
  });

  chrome.runtime.onInstalled.addListener(() => {
    chrome.contextMenus.removeAll(() => {
      chrome.contextMenus.create({ id: 'scan-page', title: 'Pigeon: queue everyone on this page', contexts: ['page'], documentUrlPatterns: ['*://*.reddit.com/*'] });
      chrome.contextMenus.create({ id: 'open-panel', title: 'Pigeon: open panel', contexts: ['page'] });
    });
    chrome.alarms.create('tick', { periodInMinutes: 15 });
  });

  chrome.contextMenus.onClicked.addListener(async (info, tab) => {
    if (sidebar) sidebar.open().catch(() => {});
    else if (tab?.windowId != null) chrome.sidePanel.open({ windowId: tab.windowId }).catch(() => {});
    if (info.menuItemId === 'scan-page') {
      try {
        await scanActivePage(true);
      } catch (e) {
        store.log('error', (e as Error).message);
      }
    }
  });

  chrome.alarms.onAlarm.addListener((a) => {
    if (a.name === 'tick') scheduledTick().catch((e) => store.log('error', String(e)));
    if (a.name === 'pigeon-build') reloadIfUpdated(busy, () => {
      store.log('info', 'Loft installed a newer Pigeon build: reloading into it');
      setTimeout(() => chrome.runtime.reload(), 400); // let the log line save first
    }).catch(() => {});
  });

  chrome.runtime.onMessage.addListener((msg, _sender, send) => {
    if (msg?.target === 'page') return; // handled by the content script
    const reply = (p: Promise<unknown>) => {
      p.then((r) => send({ ok: true, ...(r as object | undefined) })).catch((e) => send({ ok: false, error: String(e?.message ?? e) }));
      return true;
    };
    switch (msg?.type) {
      case 'agent:start': return reply(startAgent(msg.mode));
      case 'agent:stop':
      case 'user-stop': stopAgent(); send({ ok: true }); return;
      case 'lead:send': return reply(sendLeadNow(msg.username));
      case 'comment:post': return reply(postOpportunity(msg.id));
      case 'warmup:post': return reply(postWarmupItem(msg.id));
      case 'replies:check': return reply(checkReplies().then((n) => ({ replies: n })));
      case 'dm:resume': return reply(resumeDms().then(() => { store.log('info', 'DMs resumed by you'); }));
      case 'key:test': return reply(testKey(String(msg.key ?? ''), String(msg.model ?? 'deepseek-flash')).then((r) => ({ result: r })));
      case 'reddit:me': return reply(whoAmI());
      case 'scout:start': return reply(startScout());
      case 'scout:stop': stopScout(); send({ ok: true }); return;
      case 'scout:think': return reply(thinkOnly(String(msg.icp ?? '')).then((map) => ({ problems: map.problems.length })));
      case 'scout:write': return reply(writeForQueued().then((n) => ({ written: n })));
      case 'scout:posts': return reply(postsFromProblems().then((p) => ({ posts: p.length })));
      case 'page:scan': return reply(scanActivePage(!!msg.skipScoring));
      default: return;
    }
  });
});
