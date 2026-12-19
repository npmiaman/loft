"""Real input: when the bridge drives a page, every pointer move, click, wheel tick and key press reaches Reddit's own page as a TRUSTED
event (the browser's own mouse and keyboard), scrolling comes from wheel events, and Reddit's pop-ups are closed (or, for a join that
asks first, confirmed) the way a person would.

Real Camoufox against the mock Reddit; events are recorded in the page's own (main) world, where Reddit's scripts would see them."""
import shutil
import tempfile

import pytest

from pigeon.agent.bridge import Bridge
from tests.test_pigeon import HAVE, mock_reddit

pytestmark = pytest.mark.skipif(not HAVE, reason="needs Camoufox")

RECORD = """mw:(() => { window.__ev = [];
  for (const t of ['mousemove', 'pointerdown', 'mousedown', 'mouseup', 'click', 'wheel', 'keydown', 'keyup', 'input', 'beforeinput'])
    document.addEventListener(t, e => window.__ev.push([t, e.isTrusted]), true);
  const pad = document.createElement('div'); pad.style.height = '4000px'; document.body.appendChild(pad); })()"""

POPUP_SUB = """<!doctype html><html><head><title>r/popsub</title><style>
body{font:15px sans-serif;margin:0;height:3000px} .veil{position:fixed;inset:0;background:rgb(0 0 0 / .5);display:grid;place-items:center}
.box{background:#fff;width:420px;padding:24px;border-radius:16px} button{padding:10px 14px;margin:6px}
</style></head><body><header><a href="/">Home</a></header><h1>r/popsub</h1><button id="join">Join</button>
<div class="veil" id="pro"><div class="box" role="dialog" aria-modal="true"><h2>Looking for business insights?</h2>
  <button aria-label="Close" id="x">✕</button><p>Join other members using Reddit Pro.</p>
  <button id="nob">I’m not a business</button><button id="pro-yes">Try Reddit Pro — It’s Free</button></div></div>
<script>
window.__log = {pro: null, joined: false, asked: 0};
const close = (why) => { window.__log.pro = why; document.getElementById('pro').remove(); };
document.getElementById('nob').onclick = () => close('not a business');
document.getElementById('x').onclick = () => close('x');
document.getElementById('pro-yes').onclick = () => close('PRO');
document.getElementById('join').onclick = () => {
  window.__log.asked++;  // this community asks first
  const v = document.createElement('div'); v.className = 'veil';
  v.innerHTML = '<div class="box" role="dialog" aria-modal="true"><h2>Join r/popsub?</h2><p>Be kind. No spam.</p><button id="c">Cancel</button><button id="y">Join</button></div>';
  document.body.appendChild(v);
  v.querySelector('#c').onclick = () => v.remove();
  v.querySelector('#y').onclick = () => { window.__log.joined = true; document.getElementById('join').textContent = 'Joined'; v.remove(); };
};
</script></body></html>"""


@pytest.fixture
def page():
    from camoufox.sync_api import Camoufox
    prof = tempfile.mkdtemp()
    try:
        with Camoufox(headless=True, persistent_context=True, user_data_dir=prof, main_world_eval=True) as ctx:
            seen = {"users": []}
            ctx.route("https://www.reddit.com/**", lambda r: r.fulfill(content_type="text/html; charset=utf-8", body=POPUP_SUB)
                      if "/r/popsub" in r.request.url else mock_reddit(r, seen))
            p = ctx.pages[0] if ctx.pages else ctx.new_page()
            yield p
    finally:
        shutil.rmtree(prof, ignore_errors=True)


def events(p):
    return p.evaluate("mw:window.__ev")


def test_reading_and_commenting_is_all_trusted_input_and_scrolling_is_by_wheel(page):
    page.goto("https://www.reddit.com/r/saas/comments/p1/t1/")
    page.evaluate(RECORD)
    b = Bridge(page, pace=2)
    b.ready()
    assert page.evaluate("() => window.__pigeon.native") is True
    b.cmd({"cmd": "readPost"})
    assert page.evaluate("mw:window.scrollY") > 0
    text = "Typed for real, Ok?"
    assert b.cmd({"cmd": "postComment", "text": text})["ok"]
    assert page.evaluate("mw:window.__log.comments") == [text]
    ev = events(page)
    kinds = {t for t, _ in ev}
    assert {"mousemove", "click", "wheel", "keydown"} <= kinds, kinds
    untrusted = sorted({t for t, ok in ev if not ok})
    assert not untrusted, f"events made up by script reached the page: {untrusted}"
    assert sum(1 for t, _ in ev if t == "keydown") >= len(text)  # one real key press per character (more with a corrected typo)


def test_a_reddit_popup_is_declined_and_a_join_that_asks_first_is_confirmed(page):
    page.goto("https://www.reddit.com/r/popsub/")
    page.evaluate(RECORD)
    b = Bridge(page, pace=2)
    b.ready()
    r = b.cmd({"cmd": "join"})
    log = page.evaluate("mw:window.__log")
    assert log["pro"] == "not a business", log  # "no" (which also stops Reddit asking again), never the upsell
    assert r["ok"] and log["joined"] and log["asked"] == 1, (r, log)
    assert not [t for t, ok in events(page) if not ok]


def test_a_dialog_with_nothing_to_press_is_left_alone(page):
    page.goto("https://www.reddit.com/r/popsub/")
    page.evaluate("""mw:(() => { const b = document.querySelector('#pro .box'); b.querySelectorAll('button').forEach(x => x.remove()); })()""")
    b = Bridge(page, pace=2)
    b.ready()
    b.cmd({"cmd": "idleClick"})
    assert page.evaluate("mw:!!document.getElementById('pro')")  # no random clicking at a dialog without a way out


def test_one_window_one_tab_a_new_tab_is_folded_back_into_the_one_tab(page):
    """A link that opens a new tab or window (target=_blank, window.open): the Reddit page ends up in the one tab, the extra is closed."""
    from pigeon.session import one_tab
    ctx = page.context
    page.goto("https://www.reddit.com/r/saas/comments/p1/t1/")
    fold = one_tab(ctx, log=lambda _m: None)
    page.evaluate("mw:window.open('https://www.reddit.com/r/popsub/', '_blank')")
    for _ in range(20):
        page.wait_for_timeout(300)
        fold()
        if len(ctx.pages) == 1 and "/r/popsub" in ctx.pages[0].url:
            break
    assert len(ctx.pages) == 1, [p.url for p in ctx.pages]
    assert ctx.pages[0] is page and "/r/popsub" in page.url


def test_the_cursor_and_hud_show_even_though_reddit_hides_custom_elements(page):
    """Reddit's CSS hides undefined custom elements (`:not(:defined)`); our cursor host is one. It must still render."""
    page.goto("https://www.reddit.com/r/saas/")
    page.evaluate("mw:(() => { const s = document.createElement('style'); s.textContent = ':not(:defined){visibility:hidden}'; document.head.appendChild(s); })()")
    b = Bridge(page, pace=2)
    b.ready()
    b.hud("Browsing")
    assert b.cmd({"cmd": "moveCursor", "x": 300, "y": 300})["ok"]
    got = page.evaluate("mw:[...document.querySelectorAll('pigeon-cursor')].map(e => getComputedStyle(e).visibility)")
    assert got and all(v == "visible" for v in got), got
