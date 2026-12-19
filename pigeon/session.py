"""The interactive part of `pigeon run`: keeps the browser open, serves the control channel, and lets tools
(Pigeon) attach to the live session."""
from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path
from typing import Callable

from .control import SessionControl
from .engine import proxy_session_key
from .agent.attach import PigeonHost


def one_tab(context, log: Callable[[str], None] = print) -> Callable[[], None]:
    """One window, one tab (founder). A page that opens anyway (a link with target=_blank, window.open, a new tab or window) is folded
    back: a Reddit page opens in the one tab instead, anything else is just closed. The `page` event only notes it (no Playwright call
    inside an event handler); the returned function, called from the session loop, does the folding."""
    pending: list = []
    context.on("page", lambda p: pending.append(p))  # a plain function: Playwright tags handlers, a builtin method can't be tagged

    def fold() -> None:
        for new in list(pending):
            pages = [p for p in context.pages if p is not new and not p.is_closed()]
            if new.is_closed() or not pages:
                pending.remove(new)  # gone already, or it IS the only tab now: keep it
                continue
            url = new.url
            if url in ("", "about:blank") and getattr(new, "_pigeon_waits", 0) < 8:
                new._pigeon_waits = getattr(new, "_pigeon_waits", 0) + 1  # not navigated yet: look again next tick (~3 s at most)
                continue
            pending.remove(new)
            try:
                new.close()
            except Exception:
                pass
            if url.startswith(("http://", "https://")):
                try:
                    pages[0].goto(url, wait_until="commit")
                    pages[0].bring_to_front()
                except Exception as e:
                    log(f"couldn't open {url[:80]} in the tab: {str(e)[:80]}")
    return fold


def interactive(context, pid: int, info: dict, *, home: Path, log: Callable[[str], None] = print,
                tick: float = 0.4, host_factory=PigeonHost, client=None,
                should_stop: Callable[[], bool] = lambda: False, exit_ip: str = "") -> None:
    """Open the profile's start page, then block until the browser closes. While it is open, the control channel
    is up, and an attached Pigeon agent (if asked for) runs here, on the thread that owns the browser."""
    from playwright.sync_api import TimeoutError as PWTimeout

    closed = threading.Event()
    context.on("close", lambda *_: closed.set())
    page = context.pages[0] if context.pages else context.new_page()
    for extra in context.pages[1:]:  # one window, one tab
        extra.close()
    fold_tabs = one_tab(context, log)
    central = None
    if client is not None and info.get("team_id"):  # the team's shared memory: who was DMed, where we commented
        from .agent.central import CentralBrain
        central = CentralBrain(client, info["team_id"], pid)
    host = host_factory(pid, home, central)
    px = info.get("proxy") or {}  # whether this browser is on a proxy, and its label: never the address or the credentials
    # proxy_id says "same proxy as that profile?" without the address or credentials (a hash of server+username: a gateway that hands each
    # account its own sticky username is different identities on one host). exit_ip_id hashes the measured exit IP without exposing it.
    pid_hash = proxy_session_key(px, pid)
    net = {"proxied": bool(px), "proxy_name": px.get("name") or "", "proxy_id": pid_hash}
    ip_val = exit_ip or info.get("exit_ip") or ""
    if ip_val:
        net["exit_ip_id"] = hashlib.sha256(ip_val.encode()).hexdigest()[:12]
    host.network = net
    host.should_stop = should_stop
    ctl = SessionControl(pid, home)
    host.mount(ctl)
    ctl.start()
    log(f"control channel up for profile {pid}: `pigeon agent attach {pid}` connects the agent")
    # Up BEFORE the start page loads (founder: "always takes too much time to connect"): the front page then /login through a proxy
    # takes tens of seconds, and the Pigeon panel in this window can't connect until the channel answers. Status answers at once;
    # browser jobs queue and start when the loop below runs.
    try:
        from .reddit_only import FRONT_PAGE, open_start  # Reddit is reached from a search result; the start page from inside Reddit
        try:
            open_start(page, info.get("start_url") or FRONT_PAGE, log=log)
        except Exception as e:  # a search or page that times out must not end the session: the browser stays open for the person
            log(f"couldn't reach the start page ({str(e)[:120]}); staying where the browser is")
        while not closed.is_set():
            if should_stop():
                log("stop requested: closing and syncing")
                break
            if getattr(host, "close_requested", False):
                log("today's work is done: closing and syncing")
                break
            try:
                context.wait_for_event("close", timeout=tick * 1000)  # also pumps Playwright's events
            except PWTimeout:
                pass
            except Exception:
                break  # the browser is gone
            if closed.is_set():
                break
            fold_tabs()
            host.pump(context)
    finally:
        host.shutdown()  # stop any running agent and persist Pigeon state before the profile is packed and uploaded
        ctl.close()
