"""Desktop app: local web UI + local automation API, bound to 127.0.0.1 only.

* /api/*  - the UI's own API (needs the X-Pigeon header, which other websites can't send).
* /v1/*   - automation API for scripts (needs the API key from `pigeon apikey`).

Each launched profile runs as its own `pigeon run` subprocess so a browser crash never
takes the app down. Stopping sends SIGINT, which closes the browser and syncs.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from .cli import BadInput, parse_proxy, proxy_url
from . import control
from .client import Client, PigeonError, load_config, save_config

UI = Path(__file__).with_name("ui.html")
WEB = Path(__file__).with_name("web_ui")  # the Next.js app (a static export): `npm run build` in web/ copies it here


def api_key() -> str:
    cfg = load_config()
    if not cfg.get("api_key"):
        cfg["api_key"] = "pigeon_" + secrets.token_urlsafe(24)
        save_config(cfg)
    return cfg["api_key"]


def self_cmd(*args: str) -> list[str]:
    """Command that runs this program's CLI, for both source installs and frozen desktop builds."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args]
    return [sys.executable, "-m", "pigeon.cli", *args]


def browser_installed() -> bool:
    try:
        from camoufox.pkgman import installed_verstr
        installed_verstr()
        return True
    except Exception:
        return False


class Jobs:
    """Local subprocesses: profile runs and the one-off browser download."""

    def __init__(self):
        self.procs: dict[str, subprocess.Popen] = {}
        self.logs: dict[str, deque] = {}

    def start(self, key: str, args: list[str]) -> None:
        if key in self.procs and self.procs[key].poll() is None:
            raise HTTPException(409, "already running on this machine")
        if key.startswith("run-"):  # a browser: the plan's allowance counts the ones running now
            from . import allowance
            running = sum(1 for k, q in self.procs.items() if k.startswith("run-") and k != key and q.poll() is None)
            if (why := allowance.refusal("running", running)):
                raise HTTPException(403, why)
        p = subprocess.Popen(self_cmd(*args), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                             start_new_session=True)  # own process group: our SIGINT reaches only it
        self.procs[key] = p
        log = self.logs[key] = deque(maxlen=50)

        def pump():
            for line in p.stdout:
                if "LeakWarning" not in line and "i_know_what_im_doing" not in line:
                    log.append(line.rstrip())
            log.append(f"exited ({p.wait()})")

        threading.Thread(target=pump, daemon=True).start()

    def stop(self, key: str) -> None:
        p = self.procs.get(key)
        if not p or p.poll() is not None:
            raise HTTPException(404, "not running on this machine")
        if key.startswith("run-"):
            from .engine import request_stop
            request_stop(int(key[4:]))  # run loop sees it, closes the browser, syncs, exits
        else:
            p.send_signal(signal.SIGTERM)

    def alive(self, key: str) -> bool:
        p = self.procs.get(key)
        return bool(p and p.poll() is None)

    def state(self) -> dict:
        return {k: {"alive": p.poll() is None, "log": list(self.logs.get(k, []))[-6:]} for k, p in self.procs.items()}


class LoginIn(BaseModel):
    server: str
    email: str
    password: str
    signup: bool = False
    name: str = ""
    invite: Optional[str] = None
    ca: Optional[str] = None


class NewProfile(BaseModel):
    name: str
    os: Optional[str] = None  # default: this machine's OS
    proxy: str = ""
    start_url: str = ""
    notes: str = ""
    tags: list[str] = []
    canvas: Optional[str] = None  # default: real on this machine's OS, else noise
    proxy_name: str = ""


class BulkIn(BaseModel):
    count: int
    name: str = "Profile {n}"
    os: Optional[str] = None
    proxies: list[str] = []
    tags: list[str] = []
    start_url: str = ""
    canvas: Optional[str] = None


class EditProfile(BaseModel):
    name: Optional[str] = None
    proxy: Optional[str] = None  # "" clears
    proxy_name: Optional[str] = None  # a label for the proxy, so lists never need to show its address
    start_url: Optional[str] = None
    notes: Optional[str] = None
    canvas: Optional[str] = None
    tags: Optional[list[str]] = None  # None leaves them as they are


class TemplateIn(BaseModel):
    name: str
    os: str = "windows"
    proxy: str = ""
    start_url: str = ""
    tags: list[str] = []
    canvas: str = "noise"


def reddit_signed_in(data_dir: Path) -> Optional[bool]:
    """Is this account's browser signed in to Reddit? Read straight from its saved Firefox cookie store, without opening a browser.
    True/False, or None when this computer has no copy of the account's browser data (or it can't be read).
    Only `reddit_session` counts: Reddit also sets token_v2/loid for logged-out visitors."""
    import sqlite3
    import time
    db = Path(data_dir) / "cookies.sqlite"
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)  # immutable: readable even while the browser holds a lock
        try:
            row = con.execute(
                "SELECT 1 FROM moz_cookies WHERE (host = 'reddit.com' OR host LIKE '%.reddit.com') AND name = 'reddit_session' "
                "AND (CASE WHEN expiry > 100000000000 THEN expiry / 1000 ELSE expiry END) > ? LIMIT 1", (time.time(),)).fetchone()
        finally:
            con.close()
        return row is not None
    except sqlite3.Error:
        return None


