"""Getting around like a person (founder: "it just teleports... click back buttons, click the search bar and search itself"): another
community is reached through the search bar (the r/<this sub> chip taken off, the name typed with real keys, the suggestion clicked),
and leaving a post is Reddit's back arrow or the browser's back button, never a typed address. Real Camoufox against stand-in pages."""
import shutil
import tempfile

import pytest

from pigeon.agent.bridge import Bridge
from tests.test_pigeon import HAVE

pytestmark = pytest.mark.skipif(not HAVE, reason="needs Camoufox")

SUB = """<!doctype html><html><head><meta charset="utf-8"><title>r/{name}</title><style>body{{font:15px sans-serif;margin:0}}
header{{height:56px;display:flex;align-items:center;gap:20px;padding:0 16px}} #sr{{position:relative;width:420px;display:flex;gap:6px;
background:#eee;border-radius:20px;padding:8px}} textarea{{flex:1;height:20px;border:0;background:none;resize:none}}
#drop a{{display:block;padding:8px}} #drop{{position:absolute;top:44px;left:0;right:0;background:#fff}}</style></head><body>
<header><a href="/">reddit</a><div id="sr" role="search"><button id="chip" aria-label="Remove r/{name} filter and expand search to all of Reddit">r/{name} ✕</button>
<textarea name="q" placeholder="Search in r/{name}"></textarea><div id="drop"></div></div></header>
<h1>r/{name}</h1><shreddit-sort-dropdown><button aria-label="Sort by: Best" aria-haspopup="true" id="sort">Best</button>
<ul id="menu" hidden><li><a href="/r/{name}/new/">New</a></li><li><a href="/r/{name}/rising/">Rising</a></li></ul></shreddit-sort-dropdown>
<a href="/r/{name}/comments/p1/first_post/">First post in {name}</a><div style="height:2000px"></div>
<script>
window.__nav = JSON.parse(sessionStorage.nav || '[]');
const q = document.querySelector('textarea'), drop = document.getElementById('drop');
document.getElementById('chip').onclick = (e) => {{ e.preventDefault(); e.currentTarget.remove(); q.placeholder = 'Search Reddit'; q.focus();
  window.__nav.push('chip'); sessionStorage.nav = JSON.stringify(window.__nav); }};
document.getElementById('sort').onclick = () => {{ document.getElementById('menu').hidden = false; }};
q.addEventListener('keydown', (e) => {{ if (e.key === 'Enter') {{ e.preventDefault(); location.href = '/search/?q=' + encodeURIComponent(q.value); }} }});
q.addEventListener('input', () => {{
  const v = q.value.trim().toLowerCase(); drop.innerHTML = '';
  if (v.length >= 3 && !document.getElementById('chip')) for (const s of ['beta', 'betamax'])
    if (s.startsWith(v)) drop.insertAdjacentHTML('beforeend', `<a href="/r/${{s}}/">r/${{s}}</a>`);
}});
</script></body></html>"""

POST = """<!doctype html><html><head><meta charset="utf-8"><title>post</title></head><body style="margin:0;font:15px sans-serif">
<header style="height:56px">reddit</header><pdp-back-button><button aria-label="Back" style="position:fixed;top:60px;left:10px">←</button></pdp-back-button>
<shreddit-post permalink="/r/alpha/comments/p1/first_post/" post-title="First post" author="someone"><h1 slot="title">First post</h1>
<div slot="text-body"><p>Some words to read.</p></div></shreddit-post>
<script>document.querySelector('pdp-back-button button').onclick = () => history.back();</script></body></html>"""

RESULTS = """<!doctype html><html><head><meta charset="utf-8"><title>search</title></head><body>
<a href="/r/startups/comments/s1/where_did/">Where did your first customers come from?</a>
<a href="/r/startups/comments/s1/where_did/"><img alt=""></a><a href="/r/memes/comments/s2/x/">Weekly memes thread</a><a href="/user/x/">u/x</a></body></html>"""


@pytest.fixture
def page():
    from camoufox.sync_api import Camoufox
    prof = tempfile.mkdtemp()
    try:
        with Camoufox(headless=True, persistent_context=True, user_data_dir=prof, main_world_eval=True) as ctx:
            def route(r):
                path = r.request.url.split("reddit.com", 1)[1].split("?")[0]
                if "/comments/" in path:
                    return r.fulfill(content_type="text/html; charset=utf-8", body=POST)
                if path.startswith("/search"):
                    return r.fulfill(content_type="text/html; charset=utf-8", body=RESULTS)
                name = path.strip("/").split("/")[1] if path.startswith("/r/") else "home"
                r.fulfill(content_type="text/html; charset=utf-8", body=SUB.format(name=name))
            ctx.route("https://www.reddit.com/**", route)
            p = ctx.pages[0] if ctx.pages else ctx.new_page()
            yield p
    finally:
        shutil.rmtree(prof, ignore_errors=True)


def test_another_community_is_reached_through_the_search_bar(page, monkeypatch):
    page.goto("https://www.reddit.com/r/alpha/")
    b = Bridge(page, pace=2)
    b.ready()
    monkeypatch.setattr("random.random", lambda: 0.99)  # no link to it on screen anyway: search
    gotos = []
    real = page.goto
    monkeypatch.setattr(page, "goto", lambda url, **k: (gotos.append(url), real(url, **k))[1])
    how = b.open_sub("beta")
    nav = page.evaluate("mw:JSON.parse(sessionStorage.nav || '[]')")
    seen = dict(how=how, url=page.url, gotos=gotos, nav=nav)  # all of it on failure: this flaked once and never reproduced
    assert page.url.rstrip("/").endswith("/r/beta"), seen
    assert how == "search" and not gotos, seen  # typed and clicked, never the address bar
    assert nav == ["chip"], seen  # took the r/alpha filter off first


def test_a_post_is_opened_by_clicking_it_and_left_by_the_back_arrow(page, monkeypatch):
    page.goto("https://www.reddit.com/r/alpha/")
    b = Bridge(page, pace=2)
    b.ready()
    gotos = []
    real = page.goto
    monkeypatch.setattr(page, "goto", lambda url, **k: (gotos.append(url), real(url, **k))[1])
    # the click is queued after the command answers (it leaves the page): it must still happen, not time out into the address bar
    assert b.click_nav("/r/alpha/comments/p1", "https://www.reddit.com/r/alpha/comments/p1/first_post/")
    assert "/comments/" in page.url and not gotos, gotos
    assert b.back() == "arrow"
    assert page.url.rstrip("/").endswith("/r/alpha") and not gotos, (page.url, gotos)


def test_the_feed_is_sorted_by_rising_through_the_sort_menu_and_topics_are_searched_with_the_search_bar(page, monkeypatch):
    page.goto("https://www.reddit.com/r/alpha/")
    b = Bridge(page, pace=2)
    b.ready()
    gotos = []
    real = page.goto
    monkeypatch.setattr(page, "goto", lambda url, **k: (gotos.append(url), real(url, **k))[1])
    assert b.sort_feed("rising") is True
    assert page.url.rstrip("/").endswith("/r/alpha/rising") and not gotos, (page.url, gotos)
    found = b.search("first customers", here=True)
    assert "/search" in page.url and "first%20customers" in page.url and not gotos, (page.url, gotos)
    assert [(r["id"], r["subreddit"], r["title"]) for r in found] == [
        ("s1", "startups", "Where did your first customers come from?"), ("s2", "memes", "Weekly memes thread")]
