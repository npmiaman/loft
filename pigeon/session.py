"""The interactive part of `pigeon run`: keeps the browser open, serves the control channel, and lets tools
(Pigeon) attach to the live session."""
from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path
from typing import Callable

from . import analytics as an
from .control import SessionControl
from .engine import proxy_session_key
from .agent.attach import PigeonHost


def track_bandwidth(context, st, *, save_step: int = 262_144) -> None:
    """Count the session's proxy bytes into State without blocking the event loop. With Pigeon's gateway (the normal case) these are
    the exact bytes it carried, what a residential proxy bills, and cache hits cost nothing; otherwise response Content-Length."""
    pending = [0]
    route = getattr(context, "pigeon_gateway", None)
    seen = [route.total if route is not None else 0]

    def on_response(resp) -> None:
        try:
            if route is not None:
                size = route.total - seen[0]
                seen[0] = route.total
            else:
                headers = getattr(resp, "headers", None) or {}
                cl = headers.get("content-length") or headers.get("Content-Length") or ""
                size = int(cl) if str(cl).isdigit() else 2048
            if size <= 0:
                return
            st.record_bytes(size, flush=False)
            pending[0] += size
            if pending[0] >= save_step:
                pending[0] = 0
                st.save()
        except Exception:
            pass

    try:
        context.on("response", on_response)
    except Exception:
        pass


def interactive(context, pid: int, info: dict, *, home: Path, log: Callable[[str], None] = print,
                tick: float = 0.4, host_factory=PigeonHost, client=None,
                should_stop: Callable[[], bool] = lambda: False, exit_ip: str = "") -> None:
    """Open the profile's start page, then block until the browser closes. While it is open, the control channel
    is up, and an attached Pigeon agent (if asked for) runs here, on the thread that owns the browser."""
    from playwright.sync_api import TimeoutError as PWTimeout

    closed = threading.Event()
    context.on("close", lambda *_: closed.set())
    page = context.pages[0] if context.pages else context.new_page()
    if info.get("start_url"):
        page.goto(info["start_url"])

    central = None
    if client is not None and info.get("team_id"):  # the team's shared memory: who was DMed, where we commented
        from .agent.central import CentralBrain
        central = CentralBrain(client, info["team_id"], pid)
    host = host_factory(pid, home, central)
    track_bandwidth(context, host.st)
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
    t0, why, mb0 = time.time(), "window_closed", _mb(host)
    an.track("session_started", profile_id=pid, has_proxy=bool(px), has_central=central is not None, has_start_url=bool(info.get("start_url")),
             has_exit_ip=bool(ip_val))
    try:
        while not closed.is_set():
            if should_stop():
                log("stop requested: closing and syncing")
                why = "stop_requested"
                break
            try:
                context.wait_for_event("close", timeout=tick * 1000)  # also pumps Playwright's events
            except PWTimeout:
                pass
            except Exception:
                why = "browser_gone"
                break  # the browser is gone
            if closed.is_set():
                break
            host.pump(context)
    except BaseException as e:
        why = "error"
        an.capture_exception(e, profile_id=pid, phase="interactive")
        raise
    finally:
        host.shutdown()  # stop any running agent and persist Pigeon state before the profile is packed and uploaded
        ctl.close()
        mb1 = _mb(host)
        an.track("session_ended", profile_id=pid, reason=why, duration_ms=int((time.time() - t0) * 1000),
                 mb_used_today=mb1, mb_used_session=round(max(0.0, mb1 - mb0), 2) if mb1 is not None and mb0 is not None else None,
                 daily_mb_cap=_cap(host))


def _mb(host):
    try:
        return round(float(host.st.mb_used_today()), 2)
    except Exception:
        return None


def _cap(host):
    try:
        return host.st.settings.get("daily_mb_cap") or 0
    except Exception:
        return None
