"""Loft is for Reddit and nothing else. Every page a profile opens is held to that here, inside the browser itself, so it holds
for the desktop app, the CLI, the Python SDK (`open_profile`), `pigeon exec` scripts, and Claude through the MCP server.

What is blocked: any top-level navigation (typed URL, link, redirect, popup, script) to a site that isn't Reddit. What is allowed:
Reddit's own hosts, `about:`/`data:`/`blob:` pages, and the extension's own pages. Sub-resources (images, fonts, the captcha and
analytics scripts a Reddit page pulls in) are left alone, or Reddit itself would break. So "Continue with Google/Apple" can't open
and logins go by username and password."""
from __future__ import annotations

import re
from typing import Callable
from urllib.parse import urlsplit

REDDIT_DOMAINS = ("reddit.com", "redd.it", "redditmedia.com", "redditstatic.com")
LOCAL_SCHEMES = ("about", "data", "blob", "moz-extension", "chrome-extension")


class NotReddit(ValueError):
    """Something asked Loft to open a site that isn't Reddit."""


def is_reddit_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in REDDIT_DOMAINS)


def is_reddit_url(url: str) -> bool:
    """True for an http(s) URL on a Reddit host. Relative or scheme-less input is not a Reddit URL."""
    try:
        u = urlsplit((url or "").strip())
    except ValueError:
        return False
    return u.scheme in ("http", "https") and is_reddit_host(u.hostname or "") and not u.username  # no user@host tricks


ENTRY_SEARCH = "https://www.google.com/"  # the one other page a top-level navigation may load: to search for reddit.com
# Google's own domain, country versions included (google.com, google.co.in, ...): its results are checked by the Reddit rule
ENTRY_HOST = re.compile(r"^(www\.)?google(\.[a-z]{2,3}){1,2}$")


def allowed_navigation(url: str) -> bool:
    scheme = urlsplit(url).scheme.lower()
    if scheme == "https" and ENTRY_HOST.match((urlsplit(url).hostname or "").lower()):  # the search page
        return True
    return scheme in LOCAL_SCHEMES or is_reddit_url(url)


def check_start_url(url: str | None) -> str:
    """Validate a profile's start page: empty (Reddit's front page) or a Reddit URL. Raises ValueError otherwise."""
    url = (url or "").strip()
    if url and not is_reddit_url(url):
        raise NotReddit(f"Loft only opens Reddit. The start page must be on reddit.com, not {url[:80]!r}.")
    return url


def install_guard(context, log: Callable[[str], None] = print) -> None:
    """Block every non-Reddit top-level navigation in this browser context, for all its current and future tabs."""
    blocked: set[str] = set()

    def handle(route):
        req = route.request
        try:
            top = req.is_navigation_request() and req.frame.parent_frame is None
        except Exception:
            top = False
        if top and not allowed_navigation(req.url):
            host = urlsplit(req.url).hostname or req.url[:60]
            if host not in blocked:  # once per site, not once per retry
                blocked.add(host)
                log(f"blocked: Loft only opens Reddit, so {host} was not loaded")
            return route.abort("blockedbyclient")
        return route.fallback()  # not ours: let any later-added route (or the network) answer

    context.route("**/*", handle)


FRONT_PAGE = "https://www.reddit.com/"  # reached by a search result, never typed or opened as a URL


def _is_front(url: str) -> bool:
    u = urlsplit(url)
    return (u.hostname or "").lower() in ("reddit.com", "www.reddit.com") and u.path in ("", "/") and not u.query


CLOSE_WORDS = ("no thanks", "not now", "maybe later", "dismiss", "close", "skip", "no")  # buttons that only get rid of a popup


def dismiss_popups(page, log: Callable[[str], None] = lambda m: None, rounds: int = 3) -> int:
    """Close whatever pops up (an app prompt, a notice, a cookie box) before going on: a button that only dismisses it, else Escape.
    Never a button that signs in or agrees to something. Returns how many were closed."""
    closed = 0
    for _ in range(rounds):
        try:
            hit = page.evaluate("""(words) => {
                const vis = el => el.offsetParent !== null && el.getBoundingClientRect().width > 0;
                for (const el of document.querySelectorAll('button, [role=button], a[role=button], [aria-label]')) {
                    if (!vis(el)) continue;
                    const label = ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')).trim().toLowerCase();
                    if (!label || /continue|log ?in|sign ?up|google|apple|accept|allow|agree|join|open app|get app/.test(label)) continue;
                    if (label.includes('close') || label.includes('dismiss') || words.some(w => label === w)) {
                        el.setAttribute('data-pigeon-dismiss', '1');
                        return label.slice(0, 40);
                    }
                }
                return null;
            }""", list(CLOSE_WORDS))
        except Exception:
            hit = None
        if not hit:
            break
        try:
            page.click('[data-pigeon-dismiss="1"]', timeout=3000)
            log(f"closed a popup: {hit!r}")
            closed += 1
        except Exception:
            try:
                page.keyboard.press("Escape")
            except Exception:
                break
    return closed