def make_app() -> FastAPI:
    app = FastAPI()
    jobs = Jobs()

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = (request.headers.get("host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            return JSONResponse({"detail": "bad host"}, 403)
        path = request.url.path
        if path.startswith("/ext/"):  # the Pigeon extension, from inside a Loft browser: its own narrow key, extension pages only
            return await ext_gate(request, call_next)
        if path.startswith("/api/") and request.headers.get("x-pigeon") != "1" and request.headers.get("x-loft") != "1":  # x-loft: the old name
            return JSONResponse({"detail": "missing X-Pigeon header"}, 403)
        if path.startswith("/v1/"):
            k = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ")
            if not k or not secrets.compare_digest(k, api_key()):
                return JSONResponse({"detail": "bad API key (see `pigeon apikey`)"}, 401)
        try:
            return await call_next(request)
        except PigeonError as e:
            return JSONResponse({"detail": e.detail}, e.status)
        except BadInput as e:
            return JSONResponse({"detail": str(e)}, 400)

    seen_builds: dict[str, float] = {}

    def ext_cors(origin: str) -> dict:
        return {"Access-Control-Allow-Origin": origin, "Access-Control-Allow-Methods": "GET, POST",
                "Access-Control-Allow-Headers": "Content-Type, X-Pigeon-Ext, X-Pigeon-Build", "Vary": "Origin"}

    async def ext_gate(request: Request, call_next):
        """/ext/* is for the extension's own pages (moz-extension:// or chrome-extension://) holding its key. A web page has neither."""
        from . import extension
        origin = request.headers.get("origin") or ""
        if origin and not origin.startswith(("moz-extension://", "chrome-extension://")):
            return JSONResponse({"detail": "not allowed"}, 403)
        cors = ext_cors(origin) if origin else {}
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=cors)
        k = request.headers.get("x-pigeon-ext") or ""
        if not k or not secrets.compare_digest(k, extension.ext_token()):
            return JSONResponse({"detail": "bad extension key: reinstall the Pigeon extension from Loft"}, 401, headers=cors)
        build = (request.headers.get("x-pigeon-build") or "")[:80]
        if build:  # which builds are running in open browsers (shown in the extension status, so an update can be seen landing)
            seen_builds[build] = time.time()
        try:
            r = await call_next(request)
        except PigeonError as e:
            r = JSONResponse({"detail": e.detail}, e.status)
        for h, v in cors.items():
            r.headers[h] = v
        return r

    def client() -> Client:
        c = Client(persist=True)
        if not c.token:
            raise HTTPException(401, "not signed in")
        return c

    def team(c: Client) -> int:
        cfg = load_config()
        ids = [t["id"] for t in c.me()["teams"]]
        if cfg.get("team") not in ids:
            if not ids:
                raise HTTPException(400, "no team")
            cfg["team"] = ids[0]
            save_config(cfg)
        return cfg["team"]

    def set_team(tid: int) -> None:
        cfg = load_config()
        cfg["team"] = tid
        save_config(cfg)

    def reddit_start(url: str | None) -> str:
        from .reddit_only import check_start_url
        try:
            return check_start_url(url)
        except ValueError as e:
            raise BadInput(str(e))

    def new_profile(c: Client, tid: int, body: NewProfile) -> dict:
        from . import extension
        from .engine import default_canvas, host_os, new_fingerprint
        extension.require()  # a profile can't be created before the Pigeon extension is installed
        from . import allowance
        if (why := allowance.refusal("profile", len(c.profiles(tid)))):
            raise HTTPException(403, why)
        body.start_url = reddit_start(body.start_url)
        os_name = body.os or host_os()
        proxy = parse_proxy(body.proxy or None)
        if proxy and body.proxy_name.strip():
            proxy["name"] = body.proxy_name.strip()[:60]  # kept inside the encrypted proxy; the launcher only passes server/user/password
        return c.create_profile(tid, name=body.name, os=os_name, proxy=proxy,
                                start_url=body.start_url, notes=body.notes, tags=body.tags,
                                canvas=body.canvas or default_canvas(os_name), fingerprint=new_fingerprint(os_name))

    def bulk(c: Client, tid: int, body: BulkIn) -> list:
        from . import extension
        from .engine import bulk_create
        extension.require()
        from . import allowance
        if (why := allowance.refusal("profile", len(c.profiles(tid)), max(1, body.count))):
            raise HTTPException(403, why)
        body.start_url = reddit_start(body.start_url)
        proxies = [parse_proxy(p) for p in body.proxies if p.strip()] or None
        from .engine import default_canvas, host_os
        os_name = body.os or host_os()
        return bulk_create(c, tid, body.count, name=body.name, os_name=os_name, proxies=proxies, tags=body.tags,
                           start_url=body.start_url, canvas=body.canvas or default_canvas(os_name))

    def patch(c: Client, pid: int, body: EditProfile) -> dict:
        if body.start_url is not None:
            body.start_url = reddit_start(body.start_url)
        f: dict[str, Any] = {k: v for k, v in dict(name=body.name, start_url=body.start_url, notes=body.notes,
                                                   canvas=body.canvas).items() if v is not None}
        if body.tags is not None:
            f["tags"] = list(dict.fromkeys(t.strip() for t in body.tags if t.strip()))
        label = body.proxy_name.strip()[:60] if body.proxy_name is not None else None
        if body.proxy is not None:
            if body.proxy.strip():
                f["proxy"] = parse_proxy(body.proxy)
                if label is None:  # a new address keeps the old label unless one is given
                    label = ((c.profile(pid).get("proxy") or {}).get("name") or "")
                if label:
                    f["proxy"]["name"] = label
            else:
                f["clear_proxy"] = True
        elif label is not None:  # renaming the proxy only: keep its address
            cur = dict(c.profile(pid).get("proxy") or {})
            if cur:
                if label:
                    cur["name"] = label
                else:
                    cur.pop("name", None)
                f["proxy"] = cur
        return c.patch_profile(pid, **f)

    reddit_users: dict[int, tuple[float, dict]] = {}  # team -> (when fetched, {profile id: Reddit username the agent registered})

    def registered_users(c: Client, tid: int) -> dict:
        import time
        hit = reddit_users.get(tid)
        if hit and time.time() - hit[0] < 30:  # the page polls every 3s; this changes rarely
            return hit[1]
        try:
            m = {a["profile_id"]: a["username"] for a in c.pigeon_accounts(tid) if a.get("profile_id")}
        except PigeonError:
            m = hit[1] if hit else {}
        reddit_users[tid] = (time.time(), m)
        return m

    def with_local(ps: list, users: Optional[dict] = None) -> list:
        from . import engine
        for p in ps:
            p["running_here"] = jobs.alive(f"run-{p['id']}")
            p["live"] = control.is_live(p["id"], engine.PROFILES)
            p["reddit"] = {"signed_in": reddit_signed_in(engine.PROFILES / str(p["id"]) / "data"), "user": (users or {}).get(p["id"])}
        return ps

    def home_ip_ok(pid: int) -> bool:
        """True when the person chose to run this one account from this machine's own IP (settings.home_ip in its pigeon.json)."""
        try:
            from .agent import runner
            data = json.loads(Path(runner.state_path(pid)).read_text())
        except (OSError, ValueError):
            return False
        return (data.get("settings") or {}).get("home_ip") is True

    def ensure_home_ip_free(pid: int, c: Client) -> None:
        """A home-IP account may run only while no other browser is on the home IP, so two accounts never share it at once."""
        for o in with_local(c.profiles(team(c))):
            if o["id"] != pid and not o.get("proxy") and (o.get("live") or o.get("running_here")):
                raise HTTPException(409, f"Profile {pid} runs on this machine's IP, and so does running profile {o['id']} "
                                         f"({o.get('name', o['id'])}). Close that one first.")

    def ensure_unique_proxy(pid: int, c: Client, *, require_proxy: bool = False, unique_ip: bool = False) -> None:
        """Refuse to start a profile if it lacks a proxy (when required) or collides with another running browser's proxy/exit IP."""
        strict = unique_ip or os.environ.get("PIGEON_UNIQUE_IP") == "1"
        need_px = require_proxy or strict or os.environ.get("PIGEON_REQUIRE_PROXY") == "1"
        if not need_px and not strict:
            return
        from . import engine
        import hashlib
        target = c.profile(pid)
        px = target.get("proxy")
        if not px:
            raise HTTPException(409, f"Profile {pid} ({target.get('name', pid)}) has no proxy configured. Every Camoufox instance requires a residential proxy.")
        if not strict:
            return
        target_pid_hash = engine.proxy_session_key(px, pid)
        others = [p for p in with_local(c.profiles(team(c))) if p["id"] != pid and (p.get("live") or p.get("running_here"))]
        if not others:
            return
        other_nets: list[tuple[dict, dict]] = []
        for o in others:
            net: dict = {}
            if control.is_live(o["id"], engine.PROFILES):
                try:
                    net = control.request(o["id"], "GET", "/pigeon/status", home=engine.PROFILES, timeout=2.5).get("network") or {}
                except Exception:
                    net = {}
            if not net.get("proxy_id") and o.get("proxy"):
                net = {**net, "proxy_id": engine.proxy_session_key(o["proxy"], o["id"])}
            if net.get("proxy_id") and net["proxy_id"] == target_pid_hash:
                raise HTTPException(409, f"Profile {pid} shares a proxy session with running profile {o['id']} ({o.get('name', o['id'])}). "
                                         "Each Camoufox instance must have a unique residential IP (use {pid} in the proxy username for a sticky gateway).")
            other_nets.append((o, net))
        if any(net.get("exit_ip_id") for _, net in other_nets):
            exp = engine.expand_proxy_placeholders(dict(px), pid)
            chk = engine.check_proxy(exp, timeout=10, samples=1)
            if not chk.get("ok"):
                raise HTTPException(502, f"Proxy check failed for profile {pid}: {chk.get('error', 'unreachable')}")
            target_ip_id = hashlib.sha256(chk["ip"].encode()).hexdigest()[:12]
            for o, net in other_nets:
                if net.get("exit_ip_id") == target_ip_id:
                    raise HTTPException(409, f"Profile {pid} resolved to the same residential exit IP already used by running profile "
                                             f"{o['id']} ({o.get('name', o['id'])}). Each Camoufox instance requires a unique exit IP.")

    # ------------------------------------------------------------ cadence: each account's daily session, started on time
    def cadence_accounts() -> list[int]:
        from . import engine
        from .agent.state import STATE_NAME
        out = []
        for f in engine.PROFILES.glob(f"*/data/{STATE_NAME}"):
            try:
                if (json.loads(f.read_text()).get("campaign") or {}).get("cadence"):
                    out.append(int(f.parent.parent.name))
            except (ValueError, OSError):
                continue
        return out

    def cadence_launch(pid: int) -> None:
        if not browser_installed():
            raise PigeonError(400, "the browser isn't installed yet")
        # No proxy, no browser: Reddit never runs from this machine's IP, unless the person chose that for this one account
        # (settings.home_ip, set by hand). Even then it must not share the home IP with another running browser.
        if home_ip_ok(pid) and not client().profile(pid).get("proxy"):
            ensure_home_ip_free(pid, client())
        else:
            ensure_unique_proxy(pid, client(), require_proxy=True)
        jobs.start(f"run-{pid}", ["run", str(pid)])

    def cadence_verify(pid: int) -> str | None:
        """Why this account's browser must not run Reddit, or None when it is on the profile's own proxy with a measured exit IP.
        The browser reports the proxy it was launched with (its session status) and the exit IP it measured at launch."""
        from . import engine
        px = (client().profile(pid) or {}).get("proxy")
        if not px and home_ip_ok(pid):  # the person chose this machine's IP for this one account (cadence_launch allowed it)
            control.request(pid, "GET", "/pigeon/status", timeout=10)  # it answers: the session is up
            return None
        if not px:
            return "the profile has no proxy"
        net = (control.request(pid, "GET", "/pigeon/status", timeout=10) or {}).get("network") or {}
        if not net.get("proxied") or net.get("proxy_id") != engine.proxy_session_key(px, pid):
            return "the browser isn't on this profile's proxy"
        if not net.get("exit_ip_id"):
            return "the browser's proxy has no verified exit IP"
        return None

    def cadence_job(pid: int) -> None:
        control.request(pid, "POST", "/pigeon/op", {"op": "settings_set", "args": {"pairs": {"writer": "claude"}}}, timeout=20)
        control.request(pid, "POST", "/pigeon/job", {"kind": "campaign", "args": {}}, timeout=20)

    def cadence_share(pid: int, date: str, share: float) -> None:
        control.request(pid, "POST", "/pigeon/op", {"op": "campaign_set", "args": {"phase_share": {"date": date, "share": share}}},
                        timeout=20)

    def cadence_peek(pid: int):
        from .agent.rotate import peek_state
        return peek_state(client(), pid)

    # ------------------------------------------------------------ NestCRM calendar: published items, sent by each account's own browser
    def calendar_verify(pid: int) -> str | None:
        """Like cadence_verify, but an account chosen to run from this machine's IP (settings.home_ip) needs no proxy."""
        if home_ip_ok(pid) and not (client().profile(pid) or {}).get("proxy"):
            control.request(pid, "GET", "/pigeon/status", timeout=10)  # it answers: the session is up
            return None
        return cadence_verify(pid)

    def calendar_job(pid: int, items: list) -> None:
        control.request(pid, "POST", "/pigeon/job", {"kind": "calendar", "args": {"items": items}}, timeout=20)

    _accounts_cache: dict = {}

    def calendar_account_pid(username: str) -> int | None:
        """The profile signed in as this Reddit account (the team's Pigeon accounts), read at most every 5 minutes."""
        if time.time() - _accounts_cache.get("at", 0) > 300:
            c = client()
            _accounts_cache.update(at=time.time(), map={(a.get("username") or "").lower(): a["profile_id"]
                                                        for a in c.pigeon_accounts(team(c))})
        return _accounts_cache["map"].get(username.lower().removeprefix("u/"))

    def make_calendar():
        from . import calendar as _calendar
        cfg = _calendar.config()
        if not cfg["token"]:
            print("calendar: no NestCRM token (NESTCRM_TOKEN or config.json nestcrm.token); the calendar is off")
            return None
        cal = _calendar.Calendar(path=_engine.HOME / "calendar-queue.json", fetch=_calendar.http_fetch(cfg),
                                 report=_calendar.http_report(cfg), account_pid=calendar_account_pid,
                                 country=lambda pid: _calendar.country_from_proxy((client().profile(pid) or {}).get("proxy")))
        cal.recover()
        return cal

    def open_pids() -> set[int]:
        from . import engine
        return {int(d.name) for d in engine.PROFILES.iterdir() if d.name.isdigit() and control.is_live(int(d.name))} \
            if engine.PROFILES.exists() else set()

    from . import autostart, engine as _engine
    app.state.autostart = autostart.AutoStart(
        accounts=cadence_accounts, peek=cadence_peek, is_open=control.is_live, launch=cadence_launch, start_job=cadence_job,
        set_share=cadence_share, verify=cadence_verify, open_pids=open_pids, calendar=make_calendar(),
        calendar_job=calendar_job, calendar_verify=calendar_verify,
        status=lambda pid: control.request(pid, "GET", "/pigeon/status", timeout=10), close=lambda pid: jobs.stop(f"run-{pid}"),
        alive=lambda pid: jobs.alive(f"run-{pid}"), ledger=_engine.HOME / "cadence-runs.json")

    # ------------------------------------------------------------ UI
    @app.get("/", response_class=HTMLResponse)
    def index():
        page = WEB / "index.html"  # the new UI when it has been built; the classic page otherwise
        return (page if page.exists() else UI).read_text(encoding="utf-8")

    @app.get("/legacy", response_class=HTMLResponse)
    @app.get("/legacy/", response_class=HTMLResponse)
    def legacy():
        return UI.read_text(encoding="utf-8")

    @app.get("/api/state")
    def state():
        cfg = load_config()
        from .engine import host_os
        live = jobs.state()
        for k, v in live.items():  # a running profile has a control channel: show its Pigeon agent's status
            v["pigeon"] = None
            if k.startswith("run-") and v["alive"]:
                try:
                    v["pigeon"] = control.request(int(k[4:]), "GET", "/pigeon/status", timeout=1)
                except PigeonError:
                    pass  # still starting up, or already closing
        base = {"server": cfg.get("server"), "browser": browser_installed(), "jobs": live, "host_os": host_os()}
        if not cfg.get("token"):
            return {**base, "signed_in": False}
        c = Client(persist=True)
        try:
            me = c.me()
        except PigeonError as e:
            if e.status == 401:
                return {**base, "signed_in": False}
            raise
        out: dict[str, Any] = {**base, "signed_in": True, "server": c.server, "me": me, "device": c.device}
        if me["teams"]:
            tid = team(c)
            out.update(team=tid, role=next(t["role"] for t in me["teams"] if t["id"] == tid),
                       has_key=tid in c.keys or _try_key(c, tid))
            if out["has_key"]:
                out.update(profiles=with_local(c.profiles(tid), registered_users(c, tid)), members=c.members(tid),
                           templates=c.templates(tid), runners=[{"id": r["id"], "name": r["name"], "url": r["url"]}
                                                                for r in c.runners(tid)])
        return out

    def probe_server(server: Optional[str], ca: Optional[str] = None) -> dict:
        """Is `server` (or the saved one) a reachable Pigeon server, and does it have accounts yet? Raises HTTPException with a
        sentence a person can act on: never a stack trace, never someone else's HTML page."""
        import re

        import httpx
        cfg = load_config()
        url = ((server or "").strip() or cfg.get("server") or "http://127.0.0.1:4400").rstrip("/")
        if not re.match(r"^https?://[^\s/:]+(:\d+)?(/\S*)?$", url):
            raise HTTPException(400, "That isn't a valid server address. It should look like https://pigeon.yourcompany.com.")
        verify: Any = ca or cfg.get("ca") or True
        unreachable = "Couldn't reach that server. Check the address and that the server is running."
        not_pigeon = "That address doesn't look like a Pigeon server. Check it with whoever runs your team's server."
        try:
            r = httpx.get(url + "/auth/status", timeout=8, verify=verify)
            if r.status_code == 404:  # an older Pigeon server without /auth/status
                h = httpx.get(url + "/health", timeout=8, verify=verify)
                if h.headers.get("content-type", "").startswith("application/json") and h.json().get("ok"):
                    return {"server": url, "accounts": None}
                raise HTTPException(502, not_pigeon)
        except httpx.HTTPError:
            raise HTTPException(502, unreachable)
        try:
            j = r.json()
        except ValueError:
            raise HTTPException(502, not_pigeon)
        if not isinstance(j, dict) or "accounts" not in j:
            raise HTTPException(502, not_pigeon)
        return {"server": url, "accounts": bool(j["accounts"])}

    @app.get("/api/auth/status")
    def auth_status(server: Optional[str] = None):
        """For the sign-in page: open on "create the first account" for a new server; explain a bad address in plain words."""
        try:
            return {"reachable": True, **probe_server(server)}
        except HTTPException as e:
            cfg = load_config()
            return {"reachable": False, "error": e.detail, "server": ((server or "").strip() or cfg.get("server") or "")}

    @app.post("/api/login")
    def login(body: LoginIn):
        ca = None
        if body.ca and body.ca.strip():
            from .client import HOME
            HOME.mkdir(parents=True, exist_ok=True)
            ca = str(HOME / "server-ca.pem")
            Path(ca).write_text(body.ca.strip() + "\n")
        probe_server(body.server, ca)  # a wrong address fails here, with a plain reason
        c = Client(server=body.server, token="", persist=True, ca=ca)
        out = c.register(body.email, body.password, body.name, body.invite or None) if body.signup \
            else c.login(body.email, body.password)
        cfg = load_config()
        cfg["team"] = out.get("team_id")
        save_config(cfg)
        return {"ok": True}

    @app.patch("/api/me")
    def set_my_name(body: dict):
        return client().set_name(str(body.get("name") or ""))

    @app.post("/api/logout")
    def logout():
        cfg = load_config()
        for k in ("token", "vault_key", "keys"):
            cfg.pop(k, None)
        save_config(cfg)
        return {"ok": True}

    @app.post("/api/teams")
    def new_team(body: dict):
        c = client()
        t = c.create_team(body["name"])
        set_team(t["id"])
        # One browser profile to start with, so first run is "sign in to Reddit", not a form. Only one: more is the user's choice.
        # Without the Pigeon extension no profile can be created yet, so the team starts empty and "Add an account" asks to install it first.
        from . import extension
        if not extension.gate_on() or extension.status()["installed"]:
            new_profile(c, t["id"], NewProfile(name="My Reddit account", start_url="https://www.reddit.com/login"))
        return t

    @app.post("/api/team/{tid}")
    def use_team(tid: int):
        set_team(tid)
        return {"ok": True}

    @app.post("/api/join")
    def join(body: dict):
        c = client()
        code = str(body.get("code") or "").strip()
        try:
            out = c.accept(code)
        except PigeonError as e:
            if e.status != 409:
                raise
            out = _adopt_key(c, code)  # already a member, but this device has no key: the code is used for its key part
        set_team(out["team_id"])
        return out

    def _adopt_key(c: Client, code: str) -> dict:
        from .client import _split_invite
        try:
            _, key = _split_invite(code)
        except Exception:
            key = None
        if not key:
            raise HTTPException(400, "That code has no key part. Paste the whole invite code.")
        tid = team(c)
        if _try_key(c, tid):
            return {"team_id": tid, "role": None}
        epoch = next(t["key_epoch"] for t in c.me()["teams"] if t["id"] == tid)
        from . import crypto
        ps = c.j("GET", f"/teams/{tid}/profiles")
        # Decrypting one of the team's accounts proves the key is this team's. A member who can see no accounts has nothing to
        # check against; a wrong key then only means their accounts still won't open, and a new code fixes it.
        if ps:
            fp = c.j("GET", f"/profiles/{ps[0]['id']}/launch").get("fingerprint")
            try:
                crypto.dec_text(key, fp, f"fp:{tid}")
            except Exception:
                raise HTTPException(400, "That code's key doesn't unlock this team's accounts. Ask for a new invite code.")
        c._store_key(tid, key, epoch)
        return {"team_id": tid, "role": None}

    @app.get("/api/extension")
    def ext_status():
        from . import extension
        return extension.status()

    @app.post("/api/extension/install")
    def ext_install(request: Request):
        from . import extension
        return extension.install(app_url=f"http://{request.headers.get('host') or '127.0.0.1:4410'}")

    # ---- the Pigeon extension's view of Loft: which profiles exist, and deleting old ones for good
    @app.get("/ext/build")
    def ext_build():
        """The extension build installed now; a running copy that started with another one reloads itself."""
        from . import extension
        return {"build": extension.installed_build()}

    @app.get("/ext/profiles")
    def ext_profiles():
        c = client()
        return [{"id": p["id"], "name": p["name"], "open": bool(p.get("running")) or control.is_live(p["id"])} for p in c.profiles(team(c))]

    # ---- the Session (as the Pigeon extension's): what Claude wrote and approved for this account, as cards to Send or Skip.
    # Send asks this profile's own agent to do it (human-like cursor and typing, daily cap, shared limits, nobody twice), the same path
    # Claude's send_lead / post_comment take: the extension never sends anything itself.
    def _agent_view(st: dict) -> dict:
        return {"state": st.get("state"), "job": st.get("job"), "last": st.get("last"), "error": st.get("error"),
                "dms_today": (st.get("daily") or {}).get("count"), "cap": st.get("cap"), "username": st.get("username")}

    def _live_or_409(pid: int) -> None:
        if not control.is_live(pid):
            raise HTTPException(409, "That profile's browser isn't open on this computer.")

    @app.get("/ext/profiles/{pid}/cards")
    def ext_cards(pid: int):
        _live_or_409(pid)
        op = lambda name, args=None: _session(pid, "POST", "/pigeon/op", {"op": name, "args": args or {}}, timeout=20)
        leads = op("leads_list", {"status": "ready"}).get("leads") or []
        opps = op("opps_list").get("opportunities") or []
        cards = [{"id": f"dm:{l['username']}", "kind": "dm", "to": l["username"], "sub": l.get("subreddit") or "",
                  "title": l.get("post_title") or "", "url": l.get("post_url") or "", "theirs": (l.get("snippet") or "")[:600],
                  "text": l.get("message") or ""} for l in leads if (l.get("message") or "").strip()]
        cards += [{"id": f"comment:{o['id']}", "kind": "comment", "to": o.get("author") or "", "sub": o.get("subreddit") or "",
                   "title": o.get("title") or "", "url": o.get("post_url") or "", "theirs": (o.get("snippet") or "")[:600],  # their words only
                   "text": o.get("draft") or ""} for o in opps if o.get("status") == "pending" and (o.get("draft") or "").strip()]
        from . import engine
        signed_in = reddit_signed_in(engine.PROFILES / str(pid) / "data")  # the profile's own cookie store: the truth Loft's account list shows
        return {"cards": cards, "agent": _agent_view(_session(pid, "GET", "/pigeon/status", timeout=10)), "reddit": {"signed_in": signed_in}}

    @app.get("/ext/profiles/{pid}/agent")
    def ext_agent(pid: int):
        _live_or_409(pid)
        return _agent_view(_session(pid, "GET", "/pigeon/status", timeout=10))

    def _card(cid: str) -> tuple[str, str]:
        kind, _, key = cid.partition(":")
        if kind not in ("dm", "comment") or not key:
            raise HTTPException(400, "unknown card")
        return kind, key

    @app.post("/ext/profiles/{pid}/cards/{cid}/send")
    def ext_send(pid: int, cid: str):
        _live_or_409(pid)
        kind, key = _card(cid)
        job = {"kind": "send", "args": {"username": key}} if kind == "dm" else {"kind": "post", "args": {"id": key}}
        return _session(pid, "POST", "/pigeon/job", job, timeout=20)

    @app.post("/ext/profiles/{pid}/cards/{cid}/skip")
    def ext_skip(pid: int, cid: str):
        _live_or_409(pid)
        kind, key = _card(cid)
        op = {"op": "lead_skip", "args": {"username": key}} if kind == "dm" else {"op": "opp_skip", "args": {"id": key}}
        return _session(pid, "POST", "/pigeon/op", op, timeout=20)

    # ---- the campaign (Start session): Pigeon runs today's part of the schedule in this window; Claude writes the words.
    @app.get("/ext/profiles/{pid}/campaign")
    def ext_campaign(pid: int):
        _live_or_409(pid)
        out = _session(pid, "POST", "/pigeon/op", {"op": "campaign_show", "args": {}}, timeout=20)
        words = out.get("to_write") or []
        return {"campaign": out.get("campaign"), "to_write": [{"kind": w["kind"], "id": w.get("id") or "", "to": w.get("to") or "",
                                                               "sub": w.get("subreddit") or ""} for w in words],
                "agent": _agent_view(_session(pid, "GET", "/pigeon/status", timeout=10))}

    @app.post("/ext/profiles/{pid}/campaign/start")
    def ext_campaign_start(pid: int):
        _live_or_409(pid)
        # Claude writes on a campaign account: the session never writes a message of its own (same switch Claude's tools flip)
        _session(pid, "POST", "/pigeon/op", {"op": "settings_set", "args": {"pairs": {"writer": "claude"}}}, timeout=20)
        return _session(pid, "POST", "/pigeon/job", {"kind": "campaign", "args": {}}, timeout=20)

    @app.post("/ext/profiles/{pid}/campaign/stop")
    def ext_campaign_stop(pid: int):
        _live_or_409(pid)
        return _session(pid, "POST", "/pigeon/stop", {}, timeout=20)

    @app.post("/ext/profiles/{pid}/delete")
    def ext_delete(pid: int, body: Optional[dict] = None):
        return delete_for_good(pid, str((body or {}).get("confirm") or ""))

    def delete_for_good(pid: int, confirm: str) -> dict:
        """Remove a profile from the team and wipe its session from this machine. Needs its exact name; never while it is open."""
        import shutil
        from . import engine
        c = client()
        prof = next((p for p in c.profiles(team(c)) if p["id"] == pid), None)
        if prof is None:
            raise HTTPException(404, f"No profile {pid}.")
        if confirm.strip() != prof["name"]:
            raise HTTPException(400, f"Type the profile's name ({prof['name']}) to delete it. This can't be undone.")
        if prof.get("running") or control.is_live(pid):
            raise HTTPException(409, f"{prof['name']} is open. Close its browser first, then delete it.")
        c.delete_profile(pid)
        folder = engine.PROFILES / str(pid)
        wiped = folder.exists()
        if wiped:
            shutil.rmtree(folder)
        return {"ok": True, "deleted": {"id": pid, "name": prof["name"]}, "wiped_local_session": wiped}

    @app.get("/v1/extension")
    def v1_ext_status():
        from . import extension
        now = time.time()
        return extension.status() | {"build": extension.installed_build(),
                                     "running_builds": {b: round(now - t) for b, t in seen_builds.items() if now - t < 180}}  # build: seconds since last seen

    @app.post("/v1/extension/install")
    def v1_ext_install(request: Request):
        from . import extension
        return extension.install(app_url=f"http://{request.headers.get('host') or '127.0.0.1:4410'}")

    @app.post("/api/profiles")
    def create(body: NewProfile):
        c = client()
        return new_profile(c, team(c), body)

    @app.post("/api/profiles/bulk")
    def create_bulk(body: BulkIn):
        c = client()
        return {"created": len(bulk(c, team(c), body))}

    @app.patch("/api/profiles/{pid}")
    def edit(pid: int, body: EditProfile):
        return patch(client(), pid, body)

    @app.delete("/api/profiles/{pid}")
    def delete(pid: int):
        return client().delete_profile(pid)

    OPEN_ON = {"reddit_login": "https://www.reddit.com/login"}  # pages a launch may open on instead of the start page

    @app.post("/api/profiles/{pid}/run")
    def run(pid: int, body: Optional[dict] = None):
        if not browser_installed():
            raise HTTPException(400, "the browser isn't installed yet: use Install browser")
        page = (body or {}).get("open")
        if page is not None and page not in OPEN_ON:
            raise HTTPException(400, "unknown page to open")
        jobs.start(f"run-{pid}", ["run", str(pid)] + (["--url", OPEN_ON[page]] if page else []))
        return {"ok": True}

    @app.post("/api/profiles/{pid}/stop")
    def stop(pid: int):
        jobs.stop(f"run-{pid}")
        return {"ok": True}

    @app.post("/api/profiles/{pid}/cloud")
    def cloud(pid: int, body: Optional[dict] = None):
        body = body or {}
        from .runner import start_cloud_session
        c = client()
        rs = c.runners(team(c))
        r = next((x for x in rs if x["id"] == body.get("runner_id")), rs[0] if rs else None)
        if not r:
            raise HTTPException(400, "no cloud runners in this team")
        return start_cloud_session(c, pid, r)

    @app.post("/api/profiles/{pid}/unlock")
    def unlock(pid: int):
        return client().unlock(pid, force=True)

    @app.get("/api/profiles/{pid}/shares")
    def shares(pid: int):
        return client().shares(pid)

    @app.post("/api/profiles/{pid}/shares")
    def share(pid: int, body: dict):
        return client().share(pid, int(body["user_id"]), body.get("level", "run"))

    @app.delete("/api/profiles/{pid}/shares/{uid}")
    def unshare(pid: int, uid: int):
        return client().unshare(pid, uid)

    @app.post("/api/proxy/test")
    def test_proxy(body: dict):
        """Try a proxy before saving it: the exit IP sites will see, and how fast it answers. Errors in plain words."""
        from . import engine
        proxy = parse_proxy(str(body.get("proxy") or "").strip() or None)
        if not proxy:
            raise HTTPException(400, "Enter the proxy's host and port.")
        r = engine.check_proxy(proxy, timeout=10, samples=2)
        if r.get("ok"):
            return {k: r[k] for k in ("ok", "ip", "ms", "stable") if k in r} | ({"warning": "The exit IP changes between connections, so sites would see different IPs."} if not r.get("stable", True) else {})
        err = r.get("error", "")
        if "407" in err or "auth" in err.lower():
            msg = "The proxy rejected the username or password."
        elif "timeout" in err.lower():
            msg = "The proxy didn't answer in time. Check the host and port, or try again."
        else:
            msg = "Couldn't connect through this proxy. Check the host, port, username and password."
        return {"ok": False, "error": msg}

    @app.post("/v1/proxy/test")
    def v1_test_proxy(body: dict):
        return test_proxy(body)

    @app.get("/api/profiles/{pid}/proxy")
    def get_proxy(pid: int):
        p = client().profile(pid).get("proxy")
        return {"proxy": proxy_url(p), "name": (p or {}).get("name", "")}

    @app.post("/api/profiles/{pid}/cookies")
    def cookies_in(pid: int, body: dict):
        from .engine import import_cookies, parse_cookies
        if jobs.alive(f"run-{pid}"):
            raise HTTPException(409, "stop the profile first")
        return import_cookies(client(), pid, parse_cookies(body["text"]), log=lambda m: None)

    @app.get("/api/profiles/{pid}/cookies")
    def cookies_out(pid: int):
        from .engine import export_cookies
        if jobs.alive(f"run-{pid}"):
            raise HTTPException(409, "stop the profile first")
        return export_cookies(client(), pid, log=lambda m: None)

    @app.post("/api/profiles/{pid}/export")
    def export(pid: int, body: dict):
        from .engine import export_bundle
        c = client()
        blob = export_bundle(c, pid, body.get("passphrase") or None)
        name = c.profile(pid)["name"].replace('"', "")
        return Response(blob, media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pigeonprofile"'})

    @app.post("/api/import")
    def import_(body: dict):
        from .engine import import_bundle
        c = client()
        return import_bundle(c, team(c), base64.b64decode(body["data"]), body.get("passphrase") or None,
                             body.get("name") or None)

    @app.post("/api/templates")
    def add_template(body: TemplateIn):
        parse_proxy(body.proxy or None)
        c = client()
        return c.add_template(team(c), body.name, body.model_dump(exclude={"name"}))

    @app.delete("/api/templates/{xid}")
    def del_template(xid: int):
        return client().delete_template(xid)

    @app.post("/api/runners")
    def add_runner(body: dict):
        c = client()
        return c.add_runner(team(c), body["name"], body["url"], body["key"])

    @app.delete("/api/runners/{rid}")
    def del_runner(rid: int):
        return client().delete_runner(rid)

    @app.post("/api/invite")
    def invite(body: dict):
        c = client()
        return c.invite(team(c), body.get("role", "member"))

    @app.post("/api/members/{uid}/role")
    def role(uid: int, body: dict):
        c = client()
        return c.set_role(team(c), uid, body["role"])

    @app.delete("/api/members/{uid}")
    def kick(uid: int):
        c = client()
        return c.remove_member(team(c), uid)

    # ------------------------------------------------------------ Pigeon (see pigeon/agent)
    def _session(pid: int, method: str, path: str, body: dict | None = None, timeout: float = 130) -> dict:
        try:
            return control.request(pid, method, path, body, timeout=timeout)
        except PigeonError as e:
            raise HTTPException(e.status, e.detail)

    # Everything Pigeon can do runs inside the profile's open browser session; these pass straight through to it.
    @app.get("/api/profiles/{pid}/pigeon/status")
    def pigeon_status(pid: int):
        return _session(pid, "GET", "/pigeon/status", timeout=10)

    @app.post("/api/profiles/{pid}/pigeon/op")
    def pigeon_op(pid: int, body: dict):
        return _session(pid, "POST", "/pigeon/op", {"op": body.get("op"), "args": body.get("args") or {}})

    @app.post("/api/profiles/{pid}/pigeon/job")
    def pigeon_job(pid: int, body: dict):
        return _session(pid, "POST", "/pigeon/job", {"kind": body.get("kind"), "args": body.get("args") or {}})

    @app.post("/api/profiles/{pid}/pigeon/stop")
    def pigeon_stop(pid: int):
        return _session(pid, "POST", "/pigeon/stop")

    @app.post("/api/profiles/{pid}/pigeon")  # kept for the small attach/stop controls on the profile row
    def pigeon(pid: int, body: dict):
        if body.get("action") == "stop":
            return _session(pid, "POST", "/pigeon/stop")
        return _session(pid, "POST", "/pigeon/start", {"mode": body.get("mode", "find")})

    @app.get("/api/pigeon/brain")
    def pigeon_brain(days: float = 14, limit: int = 40):
        """The team's shared memory: totals by kind, subreddit and account, plus the latest events."""
        c = client()
        tid = team(c)
        cfg = c.pigeon_config(tid)
        setup = cfg["setup"] or {}
        return {"summary": c.pigeon_summary(tid, days), "events": c.pigeon_events(tid, days=days, limit=limit),
                "accounts": c.pigeon_accounts(tid),
                "team_setup": {"version": cfg["version"], "product": (setup.get("product") or {}).get("name"),
                               "subreddits": len(setup.get("subreddits") or []), "limits": cfg["limits"],
                               "unreadable": cfg["unreadable"]}}

    # The AI (DeepSeek) key lives only on this machine (pigeon/agent/state.KEYFILE, never synced). It is never sent back
    # in full: the UI only learns whether one is set and its last four characters.
    @app.get("/api/pigeon/key")
    def pigeon_key():
        from .agent.state import load_key
        key, _ = load_key()
        return {"set": bool(key), "hint": f"…{key[-4:]}" if len(key) >= 8 else ("set" if key else "")}

    @app.post("/api/pigeon/key")
    def pigeon_key_set(body: dict):
        from .agent.state import save_key
        key = str(body.get("key") or "").strip()
        if not key:
            raise HTTPException(400, "Paste the key first.")
        if len(key) < 8 or any(ch.isspace() for ch in key):
            raise HTTPException(400, "That doesn't look like an API key.")
        save_key(key)
        return {"ok": True}

    @app.delete("/api/pigeon/key")
    def pigeon_key_clear():
        from .agent.state import save_key
        save_key("")
        return {"ok": True}

    @app.get("/api/rotate-key/preview")
    def rotate_preview():
        c = client()
        return c.rotation_preview(team(c))

    @app.post("/api/rotate-key")
    def rotate_key():
        from .client import rotate_team_key
        c = client()
        return rotate_team_key(c, team(c), log=lambda m: None)

    @app.get("/api/overview")
    def overview():
        c = client()
        return c.overview(team(c))

    @app.post("/api/backup")
    def backup(body: dict):
        from .engine import export_team
        c = client()
        blob = export_team(c, team(c), body["passphrase"], log=lambda m: None)
        return Response(blob, media_type="application/octet-stream",
                        headers={"Content-Disposition": 'attachment; filename="pigeon-team-backup.pigeonbackup"'})

    @app.post("/api/restore")
    def restore(body: dict):
        from .engine import import_team
        c = client()
        return import_team(c, team(c), base64.b64decode(body["data"]), body["passphrase"], log=lambda m: None)

    # ------------------------------------------------------------ review: every draft message waiting, across accounts
    REVIEW_OPS = ("lead_approve", "lead_edit", "lead_skip")  # all the Review page may do to an account's data

    @app.get("/api/review")
    def review():
        """Drafts waiting for approval in every account this person can open. An open account is asked directly; a closed one is
        read from its saved data on this computer. Accounts with no data here yet are named so nothing is silently missing."""
        from . import engine
        from .agent.state import STATE_NAME, State
        c = client()
        drafts: list[dict] = []
        not_here: list[str] = []
        for p in c.profiles(team(c)):
            pid = p["id"]
            try:
                if control.is_live(pid):
                    rows = control.request(pid, "POST", "/pigeon/op", {"op": "leads_list", "args": {"status": "draft"}}, timeout=10)["leads"]
                else:
                    f = engine.PROFILES / str(pid) / "data" / STATE_NAME
                    if not f.exists():
                        not_here.append(p["name"])
                        continue
                    rows = [l for l in State(f).list_leads() if l["status"] == "draft"]
            except PigeonError:
                not_here.append(p["name"])
                continue
            drafts += [dict(profile_id=pid, account=p["name"], username=l["username"], subreddit=l.get("subreddit", ""), fit=l.get("fit", 0),
                            reason=l.get("reason", ""), message=l.get("message", ""), status=l["status"], created_at=l.get("created_at", 0))
                       for l in rows]
        drafts.sort(key=lambda d: (-d["fit"], -d["created_at"]))
        return {"drafts": drafts, "not_here": not_here}

    @app.post("/api/review/{pid}/op")
    def review_op(pid: int, body: dict):
        """Approve (optionally with an edit), edit or skip one draft. Works whether or not the account's browser is open."""
        from . import engine
        from .agent import ops
        from .agent.runner import with_state
        op, args = body.get("op"), body.get("args") or {}
        if op not in REVIEW_OPS:
            raise HTTPException(400, "That isn't something Review can do.")
        if control.is_live(pid):
            return _session(pid, "POST", "/pigeon/op", {"op": op, "args": args})
        return with_state(client(), pid, lambda st: ops.run_state_op(ops.Ctx(st), op, args), home=engine.PROFILES)

    @app.get("/api/audit")
    def audit(category: Optional[str] = None, profile_id: Optional[int] = None):
        c = client()
        return c.audit(team(c), 200, category=category, profile_id=profile_id)

    @app.get("/api/audit/counts")
    def audit_counts():
        c = client()
        return c.audit_counts(team(c))

    @app.post("/api/audit")
    def post_audit_route(body: dict):
        c = client()
        return c.post_audit(team(c), body["action"], profile_id=body.get("profile_id"), detail=body.get("detail", ""))

    @app.get("/api/logging")
    def get_logging():
        c = client()
        return c.logging_config(team(c))

    @app.put("/api/logging")
    def put_logging(body: dict):
        c = client()
        cfg = body.get("config", body)
        return c.set_logging_config(team(c), cfg)

    @app.get("/api/apikey")
    def get_api_key(request: Request):
        return {"key": api_key(), "base": f"http://{request.headers.get('host') or '127.0.0.1:4410'}/v1"}  # the port this app is on

    @app.post("/api/browser/install")
    def install_browser():
        jobs.start("fetch", ["fetch-browser"])
        return {"ok": True}

    # ------------------------------------------------------------ automation API (/v1)
    @app.get("/v1/profiles")
    def v1_list():
        c = client()
        return with_local(c.profiles(team(c)))

    @app.post("/v1/profiles")
    def v1_create(body: NewProfile):
        c = client()
        return new_profile(c, team(c), body)

    @app.post("/v1/profiles/bulk")
    def v1_bulk(body: BulkIn):
        c = client()
        return bulk(c, team(c), body)

    @app.get("/v1/profiles/{pid}")
    def v1_get(pid: int):
        return with_local([client().profile(pid)])[0]

    @app.patch("/v1/profiles/{pid}")
    def v1_patch(pid: int, body: EditProfile):
        return patch(client(), pid, body)

    @app.delete("/v1/profiles/{pid}")
    def v1_delete(pid: int):
        return client().delete_profile(pid)

    @app.post("/v1/profiles/{pid}/start")
    def v1_start(pid: int, body: Optional[dict] = None):
        opts = body or {}
        ensure_unique_proxy(pid, client(), require_proxy=bool(opts.get("require_proxy")), unique_ip=bool(opts.get("unique_ip")))
        args = ["run", str(pid)] + (["--headless"] if opts.get("headless") else [])
        jobs.start(f"run-{pid}", args)
        return {"ok": True}

    @app.post("/v1/profiles/{pid}/ctl")
    def v1_ctl(pid: int, body: dict):
        """Forward a SessionControl request to a live browser session running on this machine (for remote MCP relays)."""
        from . import engine
        method = str(body.get("method") or "GET").upper()
        if method not in ("GET", "POST"):
            raise HTTPException(400, "method must be GET or POST")
        path = str(body.get("path") or "")
        if not path.startswith("/"):
            raise HTTPException(400, "path must start with /")
        return control.request(pid, method, path, body.get("body"), home=engine.PROFILES, timeout=float(body.get("timeout") or 130.0))

    @app.get("/v1/shared/usage")
    def v1_shared_usage():
        from . import shared
        return shared.usage(shared.brain())

    @app.post("/v1/profiles/{pid}/stop")
    def v1_stop(pid: int):
        jobs.stop(f"run-{pid}")
        return {"ok": True}

    @app.get("/v1/profiles/{pid}/status")
    def v1_status(pid: int):
        p = client().profile(pid)
        k = f"run-{pid}"
        return {"running_here": jobs.alive(k), "running": p["running"], "version": p["version"],
                "log": list(jobs.logs.get(k, []))[-10:]}

    @app.post("/v1/profiles/{pid}/cookies")
    def v1_cookies_in(pid: int, body: dict):
        from .engine import import_cookies, parse_cookies
        text = body["cookies"] if isinstance(body["cookies"], str) else json.dumps(body["cookies"])
        return import_cookies(client(), pid, parse_cookies(text), log=lambda m: None)

    @app.get("/v1/profiles/{pid}/cookies")
    def v1_cookies_out(pid: int):
        return cookies_out(pid)

    @app.post("/v1/profiles/{pid}/cloud")
    def v1_cloud(pid: int, body: Optional[dict] = None):
        return cloud(pid, body or {})

    if (WEB / "_next").is_dir():
        from fastapi.staticfiles import StaticFiles
        app.mount("/_next", StaticFiles(directory=WEB / "_next"), name="next-assets")
    return app


def _try_key(c: Client, tid: int) -> bool:
    try:
        c.team_key(tid)
        return True
    except PigeonError:
        return False


def serve(port: int = 4410, native: bool = True, open_browser: bool = True) -> None:
    import uvicorn
    url = f"http://127.0.0.1:{port}"
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    app = make_app()
    threading.Thread(target=app.state.autostart.run, daemon=True).start()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    if native:
        try:
            import webview  # pywebview: native window on macOS/Windows/Linux
        except ImportError:
            native = False
    if not native:
        if open_browser:
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        print(f"Pigeon desktop on {url}")
        server.run()
        return
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    import time
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    webview.create_window("Pigeon", url, width=1200, height=800, min_size=(900, 600))
    webview.start()
    server.should_exit = True
