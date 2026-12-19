// The Pigeon panel as a floating window over the Reddit page, instead of the browser's side panel (founder: "can it be floating").
// The window is the same panel (sidepanel.html) in an iframe, inside a closed shadow root so Reddit's styles can't reach it and its
// own can't leak. Drag it by its bar, resize it from the corner, fold it to a pigeon button. Where it is, how big, folded or not and
// whether it is open are remembered, so it comes back the same on the next page. Nothing is added to the page until it is opened,
// and closing it removes it completely (the page then has no trace of it).

import { keepVisible } from './human';

const KEY = 'floatWin';
type Win = { open: boolean; min: boolean; x: number; y: number; w: number; h: number };
const DEFAULT: Win = { open: false, min: false, x: -1, y: 72, w: 380, h: 640 };

let host: HTMLElement | null = null;
let root: ShadowRoot | null = null; // closed: the page can't reach it, so keep our own handle
let win: Win = { ...DEFAULT };

const load = async (): Promise<Win> => ({ ...DEFAULT, ...(((await chrome.storage.local.get(KEY))[KEY] as Partial<Win>) ?? {}) });
const save = () => chrome.storage.local.set({ [KEY]: win }).catch(() => {});

/** Keep the window (or the folded button) on screen, whatever the window size is now. */
export function clampWin(w: Win, vw: number, vh: number): Win {
  const width = Math.min(Math.max(w.w, 300), Math.max(300, vw - 16));
  const height = Math.min(Math.max(w.h, 320), Math.max(320, vh - 16));
  const boxW = w.min ? 56 : width, boxH = w.min ? 56 : height;
  const x0 = w.x < 0 ? vw - boxW - 16 : w.x; // first time: top right
  return { ...w, w: width, h: height, x: Math.min(Math.max(x0, 8), Math.max(8, vw - boxW - 8)), y: Math.min(Math.max(w.y, 8), Math.max(8, vh - boxH - 8)) };
}

const CSS = `
:host{all:initial}
.win{box-sizing:border-box;position:fixed;z-index:2147483646;display:flex;flex-direction:column;background:#fffdf9;border:1.5px solid #2b2522;border-radius:18px;
  box-shadow:2px 3px 0 rgb(43 37 34 / .85),0 18px 40px rgb(43 37 34 / .22);overflow:hidden;resize:both;min-width:300px;min-height:320px;
  font:13px/1.4 system-ui,-apple-system,sans-serif;color:#2b2522}
.bar{flex:none;display:flex;align-items:center;gap:6px;height:30px;padding:0 6px 0 10px;cursor:grab;user-select:none;background:#fffdf9;border-bottom:1.5px dashed #e6dccd}
.bar.drag{cursor:grabbing}
.grip{flex:1;height:8px;background:radial-gradient(circle,#cfc4b6 1.2px,transparent 1.5px) 0 0/8px 8px}
.ib{all:unset;display:grid;place-items:center;width:24px;height:24px;border-radius:7px;color:#8a7f77;cursor:pointer}
.ib:hover{background:#f3ece2;color:#2b2522}
.ib:focus-visible{outline:2px solid #2b6cb0}
iframe{flex:1;width:100%;border:0;background:#f7efe4}
.win.dragging iframe{pointer-events:none}
.fab{all:unset;position:fixed;z-index:2147483646;width:56px;height:56px;border-radius:50%;background:#fffdf9;border:1.5px solid #2b2522;
  box-shadow:2px 3px 0 rgb(43 37 34 / .85);display:grid;place-items:center;cursor:pointer}
.fab img{width:44px;height:44px;object-fit:contain}
.fab:focus-visible{outline:2px solid #2b6cb0;outline-offset:2px}
`;

const ICON = {
  min: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M5 12h14"/></svg>',
  close: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>',
};