def enter_reddit(page, log: Callable[[str], None] = lambda m: None, sleep: Callable[[float], None] | None = None) -> bool:
    """Reach Reddit the way a person does: search for reddit.com, click the Reddit result. Never a reddit.com URL typed or opened directly.
    Popups on the way are closed first. True when the page ends up on Reddit."""
    import random
    import time
    sleep = sleep or time.sleep
    page.goto(ENTRY_SEARCH, wait_until="domcontentloaded")
    dismiss_popups(page, log)
    box = page.query_selector("input[name=q], #searchbox_input, input[type=search], input[type=text]")
    if box is None:
        log("couldn't find the search box on the search page; Reddit not reached")
        return False
    box.click()
    page.keyboard.type("reddit.com", delay=random.randint(60, 140))
    sleep(random.uniform(0.6, 1.4))
    with page.expect_navigation(wait_until="domcontentloaded", timeout=45_000):
        page.keyboard.press("Enter")
    dismiss_popups(page, log)
    link = page.query_selector("a[href*='reddit.com']")  # the result for reddit.com (the search engine may route it through its own redirect)
    if link is None:
        log("the search had no Reddit result to click; Reddit not reached")
        return False
    sleep(random.uniform(0.8, 2.0))
    with page.expect_navigation(wait_until="domcontentloaded", timeout=45_000):
        link.click()
    dismiss_popups(page, log)
    ok = is_reddit_url(page.url)
    log("on Reddit, reached from a search result" if ok else f"the search result didn't land on Reddit ({urlsplit(page.url).hostname})")
    return ok


def open_start(page, url: str, *, settle: tuple[float, float] = (2.5, 5.0), sleep: Callable[[float], None] | None = None,
               log: Callable[[str], None] = lambda m: None) -> None:
    """Open a profile's start page the way a person reaches it: Reddit from a search (enter_reddit), a short look around, then the start page
    as an in-page navigation (a real Referer, Sec-Fetch-Site: same-origin). A cold deep link straight to /login or /register, with no referrer
    and no Reddit cookies yet, is what Reddit's edge answers with "Your request has been blocked by network security"."""
    import random
    import time
    sleep = sleep or time.sleep
    if not is_reddit_url(url):  # only in tests (the Reddit-only guard refuses anything else): go straight there
        page.goto(url)
        return
    if not is_reddit_url(page.url) and not enter_reddit(page, log=log, sleep=sleep):
        return
    if _is_front(url):
        return
    sleep(random.uniform(*settle))
    # A real click on a link, so the page itself starts the navigation (Referer, same-origin). Script-set location.href doesn't do: Camoufox runs
    # page scripts from an isolated world, and a navigation started there carries no Referer. Reddit's own link to the page if it has one.
    target = urlsplit(url)
    try:
        sel = page.evaluate("""([href, path]) => {
            const own = [...document.querySelectorAll('a[href]')].find(a => { try { const u = new URL(a.href, location.href);
                return u.hostname === location.hostname && u.pathname.replace(/\\/$/, '') === path.replace(/\\/$/, '') && a.offsetParent; } catch { return false; } });
            if (own) { own.setAttribute('data-pigeon-start', '1'); return '[data-pigeon-start]'; }
            const a = document.createElement('a');
            a.href = href; a.id = 'pigeon-start'; a.textContent = '.';
            a.style.cssText = 'position:fixed;left:2px;top:2px;width:6px;height:6px;opacity:.01;z-index:2147483647;display:block';
            document.body.appendChild(a);
            return '#pigeon-start';
        }""", [url, target.path or "/"])
        with page.expect_navigation(wait_until="domcontentloaded", timeout=45_000):
            page.click(sel, timeout=10_000)
        blocked = "blocked by network security" in (page.evaluate("() => document.body ? document.body.innerText : ''") or "").lower()
        log(f"start page: {urlsplit(page.url).path} (via Reddit's front page)" + (" - Reddit still says the request was blocked" if blocked else ""))
    except Exception as e:  # the front page is open either way; the person (or the agent) can go on from there
        log(f"couldn't open the start page from Reddit's front page ({str(e)[:120]}); staying on the front page")
