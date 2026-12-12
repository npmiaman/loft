"""Pigeon as an MCP server: Claude opens and closes Loft's Camoufox profiles and drives the Pigeon agent inside them.

Claude is the supervisor. It reads the agent's drafts, edits or rejects them, approves the good ones, then tells the agent
to send. The agent itself (cursor, typing, pacing, the daily cap and active hours in `governor.py`) still runs inside
the browser session, so Claude can ask for a send but cannot bypass the limits.

    claude mcp add pigeon -- pigeon mcp            # needs the desktop app/API running:  pigeon app --no-window

Two channels, both local, both already there:
  * profiles   the desktop app's /v1 REST API (X-API-Key)      -> start / stop / list
  * the agent  the live session's control channel (control.py) -> status, ops, jobs

Claude can also run a whole campaign: `fleet`, `review_queue` and `fleet_run` work across every live profile at once, `profile_create`
adds accounts (refused until the Pigeon extension is installed), and `agent_op` / `agent_job` reach every operation the agent has.
Everything stays on Reddit: Loft's browser refuses other sites (reddit_only.py), and URLs given to scans are checked here too.

`pigeon mcp --no-send` leaves out the tools that contact people (send_lead, post_comment, submit, and agent_run in dm/full mode).
The daily cap, active hours and pacing can't be changed from here unless the server was started with `--allow-governor`."""
from __future__ import annotations

import asyncio
import contextvars
import functools
import os
import time
from typing import Any

import httpx

from . import analytics as an
from . import control
from .client import PigeonError
from .netguard import direct_client, require_loopback

MAX_LIVE_DEFAULT = 2  # browsers running at once (each is a full Camoufox); the plan allowance (PIGEON_MAX_LIVE_PROFILES) overrides
RUN_MODES = ("find", "dm", "full")
SENDING_MODES = ("dm", "full")
# Over HTTP a client can ask for a read-only session (header X-Pigeon-No-Send: 1, see mcp_http.py). Set per request; it can only tighten.
REQUEST_NO_SEND: contextvars.ContextVar[bool] = contextvars.ContextVar("pigeon_request_no_send", default=False)
CONTACT_JOBS = ("send", "post", "submit", "reply", "reply_comment")  # jobs that reach other people on Reddit
# Settings that bound how hard an account is pushed. Raising them is how accounts get banned, so they need --allow-governor.
GOVERNOR_KEYS = ("daily_dm_cap", "comments_per_day", "active_start", "active_end", "min_gap_sec", "max_gap_sec", "warmup", "pace",
                 "max_upvotes_per_session", "posts_per_day", "session_minutes", "daily_mb_cap")


def _job_kinds() -> tuple[str, ...]:
    from .agent.ops import BROWSER_OPS
    return BROWSER_OPS


def _op_names() -> list[str]:
    from .agent.ops import STATE_OPS
    return sorted(STATE_OPS)


def _local_key() -> str:
    from .desktop import api_key
    return api_key()


def _need_reddit(url: str) -> None:
    from .reddit_only import is_reddit_url
    if not is_reddit_url(url):
        raise RuntimeError(f"Loft only opens Reddit; {url[:80]!r} isn't a reddit.com URL.")


_ACTIVE_RELAY: Any = None
_ACTIVE_RELAY_REQUIRED: bool = False


def set_relay(relay: Any = None, *, relay_required: bool = False) -> None:
    """Attach the active outbound RelayHub (called by `pigeon mcp --http` when node relaying is enabled)."""
    global _ACTIVE_RELAY, _ACTIVE_RELAY_REQUIRED
    _ACTIVE_RELAY, _ACTIVE_RELAY_REQUIRED = relay, relay_required


