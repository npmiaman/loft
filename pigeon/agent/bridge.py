"""Drives Pigeon's content script (the same file the Chrome extension ships) inside a Camoufox page."""
from __future__ import annotations

import json
import random
import re
import time
import uuid
from importlib import resources
from typing import Any

ASSETS = resources.files("pigeon.agent") / "assets"


class Stop(Exception):
    """The run was stopped (Stop button on the page, Ctrl-C, or a governor pause)."""


class Bridge:
    def __init__(self, page, pace: float = 1.0):
        self.page = page
        self.pace = min(2.0, max(0.5, pace))
        self.stop_flag = False
        self.on_tick = None  # called on every check()/poll, on the thread that owns the browser
        self._shim = (ASSETS / "shim.js").read_text(encoding="utf-8")
        self._script = (ASSETS / "reddit.js").read_text(encoding="utf-8")
        from ..focus import for_page  # Pigeon Browser windows share the Mac's front: see pigeon/focus.py
        self.focus = for_page(page)
        if self.focus is not None:
            self.focus.stop = lambda: self.stop_flag

    def follow_through(self, seconds: float) -> None:
        """Wait like nap(), but keep doing the page's real input meanwhile. A command that leaves the page (open a link, a suggestion,
        the back arrow) answers first and clicks after: that click is queued in the page after the command has returned, and without
        this nobody would ever do it (the page sat there and we fell back to typing the address)."""
        end = time.time() + seconds
        while True:
            ops = []
            try:
                ops = self.page.evaluate("() => { const p = window.__pigeon; return p && p.drain ? p.drain() : []; }") or []
            except Exception:
                pass  # mid-navigation: nothing to do on a page that's going away
            if ops:
                res = [self._input(o["id"], o["op"]) for o in ops]
                try:
                    self.page.evaluate(self._DONE, res)
                except Exception:
                    pass  # the click navigated: the page that asked is gone, which is the point
            left = end - time.time()
            if left <= 0:
                return
            self.nap(min(left, 0.03 if ops else 0.1))

    def nap(self, seconds: float) -> None:
        """Sleep, while letting Playwright process browser events (URL changes, route callbacks, closes). Plain
        time.sleep() doesn't: with the sync API, `page.url` goes stale and navigations can stall until the next call."""
        try:
            self.page.wait_for_timeout(max(0.0, seconds) * 1000)
        except Exception:
            time.sleep(max(0.0, seconds))  # the page is gone; just wait

    def snapshot(self, directory, label: str, keep: int = 20) -> str | None:
        """Save what the page looks like right now (screenshot + HTML + URL) so a failure on a real site can be diagnosed
        afterwards. Local only: it can contain personal data, so it is never synced. Keeps the newest `keep` snapshots."""
        try:
            directory.mkdir(parents=True, exist_ok=True)
            stem = f"{time.strftime('%Y%m%d-%H%M%S')}-{re.sub(r'[^a-z0-9]+', '-', label.lower()).strip('-')[:40]}"
            self.page.screenshot(path=str(directory / f"{stem}.png"), timeout=10_000)
            (directory / f"{stem}.html").write_text(f"<!-- {self.page.url} -->\n" + self.page.content()[:400_000], encoding="utf-8")
            old = sorted({f.stem for f in directory.iterdir() if f.suffix in (".png", ".html")})[:-keep]
            for f in directory.iterdir():
                if f.stem in old:
                    f.unlink(missing_ok=True)
            return str(directory / stem)
        except Exception:
            return None

    # ---- injection -------------------------------------------------------------------------
    def ensure(self) -> None:
        """(Re)install the shim + content script. A full page load wipes it, SPA navigation doesn't."""
        self.page.wait_for_load_state("domcontentloaded")
        if self.page.evaluate("() => !!window.__pigeon"):
            return
        # Tell the installed extension (if this profile has it) to stand down on this page: two copies would put two cursors on it.
        self.page.evaluate("() => document.documentElement.setAttribute('data-pigeon-bridge', '1')")
        src = f"(function(){{ ({self._shim})({json.dumps({'pace': self.pace})}); {self._script}\n;}})()"
        self.page.evaluate(src)

    def ready(self, timeout: float = 25.0) -> None:
        end = time.time() + timeout
        while time.time() < end:
            self.check()
            try:
                self.ensure()
                if self.page.evaluate("() => window.__pigeon.send({target:'page',cmd:'ping'})").get("ok"):
                    return
            except Exception:
                pass  # mid-navigation; try again
            self.nap(0.5)
        raise RuntimeError("Reddit page did not become ready (is this profile logged in to Reddit?)")

    # ---- control ---------------------------------------------------------------------------
    def check(self) -> None:
        if self.on_tick:
            self.on_tick()
        if self.stop_flag:
            raise Stop()

    def stopped_on_page(self) -> bool:
        try:
            return bool(self.page.evaluate("() => !!(window.__pigeon && window.__pigeon.stopped)"))
        except Exception:
            return False

    def wait(self, seconds: float) -> None:
        end = time.time() + seconds
        last_poll = 0.0
        while True:
            self.check()
            now = time.time()
            if now - last_poll > 2:
                last_poll = now
                if self.stopped_on_page():
                    self.stop_flag = True
                    raise Stop()
            if now >= end:
                return
            self.nap(min(0.5, end - now))

    def abort(self) -> None:
        self.stop_flag = True
        try:
            self.page.evaluate("() => window.__pigeon && window.__pigeon.send({target:'page',cmd:'abort'})")
        except Exception:
            pass

    # ---- commands --------------------------------------------------------------------------
    # Retrying after a lost page context is only safe for commands that don't act on Reddit.
    IDEMPOTENT = {"ping", "hud", "browse", "readPost", "clickLink", "scanPage", "scanInbox", "idleClick", "moveCursor", "url", "searchResults"}
    _START = """([id, c]) => { const r = (window.__pigeonRes = window.__pigeonRes || {});
        window.__pigeon.send(Object.assign({target: 'page'}, c)).then(v => { r[id] = {v: v === undefined ? null : v}; },
                                                                       e => { r[id] = {e: String(e)}; }); }"""
    _POLL = """id => { const x = window.__pigeonRes && window.__pigeonRes[id]; if (x) delete window.__pigeonRes[id];
        const p = window.__pigeon; return {r: x || null, q: p && p.drain ? p.drain() : []}; }"""
    _DONE = """res => window.__pigeon && window.__pigeon.done && window.__pigeon.done(res)"""

    def cmd(self, c: dict, timeout: float = 180.0) -> Any:
        attempts = 3 if c.get("cmd") in self.IDEMPOTENT else 1
        last: Exception | None = None
        for _ in range(attempts):
            self.check()
            try:
                self.ensure()
                return self._run(c, timeout)
            except Stop:
                raise
            except Exception as e:  # navigation destroyed the context, page closed, timeout...
                last = e
                self.nap(1)
        raise last or RuntimeError(f"command failed: {c.get('cmd')}")

    def _run(self, c: dict, timeout: float) -> Any:
        """Start the command in the page and poll for its result, so a stop request (from another thread, via
        `stop_flag`, or the on-page Stop button) can abort it mid-flight instead of waiting it out."""
        try:
            return self._run_inner(c, timeout)
        finally:
            if self.focus is not None:
                self.focus.release()  # reading, waiting and thinking happen with the window behind

    def _run_inner(self, c: dict, timeout: float) -> Any:
        cid = uuid.uuid4().hex
        self.page.evaluate(self._START, [cid, c])
        end = time.time() + timeout
        aborted_at: float | None = None
        last_page_poll = 0.0
        busy_until = 0.0
        while True:
            if self.on_tick:
                self.on_tick()
            polled = self.page.evaluate(self._POLL, cid)
            r, ops = polled.get("r"), polled.get("q") or []
            if ops:  # the page asked for real input: do it now, tell it, and look again straight away
                waited = self.focus.waited if self.focus is not None else 0.0
                done = [self._input(o["id"], o["op"]) for o in ops]
                if self.focus is not None:
                    end += self.focus.waited - waited  # waiting for the person or another agent is not the command being slow
                self.page.evaluate(self._DONE, done)
                busy_until = time.time() + 1.5
            if r is not None:
                if "e" in r:
                    raise RuntimeError(r["e"])
                res = r["v"]
                if isinstance(res, dict) and res.get("aborted"):
                    self.stop_flag = True
                    raise Stop()
                return res  # a finished command is returned even if a stop arrived meanwhile; the next check() stops
            now = time.time()
            if now - last_page_poll > 2:
                last_page_poll = now
                if self.stopped_on_page():
                    self.stop_flag = True
            if self.stop_flag:
                if aborted_at is None:
                    aborted_at = now
                    self.page.evaluate("() => window.__pigeon.send({target:'page',cmd:'abort'})")
                elif now - aborted_at > 5:
                    raise Stop()  # the command isn't answering; give up on it
            if now > end:
                self.page.evaluate("() => window.__pigeon.send({target:'page',cmd:'abort'})")
                raise TimeoutError(f"timed out: {c.get('cmd')}")
            if not ops:
                if self.focus is not None and self.focus.held and now > busy_until:
                    self.focus.release()
                self.nap(0.03 if now < busy_until else 0.12)  # quick while input is flowing, so a move or a key never waits on a poll

    # ---- real input ------------------------------------------------------------------------
    NAMED_KEYS = {"Backspace", "Enter", "Tab", "Shift+Enter", "Delete", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"}

    def _paced(self, steps, act) -> None:
        """Run act(*step) for each step on the page's own clock (each step's last value is ms since the previous one)."""
        t0, due = time.perf_counter(), 0.0
        for st in steps:
            if self.stop_flag:
                raise Stop()
            due += st[-1] / 1000
            lag = t0 + due - time.perf_counter()
            if lag > 0:
                time.sleep(lag)
            act(*st[:-1])

    def _input(self, oid: int, op: dict) -> dict:
        """One piece of real input the content script asked for, done with the browser's own mouse and keyboard: the page receives
        trusted events (isTrusted) and scrolls from real wheel events. Coordinates are the page's (CSS pixels, viewport)."""
        m, kb = self.page.mouse, self.page.keyboard
        try:
            if self.focus is not None:
                from ..focus import _Stopped
                try:
                    self.focus.take()  # the front, and only while the person is away from mouse and keyboard
                except _Stopped:
                    raise Stop()
            t = op.get("t")
            if t == "path":
                self._paced(op["pts"], lambda x, y: m.move(float(x), float(y)))
            elif t == "wheel":
                self._paced(op["steps"], lambda dy: m.wheel(0, float(dy)))
            elif t == "click":
                m.move(float(op["x"]), float(op["y"]))
                m.down()
                time.sleep(max(0.02, min(0.4, op.get("hold", 90) / 1000)))
                m.up()
            elif t == "key":
                key, hold = str(op["key"]), max(0.01, min(0.3, op.get("hold", 40) / 1000))
                if key == "Shift+Enter":
                    kb.down("Shift"); kb.down("Enter"); time.sleep(hold); kb.up("Enter"); kb.up("Shift")
                elif key in self.NAMED_KEYS or (len(key) == 1 and key.isascii() and key.isprintable()):
                    kb.down(key); time.sleep(hold); kb.up(key)
                else:  # a character no key on the keyboard makes (emoji, curly quotes): it goes in as text, like an IME would
                    kb.insert_text(key)
            else:
                return {"id": oid, "ok": False, "error": f"unknown input {t!r}"}
            return {"id": oid, "ok": True}
        except Stop:
            return {"id": oid, "ok": False, "error": "stopped"}
        except Exception as e:
            return {"id": oid, "ok": False, "error": str(e)[:200]}

    def hud(self, text: str) -> None:
        try:
            self.cmd({"cmd": "hud", "text": text}, 5)
        except Exception:
            pass

    # ---- navigation ------------------------------------------------------------------------
    def navigate(self, url: str, settle=(0.9, 6.0, 1.9)) -> None:
        self.check()
        self.page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        self.ready()
        self.wait(clamp(lognormal(settle[2], 0.4), settle[0], settle[1]))

    def click_nav(self, href_includes: str, fallback_url: str) -> bool:
        """Click a link like a person would; if it isn't there, just go to the URL."""
        r = self.cmd({"cmd": "clickLink", "hrefIncludes": href_includes}, 10)
        if r and r.get("ok"):
            needle = href_includes.lower()
            end = time.time() + 10
            while time.time() < end:
                self.check()
                if needle in self.page.url.lower():
                    self.ready()
                    self.wait(clamp(lognormal(1.5, 0.4), 0.7, 5.0))
                    return True
                self.follow_through(0.3)
        self.navigate(fallback_url)
        return False

    # ---- getting around like a person: links, the search bar, the back arrow; the address bar only as a last resort ----------------
    def _path(self) -> str:
        return re.sub(r"^https?://[^/]+", "", self.page.url).split("?")[0].split("#")[0].rstrip("/").lower()

    def _arrive(self, ok, timeout: float = 12.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            self.check()
            if ok():
                self.ready()
                self.wait(clamp(lognormal(1.5, 0.4), 0.7, 5.0))
                return True
            self.follow_through(0.3)
        return False

    def open_sub(self, name: str) -> str:
        """Go to r/<name> the way a person would (founder: "click the search bar and search itself"): a link to it that's on screen
        (the left nav's communities) some of the time, otherwise the search bar (type the name, pick it from the suggestions, or press
        Enter and pick it from the results). Only if all of that fails, the address. Returns how it got there."""
        want = f"/r/{name}".lower()
        here = lambda: self._path() == want
        if here():
            return "here"
        prefs = ["link", "search"] if random.random() < 0.45 else ["search"]
        for prefer in prefs:
            try:
                r = self.cmd({"cmd": "openSub", "name": name, "prefer": prefer}, 60) or {}
            except Stop:
                raise
            except Exception:
                r = {}
            if not r.get("ok"):
                continue
            if r.get("how") == "enter":  # searched: pick the community from the results page
                if self._arrive(lambda: "/search" in self._path() or here(), 15) and not here():
                    try:
                        r = self.cmd({"cmd": "openSub", "name": name, "prefer": "results"}, 30) or {}
                    except Stop:
                        raise
                    except Exception:
                        r = {}
                    if r.get("ok") and self._arrive(here):
                        return "search results"
                break
            if self._arrive(here):
                return r.get("how") or prefer
        self.navigate(f"https://www.reddit.com/r/{name}/")
        return "address"

    def sort_feed(self, sort: str = "rising") -> bool:
        """Sort this feed (Rising, New...) through Reddit's own "Sort by" menu. False if it couldn't: the feed stays as it is."""
        try:
            r = self.cmd({"cmd": "sortFeed", "sort": sort}, 30) or {}
        except Stop:
            raise
        except Exception:
            return False
        if r.get("already"):
            return True
        return bool(r.get("ok")) and self._arrive(lambda: self._path().endswith("/" + sort.lower()), 12)

    def search(self, q: str, here: bool = False) -> list[dict]:
        """Search Reddit for a topic through the search bar (here=True: only this community), and return the posts it lists."""
        try:
            r = self.cmd({"cmd": "searchFor", "q": q, "here": here}, 60) or {}
        except Stop:
            raise
        except Exception:
            return []
        if not r.get("ok") or not self._arrive(lambda: "/search" in self._path(), 15):
            return []
        self.wait(clamp(lognormal(2.0, 0.4), 1.0, 5.0))  # the results fill in
        try:
            return (self.cmd({"cmd": "searchResults"}, 20) or {}).get("posts") or []
        except Stop:
            raise
        except Exception:
            return []

    def back(self) -> str:
        """Back to where we came from: Reddit's own back arrow if it's on screen, else the browser's back button."""
        before = self.page.url
        moved = lambda: self.page.url != before
        try:
            r = self.cmd({"cmd": "goBack"}, 10) or {}
        except Stop:
            raise
        except Exception:
            r = {}
        if r.get("ok") and self._arrive(moved, 8):
            return "arrow"
        self.check()
        try:
            self.page.go_back(wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            return "none"
        if self._arrive(moved, 8):
            return "browser"
        return "none"

    def reddit_json(self, path: str) -> Any:
        """Same-origin fetch from the logged-in page (used for subreddit discovery)."""
        sep = "&" if "?" in path else "?"
        return self.page.evaluate(
            """async p => { const r = await fetch(p, {credentials:'include', headers:{Accept:'application/json'}});
                            if (!r.ok) throw new Error(String(r.status)); return r.json(); }""",
            f"{path}{sep}raw_json=1",
        )


def lognormal(median: float, sigma: float = 0.45) -> float:
    return median * random.lognormvariate(0, sigma)


def clamp(x: float, lo: float, hi: float) -> float:
    return min(hi, max(lo, x))
