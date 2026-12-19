// Reddit's own pop-ups: the Reddit Pro pitch ("Looking for business insights?"), notification prompts, a community's "welcome / rules"
// dialog after joining. A person closes them and carries on; so does Pigeon. With real input a modal also swallows every click meant
// for the page behind it, so one left open would stall everything after it.
import { deepQueryAll, isVisible } from './dom';
import { sleep } from './human';
import { t } from './persona';

type Clicker = { click(el: Element): Promise<void> };

const DIALOG = 'dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]';
const norm = (s: string | null | undefined) => (s ?? '').replace(/[’‘]/g, "'").replace(/\s+/g, ' ').trim();
// Saying no, most specific first: "I'm not a business" also stops Reddit asking again
export const DECLINE = [/^i'?m not a business$/i, /^(not now|no,? thanks?|maybe later|not interested|continue browsing|skip|dismiss|cancel)$/i];
const CLOSE_LABEL = /^(close|dismiss|close (dialog|modal)|cancel)$/i;
// Going ahead with what we started (joining): the community's own confirmation, its rules, a welcome
export const ACCEPT = /^(join|join community|join r\/\S+|got it|i agree|agree|agree and join|accept|continue|ok|okay|done)$/i;

/** Reddit dialogs open on the page now (not ours: our cursor and floating window live in closed shadow roots, out of reach). */
export function openDialogs(): HTMLElement[] {
  return (deepQueryAll(DIALOG) as HTMLElement[]).filter((d) => {
    if (!isVisible(d)) return false;
    const r = d.getBoundingClientRect();
    return r.width > 160 && r.height > 80 && r.bottom > 0 && r.top < innerHeight;
  });
}

const buttonsIn = (d: Element) => (deepQueryAll('button, [role="button"], a[role="button"]', d) as HTMLElement[]).filter(isVisible);
const textOf = (b: HTMLElement) => norm(b.innerText || b.textContent);
const labelOf = (b: HTMLElement) => norm(b.getAttribute('aria-label'));

/** The button a person would press to say no to this dialog, if it has one. */
export function declineButton(d: Element): HTMLElement | null {
  const bs = buttonsIn(d);
  for (const re of DECLINE) {
    const b = bs.find((x) => re.test(textOf(x)) || re.test(labelOf(x)));
    if (b) return b;
  }
  return bs.find((x) => CLOSE_LABEL.test(labelOf(x)) || (!textOf(x) && /close|dismiss/i.test(x.getAttribute('icon-name') ?? ''))) ?? null;
}

export function acceptButton(d: Element): HTMLElement | null {
  return buttonsIn(d).find((x) => ACCEPT.test(textOf(x)) || ACCEPT.test(labelOf(x))) ?? null;
}

/** Close whatever Reddit has popped up, the way a person would: its "no" button, else its close (X). Returns how many were closed. */
export async function dismissPopups(cur: Clicker, max = 3): Promise<number> {
  let closed = 0;
  for (let i = 0; i < max; i++) {
    const d = openDialogs()[0];
    if (!d) break;
    const b = declineButton(d);
    if (!b) break; // nothing a person could press: leave it rather than click at random
    await sleep(t(700, 0.5)); // a moment to read what popped up
    await cur.click(b);
    await sleep(t(450, 0.4));
    closed++;
    if (openDialogs()[0] === d) break; // it didn't go: don't loop on it
  }
  return closed;
}

/** After an action we started (joining): if Reddit asks to confirm it, confirm; any other pop-up gets closed. */
export async function confirmOrDismiss(cur: Clicker): Promise<'confirmed' | 'dismissed' | 'none'> {
  await sleep(t(800, 0.4));
  const d = openDialogs()[0];
  if (!d) return 'none';
  const yes = acceptButton(d);
  if (yes) {
    await sleep(t(900, 0.5)); // reads the rules, or the question
    await cur.click(yes);
    await sleep(t(600, 0.4));
    return 'confirmed';
  }
  return (await dismissPopups(cur)) ? 'dismissed' : 'none';
}