class Backend:
    """Everything the tools do, as plain methods. No MCP types in here, so tests drive it directly."""

    def __init__(self, base: str | None = None, key: str | None = None, *, send: bool = True, allow_governor: bool = False, require_proxy: bool = False,
                 transport: httpx.BaseTransport | None = None, home=None, relay: Any = None, relay_required: bool = False,
                 unique_ip: bool | None = None):
        # Claude's side of the network boundary: local control plane, no proxy (see netguard.py)
        self.base = (base or require_loopback(os.environ.get("PIGEON_API_BASE") or "http://127.0.0.1:4410/v1", "PIGEON_API_BASE")).rstrip("/")
        self.key = key or os.environ.get("PIGEON_API_KEY") or _local_key()
        self._send = send
        self.allow_governor = allow_governor
        self.require_proxy = require_proxy
        self.unique_ip = (require_proxy or os.environ.get("PIGEON_UNIQUE_IP") == "1") if unique_ip is None else unique_ip
        self.relay = relay
        self.relay_required = relay_required
        from . import allowance
        self.max_live = allowance.browsers()  # the plan: one browser = one profile
        self.home = home
        self._claude_writes_on: set[int] = set()
        self.http = direct_client(base_url=self.base, headers={"X-API-Key": self.key}, timeout=30.0, transport=transport)

    def _relay_active(self) -> Any:
        hub = self.relay if self.relay is not None else _ACTIVE_RELAY
        req = self.relay_required or _ACTIVE_RELAY_REQUIRED
        if hub is not None and (hub.has_node() or req):
            return hub
        return None

    @property
    def send(self) -> bool:
        """Sending is on for the server AND for this request: over HTTP a client may ask for a read-only session (it can only tighten)."""
        return self._send and not REQUEST_NO_SEND.get()

    # ---- profiles (the desktop app's /v1 API) ----
    def _api(self, method: str, path: str, body: dict | None = None, timeout: float = 30.0) -> Any:
        hub = self._relay_active()
        if hub is not None:
            status, data = hub.request(method, path, body, timeout=timeout)
            if status == 401:
                raise RuntimeError("The Pigeon API key was rejected on the user browser node.")
            if not (200 <= status < 300):
                detail = data.get("detail", str(data)) if isinstance(data, dict) else str(data)
                raise RuntimeError(f"Pigeon API {status}: {detail}")
            return data if data is not None else {}
        try:
            r = self.http.request(method, path, json=body, timeout=timeout)
        except httpx.ConnectError:
            raise RuntimeError("The Pigeon app isn't running. Start it with `pigeon app --no-window` (it serves the API on :4410).")
        if r.status_code == 401:
            raise RuntimeError("The Pigeon API key was rejected. It's the one printed by `pigeon apikey` (or set PIGEON_API_KEY).")
        if not r.is_success:
            detail = r.json().get("detail", r.text) if r.content else r.reason_phrase
            raise RuntimeError(f"Pigeon API {r.status_code}: {detail}")
        return r.json() if r.content else {}

    def profiles(self) -> list[dict]:
        keep = ("id", "name", "os", "running", "tags", "notes", "proxy_host", "start_url")
        relayed = self._relay_active() is not None
        return [{k: p[k] for k in keep if k in p} | {"live": bool(p.get("live")) if relayed else control.is_live(p["id"], self.home)}
                for p in self._api("GET", "/profiles")]

    def _is_live(self, pid: int) -> bool:
        if self._relay_active() is not None:
            return any(p["id"] == pid and p["live"] for p in self.profiles())
        return control.is_live(pid, self.home)

    def profile_start(self, pid: int, headless: bool = False, _live_count: int | None = None, wait: float = 0.0) -> dict:
        live = _live_count if _live_count is not None else len([p for p in self._live() if p["id"] != pid])
        if live >= self.max_live:
            raise RuntimeError(f"{live} profiles are already running (limit {self.max_live}: each is a full browser). Stop one with profile_stop, "
                               "or raise PIGEON_MAX_LIVE_PROFILES if this machine can take more.")
        self._api("POST", f"/profiles/{pid}/start",
                  {"headless": headless, "require_proxy": self.require_proxy, "unique_ip": self.unique_ip})
        if wait <= 0:
            return {"ok": True, "note": "Starting. Poll agent_status(id) until it answers; Camoufox takes a few seconds to launch. Then call proxy_check(id) and ask the person about the proxy if it isn't connected."}
        # Wait here until the agent answers, so callers never poll a browser that is still booting
        # (each early poll would otherwise come back as a "not running" error).
        end = time.monotonic() + min(wait, 120.0)
        last = ""
        while True:
            try:
                st = self.status(pid)
                return {"ok": True, "running": True, "status": st,
                        "note": "Running with the agent attached. Next: proxy_check(id), and ask the person about the proxy if it isn't connected."}
            except RuntimeError as e:
                last = str(e)
            if time.monotonic() >= end:
                return {"ok": True, "running": False,
                        "note": f"Still launching after {int(wait)}s ({last}). Call agent_wait(id) to keep waiting."}
            time.sleep(2.0)

    def shared_limits(self) -> dict:
        """What's left of the team's shared DM / comment / post pool (all accounts together, last 24h)."""
        if self._relay_active() is not None:
            return self._api("GET", "/shared/usage")
        from . import shared
        try:
            return shared.usage(shared.brain())
        except Exception as e:
            raise RuntimeError(f"Couldn't read the team's limits: {e}")

    def proxy_check(self, pid: int) -> dict:
        """Is this profile's browser on a proxy? Says so plainly and what to ask the person. Never returns the address or credentials."""
        prof = next((p for p in self._api("GET", "/profiles") if p["id"] == pid), None)
        if prof is None:
            raise RuntimeError(f"No profile {pid}.")
        host = prof.get("proxy_host") or ""
        if not host and (srv := ((prof.get("proxy") or {}).get("server") or "").strip()):
            from urllib.parse import urlsplit
            u = urlsplit(srv if "://" in srv else ("http://" + srv))
            host = f"{u.hostname}:{u.port}" if u and u.port else (u.hostname if u and u.hostname else "")
        configured = bool(host)
        out: dict = {"id": pid, "name": prof.get("name"), "proxy_configured": configured, "proxy_host": host or None}
        live_on: bool | None = None
        if self._is_live(pid):
            net = self.status(pid).get("network") or {}
            live_on = net.get("proxied")
            out["running_on_proxy"] = live_on
            out["proxy_name"] = net.get("proxy_name") or None
        if configured and live_on is not False:
            out["verdict"] = "connected"
            out["ask_person"] = (f"Profile {pid} ({prof.get('name')}) is on a proxy ({host}). Keep it, or change it? "
                                 "If they want to change it, call proxy_open_loft.")
        else:
            out["verdict"] = "not connected"
            out["ask_person"] = (f"Profile {pid} ({prof.get('name')}) is NOT on a proxy: Reddit sees the person's own IP. "
                                 "Ask: continue without one, or add a proxy now? If they want one, call proxy_open_loft and wait for them to say it's saved, then call proxy_check again. "
                                 "A running profile needs a restart (profile_stop, profile_start) to pick up a new proxy.")
        out["note"] = "Ask the person and wait for their answer. Don't start campaign work on an unproxied account until they've chosen."
        return out

    def proxy_open_loft(self, pid: int | None = None) -> dict:
        """Open the Loft app (Accounts page) in the person's browser so they can add or change a proxy themselves. Claude never handles the proxy's credentials."""
        import webbrowser
        url = self.base.rsplit("/v1", 1)[0] + "/#accounts"
        if self._relay_active() is not None:
            who = f" Profile {pid}: open its menu, choose Edit, and fill in Proxy (use Test to check it)." if pid is not None else ""
            return {"opened": False, "url": url, "relayed": True,
                    "note": f"Loft is running on your computer at {url}.{who} Ask the person to tell you when it's saved, then call proxy_check again."}
        if os.environ.get("PIGEON_HOSTED"):  # Loft runs on a server: a browser opened here would open on the server, where nobody is looking
            who = f" Profile {pid}: open its menu, choose Edit, and fill in Proxy (use Test to check it)." if pid is not None else ""
            return {"opened": False, "url": url, "hosted": True,
                    "note": "Loft runs on your server, so I can't open it for you. Open an SSH tunnel from your computer: "
                            f"`ssh -L 4410:127.0.0.1:4410 <you>@<your-server>`, then open {url} in your browser.{who} "
                            "Ask the person to tell you when it's saved, then call proxy_check again."}
        try:
            opened = webbrowser.open(url)
        except Exception:
            opened = False
        who = f" Profile {pid}: open its menu, choose Edit, and fill in Proxy (use Test to check it)." if pid is not None else ""
        return {"opened": bool(opened), "url": url,
                "note": f"Loft is at {url}.{who} Ask the person to tell you when it's saved, then call proxy_check again."
                        + ("" if opened else " Couldn't open a browser from here: give the person the URL.")}

    def profile_stop(self, pid: int) -> dict:
        self._api("POST", f"/profiles/{pid}/stop")
        return {"ok": True, "note": "Closing and syncing the profile."}

    # ---- the agent inside a running session (control channel) ----
    def _ctl(self, pid: int, method: str, path: str, body: dict | None = None, timeout: float = 130.0) -> dict:
        if self._relay_active() is not None:
            return self._api("POST", f"/profiles/{pid}/ctl", {"method": method, "path": path, "body": body, "timeout": timeout},
                             timeout=timeout + 5.0)
        try:
            return control.request(pid, method, path, body, home=self.home, timeout=timeout)
        except PigeonError as e:
            raise RuntimeError(str(e))

    def status(self, pid: int) -> dict:
        return self._ctl(pid, "GET", "/pigeon/status", timeout=15.0)

    def wait(self, pid: int, seconds: float = 45.0) -> dict:
        """Block until the agent is idle (or `seconds` pass, max 120), then return its status. `last` holds the result."""
        end = time.monotonic() + min(max(seconds, 1.0), 120.0)
        st = self.status(pid)
        while st.get("state") != "idle" and time.monotonic() < end:
            time.sleep(2.0)
            st = self.status(pid)
        return st

    def op(self, pid: int, name: str, **args) -> dict:
        return self._ctl(pid, "POST", "/pigeon/op", {"op": name, "args": {k: v for k, v in args.items() if v is not None}})

    def _claude_writes(self, pid: int) -> None:
        """Finding is the agent's job, writing is Claude's. Every session driven from here is switched to writer=claude once, so the
        agent never writes a DM, comment or post of its own (it still reads Reddit, grades fit and queues leads)."""
        if pid not in self._claude_writes_on:
            self.op(pid, "settings_set", pairs={"writer": "claude"})
            self._claude_writes_on.add(pid)

    def _proxied(self, pid: int) -> bool | None:
        return (self.status(pid).get("network") or {}).get("proxied")

    def job(self, pid: int, kind: str, **args) -> dict:
        if self.require_proxy and self._proxied(pid) is not True:
            raise RuntimeError(f"Profile {pid} isn't confirmed to be on a proxy, and this server was started with --require-proxy. "
                               "Give the profile a proxy (profile_create proxy=...), or restart without the flag if the person accepts their own IP.")
        self._claude_writes(pid)
        out = self._ctl(pid, "POST", "/pigeon/job", {"kind": kind, "args": {k: v for k, v in args.items() if v is not None}}, timeout=20.0)
        return out | {"note": "Started. Use agent_wait(id) or agent_status(id); the result appears in `last`."}

    def run(self, pid: int, mode: str = "find", minutes: float | None = None) -> dict:
        if mode not in RUN_MODES:
            raise RuntimeError(f"mode must be one of {', '.join(RUN_MODES)}")
        if mode in SENDING_MODES and not self.send:
            raise RuntimeError("Sending is off here (--no-send, or this session is read-only), so only mode 'find' is allowed.")
        return self.job(pid, "run", mode=mode, minutes=minutes)

    def stop(self, pid: int) -> dict:
        return self._ctl(pid, "POST", "/pigeon/stop", {}, timeout=15.0)

    # ---- everything the agent can do ----
    def ops(self) -> list[str]:
        return _op_names()

    def agent_op(self, pid: int, name: str, args: dict | None = None) -> dict:
        """Any state operation (settings, product, subreddits, templates, leads, team memory...). Guarded where it matters."""
        args = dict(args or {})
        if name not in _op_names():
            raise RuntimeError(f"unknown op {name!r}; choices: {', '.join(_op_names())}")
        if name == "settings_set" and not self.allow_governor:
            hit = [k for k in (args.get("pairs") or {}) if k in GOVERNOR_KEYS]
            if hit or args.get("restart_warmup"):
                raise RuntimeError(f"{', '.join(hit) or 'warm-up'} limit how hard the account is pushed, so this server won't change "
                                   "it. Start it with --allow-governor if you really mean to.")
        return self.op(pid, name, **args)

    def agent_job(self, pid: int, kind: str, args: dict | None = None) -> dict:
        """Any browser job: run, setup, discover, send, post, replies, scan, submit, doctor."""
        args = dict(args or {})
        if kind not in _job_kinds():
            raise RuntimeError(f"unknown job {kind!r}; choices: {', '.join(_job_kinds())}")
        if kind in CONTACT_JOBS:
            self._need_send()
        if kind == "run":
            return self.run(pid, args.get("mode", "find"), args.get("minutes"))
        if kind == "reply":
            return self.reply(pid, args.get("username", ""), args.get("text", ""))
        if kind == "reply_comment":
            return self.reply_engagement(pid, args.get("id", ""), args.get("text", ""))
        if kind == "scan" and args.get("url"):
            _need_reddit(args["url"])
        return self.job(pid, kind, **args)

    # ---- campaigns: many accounts at once ----
    def profile_create(self, name: str, proxy: str = "", proxy_name: str = "", tags: list[str] | None = None, notes: str = "") -> dict:
        """A new Reddit account profile. Refused (412) until the Pigeon extension is installed: see extension_install."""
        body = {"name": name, "proxy": proxy, "proxy_name": proxy_name, "tags": tags or [], "notes": notes,
                "start_url": "https://www.reddit.com/login"}
        return self._api("POST", "/profiles", body)

    def extension_status(self) -> dict:
        return self._api("GET", "/extension")

    def extension_install(self) -> dict:
        return self._api("POST", "/extension/install")

    def _live(self) -> list[dict]:
        return [p for p in self.profiles() if p["live"]]

    def fleet(self) -> list[dict]:
        """One line per live profile: what it is doing, today's DMs against its cap, lead counts, any error, and `proxied` (is its browser on a proxy: false means that account is on the person's own IP). One call for the whole campaign."""
        out = []
        for p in self._live():
            try:
                st = self.status(p["id"])
                net = st.get("network") or {}
                row = {"id": p["id"], "name": p["name"], "state": st.get("state"), "job": st.get("job"), "last": st.get("last"),
                       "dms_today": (st.get("daily") or {}).get("count"), "cap": st.get("cap"), "leads": st.get("leads"),
                       "error": st.get("error"), "proxied": net.get("proxied"),
                       "proxy_name": net.get("proxy_name") or None,
                       "proxy_id": net.get("proxy_id") or None}
                if net.get("exit_ip_id"):
                    row["exit_ip_id"] = net["exit_ip_id"]
                out.append(row)
            except RuntimeError as e:
                out.append({"id": p["id"], "name": p["name"], "error": str(e)})
        for row, why in self._fleet_warnings(out).items():
            next(r for r in out if r["id"] == row)["warning"] = why
        return out

    @staticmethod
    def _fleet_warnings(rows: list[dict]) -> dict[int, str]:
        """Per profile id: why this account is at risk. Accounts on one IP get linked by Reddit; an unproxied one is on the person's own IP."""
        out: dict[int, str] = {}
        by_proxy: dict[str, list[int]] = {}
        by_exit: dict[str, list[int]] = {}
        for r in rows:
            if r.get("proxied") is False:
                out[r["id"]] = "not on a proxy: this account uses the person's own IP"
            else:
                if r.get("proxy_id"):
                    by_proxy.setdefault(r["proxy_id"], []).append(r["id"])
                if r.get("exit_ip_id"):
                    by_exit.setdefault(r["exit_ip_id"], []).append(r["id"])
        for ids in by_proxy.values():
            if len(ids) > 1:
                for i in ids:
                    out[i] = f"shares one proxy with profile(s) {', '.join(str(x) for x in ids if x != i)}: Reddit links accounts on the same IP. Give each its own."
        for ids in by_exit.values():
            if len(ids) > 1:
                for i in ids:
                    out.setdefault(i, f"shares an exit IP with profile(s) {', '.join(str(x) for x in ids if x != i)}: Reddit links accounts on the same IP. Give each its own.")
        return out

    # ---- many profiles at once ----
    def profiles_start(self, ids: list[int], headless: bool = False, stagger: float = 6.0, wait: float = 45.0) -> dict:
        """Start several profiles one after another (staggered, so they don't all appear at once), then wait until each answers. A profile that
        fails to start doesn't stop the others."""
        ids = list(dict.fromkeys(int(i) for i in ids))
        if not ids:
            raise RuntimeError("Give at least one profile id.")
        base = len(self._live())
        started: list[dict] = []
        n_started = 0
        for i, pid in enumerate(ids):
            if i:
                time.sleep(min(max(stagger, 0.0), 20.0))
            try:
                self.profile_start(pid, headless, _live_count=base + n_started)
                started.append({"id": pid, "started": True})
                n_started += 1
            except RuntimeError as e:
                started.append({"id": pid, "started": False, "error": str(e)})
        pending = {r["id"] for r in started if r["started"]}
        end = time.monotonic() + min(max(wait, 0.0), 120.0)
        while pending and time.monotonic() < end:
            for pid in list(pending):
                try:
                    self.status(pid)
                    pending.discard(pid)
                except RuntimeError:
                    pass  # not up yet
            if pending:
                time.sleep(2.0)
        for r in started:
            r["ready"] = bool(r["started"]) and r["id"] not in pending
        rows = self.fleet() if any(r["ready"] for r in started) else []
        return {"profiles": started, "warnings": [f"profile {i}: {w}" for i, w in self._fleet_warnings(rows).items()]}

    def profiles_stop(self, ids: list[int]) -> list[dict]:
        out = []
        for pid in dict.fromkeys(int(i) for i in ids):
            try:
                out.append({"id": pid, **self.profile_stop(pid)})
            except RuntimeError as e:
                out.append({"id": pid, "error": str(e)})
        return out

    def fleet_dispatch(self, tasks: list[dict]) -> list[dict]:
        """Different jobs on different profiles in one call, e.g. find on one, replies on another, dm on a third. Each task is {id, kind, args}
        and goes through exactly the checks agent_job does; one failing doesn't stop the rest."""
        out = []
        for t in tasks:
            try:
                pid, kind = int(t["id"]), str(t["kind"])
            except (KeyError, TypeError, ValueError):
                out.append({"error": f"each task needs an id and a kind, got {t!r}"})
                continue
            try:
                out.append({"id": pid, "kind": kind, **self.agent_job(pid, kind, t.get("args"))})
            except RuntimeError as e:
                out.append({"id": pid, "kind": kind, "error": str(e)})
        return out

    def fleet_wait(self, ids: list[int] | None = None, seconds: float = 60.0) -> dict:
        """Wait (up to `seconds`, max 120) until the given profiles, or all running ones, are idle. Returns each one's state."""
        end = time.monotonic() + min(max(seconds, 1.0), 120.0)
        want = {int(i) for i in ids} if ids else None
        while True:
            rows = [r for r in self.fleet() if want is None or r["id"] in want]
            busy = [r["id"] for r in rows if r.get("state") not in ("idle", None)]
            if not busy or time.monotonic() >= end:
                return {"profiles": rows, "still_running": busy}
            time.sleep(3.0)

    def review_queue(self, limit: int = 40) -> dict:
        """Everything waiting on Claude across the live profiles: draft DMs, pending comments, people who wrote back and wait for an answer, and unanswered replies to our comments/posts, tagged with the profile."""
        drafts, comments, answers, engaged = [], [], [], []
        for p in self._live():
            try:
                answers += [{"profile": p["id"], "account": p["name"], **l} for l in self.leads(p["id"], "replied")]
                engaged += [{"profile": p["id"], "account": p["name"], **e} for e in self.engagements(p["id"], "new")]
                drafts += [{"profile": p["id"], "account": p["name"], **l} for l in self.leads(p["id"], "draft")]
                comments += [{"profile": p["id"], "account": p["name"], **o} for o in self.opportunities(p["id"]) if o["status"] == "pending"]
            except RuntimeError:
                continue
        drafts.sort(key=lambda l: -(l.get("fit") or 0))
        return {"draft_dms": drafts[:limit], "pending_comments": comments[:limit], "people_waiting_for_an_answer": answers[:limit],
                "unanswered_engagement": engaged[:limit],
                "totals": {"draft_dms": len(drafts), "pending_comments": len(comments), "people_waiting_for_an_answer": len(answers),
                           "unanswered_engagement": len(engaged)}}

    def fleet_run(self, ids: list[int], mode: str = "find", minutes: float | None = None) -> list[dict]:
        """Start the same job on several profiles. A busy or missing one doesn't stop the rest: each gets its own result."""
        out = []
        for pid in ids:
            try:
                out.append({"id": pid, **self.run(pid, mode, minutes)})
            except RuntimeError as e:
                out.append({"id": pid, "error": str(e)})
        return out

    # ---- supervision: the review queue ----
    def leads(self, pid: int, status: str | None = None) -> list[dict]:
        keep = ("username", "subreddit", "fit", "status", "reason", "intent", "post_title", "post_url", "snippet", "message", "error",
                "created_at", "sent_at", "reply_text", "replied_at", "thread", "conversation", "problem", "specifics")
        return [{k: l.get(k) for k in keep} for l in self.op(pid, "leads_list", status=status)["leads"]]

    def opportunities(self, pid: int) -> list[dict]:
        return self.op(pid, "opps_list")["opportunities"]

    def _need_send(self) -> None:
        if not self.send:
            raise RuntimeError("Sending is off here (--no-send, or this session is read-only).")

    # ---- finding is Claude's job too: it queues what it found, the same way it queues what it writes ----
    def leads_add(self, pid: int, leads: list[dict]) -> dict:
        """Queue people Claude found (in its own browsing, searches or Claude-in-browser). Each lead must carry the evidence: the thread and
        their own words. Anyone already a lead, already contacted, a teammate's lead, or one of our own accounts is skipped."""
        if not leads:
            raise RuntimeError("Give at least one lead.")
        if len(leads) > 100:
            raise RuntimeError("At most 100 leads per call: split the list.")
        clean = []
        for l in leads:
            if not isinstance(l, dict) or not (l.get("username") or "").strip():
                raise RuntimeError(f"each lead needs a username, got {l!r}")
            if not (l.get("snippet") or l.get("reason")):
                raise RuntimeError(f"u/{l['username']}: say why they're a lead (snippet = their own words, reason = why they fit). A bare username isn't evidence.")
            if l.get("post_url"):
                _need_reddit(l["post_url"])
            clean.append({**l, "source": l.get("source") or "claude"})
        return self.op(pid, "leads_add", leads=clean)

    # ---- engagement in any form, and the whole conversation ----
    def engagements(self, pid: int, status: str | None = None) -> list[dict]:
        """Replies to our comments and posts, and mentions, each with the post and the chain of comments it sits in."""
        return self.op(pid, "engagements_list", status=status)["engagements"]

    def read_conversation(self, pid: int, username: str) -> dict:
        """Read the whole direct conversation with someone (private messages and chat, oldest first). Start-then-poll like any job;
        the result is on the lead as `conversation`."""
        return self.job(pid, "read_chat", username=username)

    def reply_engagement(self, pid: int, eid: str, text: str) -> dict:
        """Answer, in public and under their comment, someone who replied to us or mentioned us."""
        self._need_send()
        if not (text or "").strip():
            raise RuntimeError("The reply is empty.")
        e = next((x for x in self.engagements(pid) if x["id"] == eid), None)
        if not e:
            raise RuntimeError(f"No engagement {eid}. List them with engagements.")
        if e["status"] != "new":
            raise RuntimeError(f"That one is already {e['status']}.")
        return self.job(pid, "reply_comment", id=eid, text=text)

    # ---- Claude writes: comments, posts, replies ----
    def opportunity_add(self, pid: int, url: str, draft: str, subreddit: str = "", title: str = "") -> dict:
        _need_reddit(url)
        return self.op(pid, "opp_add", url=url, draft=draft, subreddit=subreddit or None, title=title or None)

    def idea_add(self, pid: int, subreddit: str, title: str, body: str = "", angle: str = "") -> dict:
        return self.op(pid, "idea_add", subreddit=subreddit, title=title, body=body, angle=angle or None)

    def submit_post(self, pid: int, idea_id: str) -> dict:
        self._need_send()
        return self.job(pid, "submit", id=idea_id)

    def reply(self, pid: int, username: str, text: str) -> dict:
        """Answer someone who replied to our DM. Only people who wrote first can be answered: this can't start a cold conversation."""
        self._need_send()
        if not (text or "").strip():
            raise RuntimeError("The reply is empty.")
        lead = next((l for l in self.leads(pid) if l["username"].lower() == username.lower()), None)
        if not lead:
            raise RuntimeError(f"No lead u/{username}.")
        if lead["status"] != "replied":
            raise RuntimeError(f"u/{username} is '{lead['status']}'. You can only answer people who replied (run agent_job replies, then read leads status='replied').")
        return self.job(pid, "reply", username=lead["username"], text=text)

    def send_lead(self, pid: int, username: str) -> dict:
        self._need_send()
        lead = next((l for l in self.leads(pid) if l["username"].lower() == username.lower()), None)
        if not lead:
            raise RuntimeError(f"No lead u/{username}.")
        if lead["status"] != "ready":
            raise RuntimeError(f"u/{username} is '{lead['status']}'. Only approved (ready) leads can be sent: review it, then lead_approve.")
        return self.job(pid, "send", username=lead["username"])

    def post_comment(self, pid: int, opp_id: str) -> dict:
        self._need_send()
        opp = next((o for o in self.opportunities(pid) if o["id"] == opp_id), None)
        if not opp:
            raise RuntimeError(f"No comment opportunity {opp_id}.")
        if opp["status"] != "pending":
            raise RuntimeError(f"That comment is already {opp['status']}.")
        return self.job(pid, "post", id=opp_id)