function render(root: ShadowRoot) {
  win = clampWin(win, innerWidth, innerHeight);
  root.innerHTML = `<style>${CSS}</style>`;
  if (win.min) {
    const fab = document.createElement('button');
    fab.className = 'fab';
    fab.setAttribute('aria-label', 'Open Pigeon');
    fab.innerHTML = `<img alt="" src="${chrome.runtime.getURL('pigeon/standing.png')}">`;
    Object.assign(fab.style, { left: `${win.x}px`, top: `${win.y}px` });
    let moved = false;
    drag(fab, fab, () => { moved = true; });
    fab.addEventListener('click', () => { if (moved) { moved = false; return; } win.min = false; save(); render(root); });
    root.append(fab);
    return;
  }
  const box = document.createElement('div');
  box.className = 'win';
  Object.assign(box.style, { left: `${win.x}px`, top: `${win.y}px`, width: `${win.w}px`, height: `${win.h}px` });
  box.innerHTML = `<div class="bar" title="Drag to move"><span class="grip"></span>
    <button class="ib" data-a="min" aria-label="Fold Pigeon away">${ICON.min}</button>
    <button class="ib" data-a="close" aria-label="Close Pigeon">${ICON.close}</button></div>
    <iframe title="Pigeon" src="${chrome.runtime.getURL('sidepanel.html')}"></iframe>`;
  const bar = box.querySelector('.bar') as HTMLElement;
  drag(bar, box);
  box.querySelector('[data-a="min"]')!.addEventListener('click', () => { win.min = true; save(); render(root); });
  box.querySelector('[data-a="close"]')!.addEventListener('click', () => closeFloat());
  let t: ReturnType<typeof setTimeout> | undefined; // resized from the corner: remember the size
  const ro = new ResizeObserver(() => {
    clearTimeout(t);
    t = setTimeout(() => {
      if (!box.isConnected || !box.offsetWidth) return; // folded or closed: not a resize
      win.w = box.offsetWidth; win.h = box.offsetHeight; save();
    }, 300);
  });
  ro.observe(box);
  root.append(box);
}

/** Drag `el` (the window or the folded button) by `handle`. Buttons on the handle still click. */
function drag(handle: HTMLElement, el: HTMLElement, onMove?: () => void) {
  handle.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || (e.target as HTMLElement).closest('.ib')) return;
    const sx = e.clientX, sy = e.clientY, ox = win.x, oy = win.y;
    let any = false;
    handle.setPointerCapture(e.pointerId);
    el.classList.add('dragging'); handle.classList.add('drag');
    const move = (m: PointerEvent) => {
      if (!any && Math.abs(m.clientX - sx) + Math.abs(m.clientY - sy) < 4) return;
      any = true; onMove?.();
      win = clampWin({ ...win, x: ox + m.clientX - sx, y: oy + m.clientY - sy }, innerWidth, innerHeight);
      el.style.left = `${win.x}px`; el.style.top = `${win.y}px`;
    };
    const up = () => {
      handle.removeEventListener('pointermove', move); handle.removeEventListener('pointerup', up);
      el.classList.remove('dragging'); handle.classList.remove('drag');
      if (any) save();
    };
    handle.addEventListener('pointermove', move); handle.addEventListener('pointerup', up);
  });
}

export const isOpen = () => !!host;

function mount(w: Win) {
  win = w;
  host = document.createElement('pigeon-float');
  keepVisible(host);
  root = host.attachShadow({ mode: 'closed' });
  document.documentElement.append(host);
  render(root);
  addEventListener('resize', onResize);
}

export async function openFloat() {
  if (host) return;
  mount({ ...(await load()), open: true, min: false });
  save();
}

export function closeFloat() {
  host?.remove();
  host = root = null;
  removeEventListener('resize', onResize);
  win.open = false;
  save();
}

export const toggleFloat = () => (host ? (closeFloat(), Promise.resolve()) : openFloat());

function onResize() { // the browser window got smaller: keep Pigeon on screen (moved in place, the panel isn't reloaded)
  const el = root?.querySelector('.win, .fab') as HTMLElement | null;
  if (!el) return;
  win = clampWin(win, innerWidth, innerHeight);
  Object.assign(el.style, { left: `${win.x}px`, top: `${win.y}px` });
  if (!win.min) Object.assign(el.style, { width: `${win.w}px`, height: `${win.h}px` });
}

/** On a new page: open again if it was open when the last page closed (folded or not, where it was). */
export async function restoreFloat() {
  const w = await load();
  if (w.open && !host) mount(w);
}