INSTRUCTIONS = (
    "Pigeon runs Reddit outreach inside Loft's Camoufox browser profiles, and only on Reddit. WHO DOES WHAT: YOU do the thinking, all of it. "
    "You find the people (research communities, read threads, grade fit), you write every DM, comment, post and reply, and you read what "
    "people write back. Pigeon is your hands: it holds the accounts, sends within each account's limits and the team's shared limits, "
    "reads the inbox, and remembers who was already contacted so nobody is messaged twice. Call playbooks() first and follow the one "
    "that matches the request. "
    "To find: read Reddit with whatever you have (browse_reddit_feed / read_reddit_thread, the agent_job scan job on a profile, or your own "
    "web tools or browser), judge fit yourself, then queue people with leads_add (their own words and why they fit) and comment targets "
    "with opportunity_add. Never queue someone you haven't read. "
    "Before writing, read the context: agent_op product_show (what we sell), then for a lead its post_title, snippet, reason and thread "
    "(leads), for a comment the thread (opportunities, or read_reddit_thread). Write like a person: refer to THEIR words, one clear "
    "thing, honest about who we are, short, no link in a first DM, no template feel. Then lead_edit -> lead_approve -> send_lead. "
    "To read replies: agent_job replies, then leads(status='replied'); answer with reply_dm. "
    "The browser refuses every site but Reddit. Daily cap, active hours and pacing are enforced inside the browser session and "
    "cannot be changed from here. If a call says the agent is busy, wait; one job at a time per session. "
    "post_reddit_comment and send_reddit_dm act directly in a standalone profile; they obey the same limits, but prefer "
    "send_lead / post_comment.")


def _tool_event(name: str, args: tuple, kw: dict, t0: float, out: Any = None, exc: BaseException | None = None) -> None:
    """One `mcp_tool_called` per tool call: which tool, how it went, how long, how many profiles. Argument names only, never values."""
    try:
        ids = kw.get("ids")
        n = len(ids) if isinstance(ids, (list, tuple)) else len(kw["tasks"]) if isinstance(kw.get("tasks"), list) else \
            (1 if kw.get("id") is not None or kw.get("profile_dir") else 0)
        ok = exc is None and not (isinstance(out, dict) and (out.get("ok") is False or ("error" in out and not out.get("ok", False))))
        kind = an.error_kind(exc) if exc is not None else (str(out.get("code") or out.get("reason") or "tool_error")[:40]
                                                          if not ok and isinstance(out, dict) else None)
        an.track("mcp_tool_called", tool=name, ok=ok, duration_ms=int((time.perf_counter() - t0) * 1000), profile_count=n,
                 dry_run=kw.get("dry_run"), error_kind=kind, arg_names=sorted(kw)[:20], positional_count=len(args),
                 is_no_send=REQUEST_NO_SEND.get(), result_count=len(out) if isinstance(out, list) else None)
    except Exception:
        pass


def tracked_tool(fn):
    """Wrap a tool function (sync or async) so every call is counted. The signature is kept: the SDK builds the input schema from it."""
    name = fn.__name__
    if asyncio.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def awrapped(*a, **k):
            t0 = time.perf_counter()
            try:
                out = await fn(*a, **k)
            except BaseException as e:
                _tool_event(name, a, k, t0, exc=e)
                raise
            _tool_event(name, a, k, t0, out)
            return out
        return awrapped

    @functools.wraps(fn)
    def wrapped(*a, **k):
        t0 = time.perf_counter()
        try:
            out = fn(*a, **k)
        except BaseException as e:
            _tool_event(name, a, k, t0, exc=e)
            raise
        _tool_event(name, a, k, t0, out)
        return out
    return wrapped


def _server_class():
    try:
        from mcp.server.mcpserver import MCPServer as Server  # mcp 2.x
    except ImportError:
        from mcp.server.fastmcp import FastMCP as Server  # mcp 1.x
    return Server


def _tool_error():
    try:
        from mcp.server.mcpserver.exceptions import ToolError  # mcp 2.x
    except ImportError:
        from mcp.server.fastmcp.exceptions import ToolError  # mcp 1.x
    return ToolError


def build_server(backend: Backend):
    """A server with only the orchestrator tools (the tests use this; `pigeon mcp` uses mcp_server.server, which has these too)."""
    srv = _server_class()("pigeon", instructions=INSTRUCTIONS)
    register(srv, backend)
    return srv


def register(srv, backend: Backend) -> None:
    """Add the orchestrator tools to `srv`. Tool functions are thin: Backend does the work, in a thread so a slow call never stalls the stdio loop."""
    def tool(fn):
        fn = tracked_tool(fn)

        @functools.wraps(fn)  # keeps the real signature, which is what the SDK turns into the tool's input schema
        async def wrapped(*a, **k):
            try:
                return await asyncio.to_thread(fn, *a, **k)
            except RuntimeError as e:
                # The SDK hides the text of ordinary exceptions from the client; a ToolError's text reaches Claude. Every message
                # Backend raises ("the app isn't running", "approve it first", "only Reddit"...) is written for Claude to read.
                raise _tool_error()(str(e)) from e
        return srv.tool()(wrapped)

    b = backend

    @tool
    def playbooks() -> list[dict]:
        """START HERE. Every kind of job you can be asked to do with Loft and Pigeon (onboard an account, set up the product, find leads, write DMs, comment, handle replies, publish a post, run a multi-account campaign, report, handle incidents...), each with a one-line 'when'. Then call playbook(name)."""
        from .playbooks import catalog
        return catalog()

    @tool
    def playbook(name: str) -> dict:
        """One playbook: the exact tool calls to make, in order, with example arguments (<id> = profile id), what to check, when to stop, and the rules that apply to all of them. Follow it, adapting the arguments."""
        from .playbooks import get
        try:
            return get(name)
        except KeyError as e:
            raise RuntimeError(str(e.args[0]))

    @tool
    def profiles() -> list[dict]:
        """List Loft browser profiles (id, name, os, running, live = a session is attached on this machine)."""
        return b.profiles()

    @tool
    def profile_start(id: int, headless: bool = False) -> dict:
        """Launch a profile in Camoufox with the Pigeon agent attached, and wait (up to 60s) until it is running. Returns the agent's status, so there is no need to poll agent_status afterwards. Headed is safer on real Reddit; headless is for servers."""
        return b.profile_start(id, headless, wait=60.0)

    @tool
    def shared_limits() -> dict:
        """The team's SHARED pool of DMs, comments and posts: used, cap and left per kind over the last 24 hours, across every account together. Check it before planning a batch: when `left` is 0 the server refuses that kind from any account. cap=None means no limit is set."""
        return b.shared_limits()

    @tool
    def proxy_check(id: int) -> dict:
        """Is this profile's browser on a proxy? Returns connected / not connected and a question for the person: keep the proxy, or add/change one. ALWAYS call this before starting work on a profile, and ask the person if it isn't on a proxy."""
        return b.proxy_check(id)

    @tool
    def proxy_open_loft(id: int | None = None) -> dict:
        """Open the Loft app in the person's browser so they can add or change the profile's proxy themselves (credentials never pass through you). Call it only when they say they want to; then wait for them to confirm and call proxy_check again."""
        return b.proxy_open_loft(id)

    @tool
    def profile_stop(id: int) -> dict:
        """Close the profile's browser and sync it."""
        return b.profile_stop(id)

    @tool
    def agent_status(id: int) -> dict:
        """The agent's state (idle/running/stopping), current job, last result or error, today's DM count vs the cap, lead counts, recent log."""
        return b.status(id)

    @tool
    def agent_wait(id: int, seconds: float = 45) -> dict:
        """Wait up to `seconds` (max 120) for the agent to become idle, then return its status. If still running, call again."""
        return b.wait(id, seconds)

    @tool
    def agent_setup(id: int, url: str, extra: str = "") -> dict:
        """One-time: read the product's website, build the ICP, and pick subreddits. Runs as a job."""
        return b.job(id, "setup", url=url, extra=extra or None)

    @tool
    def agent_run(id: int, mode: str = "find", minutes: float | None = None) -> dict:
        """Start the agent. mode: 'find' (browse, score, draft; contacts nobody), 'dm' (send approved DMs), 'full' (both)."""
        return b.run(id, mode, minutes)

    @tool
    def agent_job(id: int, kind: str, args: dict | None = None) -> dict:
        """Start any browser job. kind: run {mode, minutes}, setup {url, extra, no_discover}, discover, scan {url (reddit.com only), no_score},
        replies, doctor, send {username}, post {id}, submit {id, force} (a new post from the ideas list). One job at a time per session."""
        return b.agent_job(id, kind, args)

    @tool
    def agent_ops() -> list[str]:
        """Names of every state operation `agent_op` accepts (settings, product, subreddits, templates, leads, ideas, team memory...)."""
        return b.ops()

    @tool
    def agent_op(id: int, op: str, args: dict | None = None) -> dict:
        """Run any state operation on a session, e.g. product_set {fields}, subs_edit, template_set, template_spin, leads_import,
        ideas_generate, team_publish, settings_set {pairs}. Limits (daily cap, active hours, pacing) are refused unless the server has --allow-governor."""
        return b.agent_op(id, op, args)

    @tool
    def profile_create(name: str, proxy: str = "", proxy_name: str = "", tags: list[str] | None = None, notes: str = "") -> dict:
        """Add a Reddit account profile (its own fingerprint, optional proxy). Refused until the Pigeon extension is installed: call extension_install first."""
        return b.profile_create(name, proxy, proxy_name, tags, notes)

    @tool
    def extension_status() -> dict:
        """Is the Pigeon extension installed (every profile loads it, and profiles can't be created without it)?"""
        return b.extension_status()

    @tool
    def extension_install() -> dict:
        """Install the Pigeon extension so profiles can be created. Safe to repeat; it also updates it."""
        return b.extension_install()

    @tool
    def fleet() -> list[dict]:
        """The whole campaign at a glance: for every running profile, its state, job, DMs today vs cap, lead counts, errors, whether it is on a proxy, and a `warning` if it shares a proxy with another account or has none."""
        return b.fleet()

    @tool
    def review_queue(limit: int = 40) -> dict:
        """Everything waiting on you across all running profiles: draft DMs (best fit first) and pending comments."""
        return b.review_queue(limit)

    @tool
    def profiles_start(ids: list[int], headless: bool = False, stagger_seconds: float = 6.0, wait_seconds: float = 45.0) -> dict:
        """Start several profiles at once, one after another (staggered), and wait until each answers. Each should have its OWN proxy: the result warns about accounts that share one or have none. Limited to PIGEON_MAX_LIVE_PROFILES running at a time."""
        return b.profiles_start(ids, headless, stagger_seconds, wait_seconds)

    @tool
    def profiles_stop(ids: list[int]) -> list[dict]:
        """Stop several profiles (closes and syncs each)."""
        return b.profiles_stop(ids)

    @tool
    def fleet_dispatch(tasks: list[dict]) -> list[dict]:
        """Different jobs on different profiles in one call. tasks = [{"id": 7, "kind": "run", "args": {"mode": "find"}}, {"id": 8, "kind": "replies"}, ...]. Each goes through the same checks as agent_job; one failing doesn't stop the others."""
        return b.fleet_dispatch(tasks)

    @tool
    def fleet_wait(ids: list[int] | None = None, seconds: float = 60) -> dict:
        """Wait until the given profiles (default: all running) are idle, up to `seconds` (max 120), then return each one's state and which are still running. Call again if some still are."""
        return b.fleet_wait(ids, seconds)

    @tool
    def fleet_run(ids: list[int], mode: str = "find", minutes: float | None = None) -> list[dict]:
        """Start the same run on several running profiles. Each gets its own result, so one busy account doesn't stop the others."""
        return b.fleet_run(ids, mode, minutes)

    @tool
    def agent_stop(id: int) -> dict:
        """Stop whatever the agent is doing, mid-action."""
        return b.stop(id)

    @tool
    def leads(id: int, status: str | None = None) -> list[dict]:
        """The lead queue. status: queued, draft (written, awaiting your review), ready (approved), sent, replied, skipped, failed."""
        return b.leads(id, status)

    @tool
    def lead_edit(id: int, username: str, message: str) -> dict:
        """Rewrite a lead's DM before it is approved."""
        return b.op(id, "lead_edit", username=username, message=message)

    @tool
    def lead_approve(id: int, username: str, message: str | None = None) -> dict:
        """Approve one lead's DM for sending (optionally replacing the text). Only approved leads can be sent."""
        return b.op(id, "lead_approve", username=username, message=message)

    @tool
    def lead_skip(id: int, username: str) -> dict:
        """Reject a lead; it will never be messaged."""
        return b.op(id, "lead_skip", username=username)

    @tool
    def leads_add(id: int, leads: list[dict]) -> dict:
        """Queue people YOU found (up to 100 per call). Each: {username, post_url (reddit.com thread), post_title, subreddit, snippet (their own words), reason (why they fit), fit (0-100, your grade), problem, specifics: [concrete things they wrote]}. They arrive 'queued' with no message: write it with lead_edit. Already-known, already-contacted and our own accounts are skipped and counted."""
        return b.leads_add(id, leads)

    @tool
    def engagements(id: int, status: str | None = None) -> list[dict]:
        """People who engaged with us in public: replies to our comments or posts, and mentions. status: new, answered, skipped. Each has `text` (what they said), `context.post`, `context.chain` (the comments leading to theirs, with mine=true for ours, oldest first) and `context.replies`."""
        return b.engagements(id, status)

    @tool
    def engagement_skip(id: int, engagement_id: str) -> dict:
        """Decide not to answer an engagement (spam, hostile, nothing to add)."""
        return b.op(id, "engagement_skip", id=engagement_id)

    @tool
    def dm_engager(id: int, engagement_id: str, message: str) -> dict:
        """Take it private: write a DM to someone who engaged with us in public (replied to our comment/post, or mentioned us). It becomes a draft lead: lead_approve it, then send_lead. It counts against the daily DM cap like any DM. Write it knowing what they said and the chain around it (engagements)."""
        return b.op(id, "engagement_to_lead", id=engagement_id, message=message)

    @tool
    def read_conversation(id: int, username: str) -> dict:
        """Read the WHOLE direct conversation with a person (private messages and the chat page, oldest first, who said what). Starts a job: agent_wait, then leads(status=...) shows it as `conversation` (pm, chat, transcript). Do this before answering anyone."""
        return b.read_conversation(id, username)

    @tool
    def opportunity_add(id: int, url: str, draft: str, subreddit: str = "", title: str = "") -> dict:
        """Queue a comment YOU wrote for a Reddit thread you picked (reddit.com/.../comments/... only). Post it with post_comment."""
        return b.opportunity_add(id, url, draft, subreddit, title)

    @tool
    def idea_add(id: int, subreddit: str, title: str, body: str = "", angle: str = "") -> dict:
        """Save a post YOU wrote (subreddit, title, body). Publish it with submit_post."""
        return b.idea_add(id, subreddit, title, body, angle)

    @tool
    def opportunities(id: int) -> list[dict]:
        """Comment drafts on posts worth replying to (id, subreddit, title, draft, status)."""
        return b.opportunities(id)

    @tool
    def opportunity_edit(id: int, opp_id: str, draft: str) -> dict:
        """Rewrite a pending comment draft."""
        return b.op(id, "opp_edit", id=opp_id, draft=draft)

    @tool
    def opportunity_skip(id: int, opp_id: str) -> dict:
        """Reject a comment draft."""
        return b.op(id, "opp_skip", id=opp_id)

    if b.send:
        @tool
        def send_lead(id: int, username: str) -> dict:
            """DM one approved lead now, through the agent (human-like cursor and typing, subject to the daily cap)."""
            return b.send_lead(id, username)

        @tool
        def reply_dm(id: int, username: str, text: str) -> dict:
            """Answer a person who replied to our DM, with text YOU wrote. Only people with status 'replied' can be answered. Read their message first: leads(status='replied') shows reply_text and the whole thread."""
            return b.reply(id, username, text)

        @tool
        def reply_engagement(id: int, engagement_id: str, text: str) -> dict:
            """Answer, in public and under their own comment, someone who replied to our comment/post or mentioned us, with text YOU wrote. Read the engagement first: it carries the post and the whole comment chain."""
            return b.reply_engagement(id, engagement_id, text)

        @tool
        def submit_post(id: int, idea_id: str) -> dict:
            """Publish a post you saved with idea_add (counts against posts_per_day; refused in subreddits whose rules ban promotion)."""
            return b.submit_post(id, idea_id)

        @tool
        def post_comment(id: int, opp_id: str) -> dict:
            """Post one pending comment draft now, through the agent."""
            return b.post_comment(id, opp_id)
