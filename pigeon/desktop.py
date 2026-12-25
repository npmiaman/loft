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
from . import analytics as an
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
        self.started: dict[str, float] = {}  # for analytics: how long each run lasted
        self.stopping: set[str] = set()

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
        self.started[key] = time.time()
        log = self.logs[key] = deque(maxlen=50)

        def pump():
            lines = 0
            for line in p.stdout:
                lines += 1
                if "LeakWarning" not in line and "i_know_what_im_doing" not in line:
                    log.append(line.rstrip())
            code = p.wait()
            log.append(f"exited ({code})")
            ms = int((time.time() - self.started.get(key, time.time())) * 1000)
            if key.startswith("run-"):
                an.track("profile_run_exited", profile_id=int(key[4:]), exit_code=code, ok=code == 0, duration_ms=ms,
                         is_stopped_by_user=key in self.stopping, log_line_count=lines)
            else:
                an.track("browser_install_finished" if key == "fetch" else "job_finished", job=key, exit_code=code, ok=code == 0,
                         duration_ms=ms)
            self.stopping.discard(key)

        threading.Thread(target=pump, daemon=True).start()

    def stop(self, key: str) -> None:
        p = self.procs.get(key)
        if not p or p.poll() is not None:
            raise HTTPException(404, "not running on this machine")
        self.stopping.add(key)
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
    an.set_surface("desktop_api")
    person: dict = {}  # the signed-in person's analytics properties, for GET /api/telemetry/config

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = (request.headers.get("host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            return JSONResponse({"detail": "bad host"}, 403)
        path = request.url.path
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

    # Analytics: one `api_request` per /api and /v1 call (route template, never the raw path). Polled reads are folded: the first, then
    # at most one a minute per route, carrying how many polls it stands for. Errors are always sent.
    POLLED = {"/api/state", "/api/profiles/{pid}/pigeon/status", "/v1/profiles/{pid}/status", "/api/extension", "/api/auth/status"}
    polls: dict[str, list] = {}  # route -> [last sent, polls since]

    def api_event(request: Request, status: int, t0: float) -> None:
        path = request.url.path
        if not (path.startswith("/api/") or path.startswith("/v1/")) or path.startswith("/api/telemetry"):
            return
        route = getattr(request.scope.get("route"), "path", None) or "unmatched"
        extra: dict = {}
        if request.method == "GET" and route in POLLED and status < 400:
            last = polls.setdefault(route, [0.0, 0])
            last[1] += 1
            if time.time() - last[0] < 60:
                return
            extra["poll_count"], last[0], last[1] = last[1], time.time(), 0
        an.track("api_request", method=request.method, route=route, status=status, ok=status < 400,
                 duration_ms=int((time.perf_counter() - t0) * 1000), api="automation" if path.startswith("/v1/") else "ui", **extra)

    @app.middleware("http")
    async def analytics_mw(request: Request, call_next):
        t0, status = time.perf_counter(), 500
        try:
            resp = await call_next(request)
            status = resp.status_code
            return resp
        finally:
            try:
                api_event(request, status, t0)
            except Exception:
                pass

    def identify(c: Client, me: Optional[dict] = None) -> None:
        """Tie analytics to the signed-in person and their team. In a thread: it may ask the server, and must never slow the UI."""
        if not an.enabled() or not c.token:
            return

        def go():
            try:
                m = me or c.me()
                teams = m.get("teams") or []
                tid = load_config().get("team")
                t = next((x for x in teams if x["id"] == tid), teams[0] if teams else None) or {}
                person.clear()
                person.update(email=m.get("email"), name=m.get("name"), role=t.get("role"), team_id=t.get("id"), team_name=t.get("name"),
                              team_count=len(teams), plan_browsers=_browsers(), server_host_hash=an.host_hash(c.server))
                an.identify(m.get("id"), c.server, person)
                if t:
                    g: dict = {"name": t.get("name"), "plan_browsers": _browsers()}
                    try:
                        g["member_count"] = len(c.members(t["id"]))
                        g["profile_count"] = len(c.j("GET", f"/teams/{t['id']}/profiles"))
                    except Exception:
                        pass
                    an.group(t["id"], c.server, g)
            except Exception:
                pass

        threading.Thread(target=go, daemon=True).start()

    try:
        if load_config().get("token"):
            identify(Client(persist=True))  # already signed in when the app starts
    except Exception:
        pass

    # ------------------------------------------------------------ telemetry (docs/ANALYTICS.md)
    @app.get("/api/telemetry/config")
    def telemetry_config():
        return an.config_for_client(person)

    @app.post("/api/telemetry")
    def telemetry_ingest(body: dict):
        events = body.get("events") if isinstance(body, dict) else None
        if not isinstance(events, list):
            raise HTTPException(400, "events must be a list")
        if len(events) > an.MAX_INGEST:
            raise HTTPException(413, f"at most {an.MAX_INGEST} events per call")
        return {"ok": True, "accepted": an.ingest(events)}

    @app.api_route("/ingest/{rest:path}", methods=["GET", "POST"])
    async def telemetry_proxy(rest: str, request: Request):
        """posthog-js in the dashboard talks to PostHog through here: ad blockers drop requests to posthog.com, not to this
        app. Forwards only to the configured PostHog host (or its assets host), never through a proxy, and only when on."""
        if not an.enabled():
            return Response(status_code=204)
        host = an._host()
        if rest.startswith(("static/", "array/")):
            host = host.replace("://us.i.", "://us-assets.i.").replace("://eu.i.", "://eu-assets.i.")
        headers = {k: v for k, v in request.headers.items() if k.lower() in ("content-type", "content-encoding", "user-agent")}
        import httpx
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=20) as hc:
                r = await hc.request(request.method, f"{host}/{rest}", params=request.query_params, content=await request.body(), headers=headers)
        except httpx.HTTPError:
            return Response(status_code=502)
        keep = {k: v for k, v in r.headers.items() if k.lower() in ("content-type", "cache-control")}
        return Response(r.content, r.status_code, keep)

    @app.post("/api/telemetry/notice")
    def telemetry_notice():
        """The dashboard's first-run analytics notice was dismissed: session replay may start from here on."""
        an.mark_notice_seen()
        an.track("telemetry_notice_acknowledged")
        return {"ok": True}

    @app.post("/api/telemetry/opt")
    def telemetry_opt(body: dict):
        on = bool(body.get("enabled"))
        if not on:
            an.track("telemetry_opted_out")  # the last event this install sends
            an.flush(1.0)
        an.opt(on)
        if on:
            an.track("telemetry_opted_in")
        return {"ok": True, "enabled": an.enabled()}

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
        try:
            identify(Client(persist=True))  # the team group follows the switch
        except Exception:
            pass

    def reddit_start(url: str | None) -> str:
        from .reddit_only import check_start_url
        try:
            return check_start_url(url)
        except ValueError as e:
            raise BadInput(str(e))

    def new_profile(c: Client, tid: int, body: NewProfile, source: str = "ui") -> dict:
        with an.timed("profile_created", source=source, os=body.os or "default", has_proxy=bool(body.proxy.strip()),
                      has_proxy_name=bool(body.proxy_name.strip()), has_start_url=bool(body.start_url.strip()),
                      has_notes=bool(body.notes.strip()), notes_len=len(body.notes), tag_count=len(body.tags), canvas=body.canvas or "default",
                      proxy_scheme=(body.proxy.split("://")[0] if "://" in body.proxy else ("http" if body.proxy.strip() else None))) as t:
            out = _new_profile(c, tid, body, t)
            t.set(profile_id=out.get("id"))
            return out

    def _new_profile(c: Client, tid: int, body: NewProfile, t: an.timed) -> dict:
        from . import extension, proxy_pool
        from .engine import default_canvas, host_os, new_fingerprint
        extension.require()  # a profile can't be created before the Pigeon extension is installed
        existing = c.profiles(tid)
        from . import allowance
        if (why := allowance.refusal("profile", len(existing))):
            raise HTTPException(403, why)
        body.start_url = reddit_start(body.start_url)
        os_name = body.os or host_os()
        proxy = parse_proxy(body.proxy or None)
        manual = proxy is not None
        try:
            if proxy is None:
                proxy = proxy_pool.allocate_proxy(existing)
            elif os.environ.get("PIGEON_UNIQUE_IP") == "1":
                proxy_pool.validate_proxy_assignment(proxy, existing)
        except proxy_pool.ProxyPoolError as e:
            t.set(error_kind="proxy_pool")
            raise HTTPException(409, str(e))
        t.set(proxy_source="manual" if manual else ("pool" if proxy else "none"), existing_profile_count=len(existing), os=os_name)
        if proxy and body.proxy_name.strip():
            proxy["name"] = body.proxy_name.strip()[:60]  # kept inside the encrypted proxy; the launcher only passes server/user/password
        return c.create_profile(tid, name=body.name, os=os_name, proxy=proxy,
                                start_url=body.start_url, notes=body.notes, tags=body.tags,
                                canvas=body.canvas or default_canvas(os_name), fingerprint=new_fingerprint(os_name))

    def bulk(c: Client, tid: int, body: BulkIn, api: str = "ui") -> list:
        with an.timed("profile_bulk_created", api=api, requested_count=body.count, proxy_count=len([p for p in body.proxies if p.strip()]),
                      tag_count=len(body.tags), os=body.os or "default", has_start_url=bool(body.start_url.strip()),
                      canvas=body.canvas or "default") as t:
            out = _bulk(c, tid, body)
            t.set(created_count=len(out))
            return out

    def _bulk(c: Client, tid: int, body: BulkIn) -> list:
        from . import extension, proxy_pool
        from .engine import bulk_create
        extension.require()
        existing = c.profiles(tid)
        from . import allowance
        if (why := allowance.refusal("profile", len(existing), max(1, body.count))):
            raise HTTPException(403, why)
        body.start_url = reddit_start(body.start_url)
        proxies = [parse_proxy(p) for p in body.proxies if p.strip()] or None
        try:
            if proxies is None:
                proxies = proxy_pool.allocate_batch(existing, max(1, body.count))
            elif os.environ.get("PIGEON_UNIQUE_IP") == "1":
                from .engine import proxy_session_key
                keys = [proxy_session_key(p) for p in proxies]
                if len(set(keys)) < len(keys) or len(proxies) < max(1, body.count):
                    raise HTTPException(409, "Each created Reddit account requires its own unique proxy (duplicate or insufficient proxies supplied).")
                for p in proxies:
                    proxy_pool.validate_proxy_assignment(p, existing)
        except proxy_pool.ProxyPoolError as e:
            raise HTTPException(409, str(e))
        from .engine import default_canvas, host_os
        os_name = body.os or host_os()
        return bulk_create(c, tid, body.count, name=body.name, os_name=os_name, proxies=proxies, tags=body.tags,
                           start_url=body.start_url, canvas=body.canvas or default_canvas(os_name))

    def patch(c: Client, pid: int, body: EditProfile, api: str = "ui") -> dict:
        changed = sorted(k for k, v in body.model_dump().items() if v is not None)
        with an.timed("profile_edited", api=api, profile_id=pid, fields_changed=changed, field_count=len(changed),
                      is_proxy_cleared=body.proxy is not None and not body.proxy.strip(), tag_count=len(body.tags or [])):
            return _patch(c, pid, body)

    def _patch(c: Client, pid: int, body: EditProfile) -> dict:
        if body.start_url is not None:
            body.start_url = reddit_start(body.start_url)
        f: dict[str, Any] = {k: v for k, v in dict(name=body.name, start_url=body.start_url, notes=body.notes,
                                                   canvas=body.canvas).items() if v is not None}
        if body.tags is not None:
            f["tags"] = list(dict.fromkeys(t.strip() for t in body.tags if t.strip()))
        label = body.proxy_name.strip()[:60] if body.proxy_name is not None else None
        if body.proxy is not None:
            if body.proxy.strip():
                px = parse_proxy(body.proxy)
                if os.environ.get("PIGEON_UNIQUE_IP") == "1":
                    from . import proxy_pool
                    try:
                        proxy_pool.validate_proxy_assignment(px, c.profiles(team(c)), pid=pid)
                    except proxy_pool.ProxyPoolError as e:
                        raise HTTPException(409, str(e))
                f["proxy"] = px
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
        from urllib.parse import urlsplit
        from . import engine
        for p in ps:
            px = p.get("proxy") or {}
            srv = (px.get("server") or "").strip()
            u = urlsplit(srv if "://" in srv else ("http://" + srv)) if srv else None
            p["proxy_host"] = (f"{u.hostname}:{u.port}" if u.port else u.hostname or "") if (u and u.hostname) else ""
            p["running_here"] = jobs.alive(f"run-{p['id']}")
            p["live"] = control.is_live(p["id"], engine.PROFILES)
            p["reddit"] = {"signed_in": reddit_signed_in(engine.PROFILES / str(p["id"]) / "data"), "user": (users or {}).get(p["id"])}
        return ps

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
        with an.timed("user_registered" if body.signup else "user_logged_in", has_ca=bool(ca), has_invite=bool(body.invite),
                      has_name=bool(body.name.strip()), is_local_server=_local(body.server)) as t:
            out = c.register(body.email, body.password, body.name, body.invite or None) if body.signup \
                else c.login(body.email, body.password)
            t.set(has_team=bool(out.get("team_id")))
        cfg = load_config()
        cfg["team"] = out.get("team_id")
        save_config(cfg)
        identify(c)
        return {"ok": True}

    @app.patch("/api/me")
    def set_my_name(body: dict):
        with an.timed("user_name_changed", name_len=len(str(body.get("name") or ""))):
            out = client().set_name(str(body.get("name") or ""))
        if isinstance(out, dict) and person:
            person["name"] = out.get("name")
        return out

    @app.post("/api/logout")
    def logout():
        cfg = load_config()
        for k in ("token", "vault_key", "keys"):
            cfg.pop(k, None)
        save_config(cfg)
        an.track("user_logged_out")
        an.reset()
        person.clear()
        return {"ok": True}

    @app.post("/api/teams")
    def new_team(body: dict):
        c = client()
        with an.timed("team_created", name_len=len(str(body.get("name") or ""))):
            t = c.create_team(body["name"])
        set_team(t["id"])
        # One browser profile to start with, so first run is "sign in to Reddit", not a form. Only one: more is the user's choice.
        # Without the Pigeon extension no profile can be created yet, so the team starts empty and "Add an account" asks to install it first.
        from . import extension
        if not extension.gate_on() or extension.status()["installed"]:
            new_profile(c, t["id"], NewProfile(name="My Reddit account", start_url="https://www.reddit.com/login"), source="starter")
        return t

    @app.post("/api/team/{tid}")
    def use_team(tid: int):
        set_team(tid)
        an.track("team_switched", team_id=tid)
        return {"ok": True}

    @app.post("/api/join")
    def join(body: dict):
        c = client()
        code = str(body.get("code") or "").strip()
        with an.timed("team_joined", has_key_part="." in code) as t:
            try:
                out = c.accept(code)
                t.set(is_already_member=False, role=out.get("role"))
            except PigeonError as e:
                if e.status != 409:
                    raise
                out = _adopt_key(c, code)  # already a member, but this device has no key: the code is used for its key part
                t.set(is_already_member=True, is_key_adopted=True)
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
    def ext_install():
        from . import extension
        with an.timed("extension_installed", api="ui"):
            return extension.install()

    @app.get("/v1/extension")
    def v1_ext_status():
        from . import extension
        return extension.status()

    @app.post("/v1/extension/install")
    def v1_ext_install():
        from . import extension
        with an.timed("extension_installed", api="automation"):
            return extension.install()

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
        with an.timed("profile_deleted", profile_id=pid, api="ui"):
            return client().delete_profile(pid)

    OPEN_ON = {"reddit_login": "https://www.reddit.com/login"}  # pages a launch may open on instead of the start page

    @app.post("/api/profiles/{pid}/run")
    def run(pid: int, body: Optional[dict] = None):
        if not browser_installed():
            raise HTTPException(400, "the browser isn't installed yet: use Install browser")
        page = (body or {}).get("open")
        if page is not None and page not in OPEN_ON:
            raise HTTPException(400, "unknown page to open")
        with an.timed("profile_run_started", profile_id=pid, where="local", api="ui", open_page=page,
                      running_count=sum(1 for k in list(jobs.procs) if k.startswith("run-") and jobs.alive(k))):
            jobs.start(f"run-{pid}", ["run", str(pid)] + (["--url", OPEN_ON[page]] if page else []))
        return {"ok": True}

    def stopped(pid: int, api: str) -> None:
        k = f"run-{pid}"
        an.track("profile_stopped", profile_id=pid, api=api, ok=True,
                 run_duration_ms=int((time.time() - jobs.started[k]) * 1000) if k in jobs.started else None)

    @app.post("/api/profiles/{pid}/stop")
    def stop(pid: int):
        jobs.stop(f"run-{pid}")
        stopped(pid, "ui")
        return {"ok": True}

    @app.post("/api/profiles/{pid}/cloud")
    def cloud(pid: int, body: Optional[dict] = None):
        body = body or {}
        from .runner import start_cloud_session
        c = client()
        rs = c.runners(team(c))
        r = next((x for x in rs if x["id"] == body.get("runner_id")), rs[0] if rs else None)
        with an.timed("profile_run_started", profile_id=pid, where="cloud", runner_count=len(rs), has_runner_choice="runner_id" in body,
                      api=body.get("_api", "ui")) as t:
            if not r:
                t.set(error_kind="no_runner")
                raise HTTPException(400, "no cloud runners in this team")
            return start_cloud_session(c, pid, r)

    @app.post("/api/profiles/{pid}/unlock")
    def unlock(pid: int):
        with an.timed("profile_force_unlocked", profile_id=pid):
            return client().unlock(pid, force=True)

    @app.get("/api/profiles/{pid}/shares")
    def shares(pid: int):
        out = client().shares(pid)
        an.track("profile_shares_viewed", profile_id=pid, share_count=len(out))
        return out

    @app.post("/api/profiles/{pid}/shares")
    def share(pid: int, body: dict):
        with an.timed("profile_shared", profile_id=pid, level=body.get("level", "run")):
            return client().share(pid, int(body["user_id"]), body.get("level", "run"))

    @app.delete("/api/profiles/{pid}/shares/{uid}")
    def unshare(pid: int, uid: int):
        with an.timed("profile_unshared", profile_id=pid):
            return client().unshare(pid, uid)

    @app.post("/api/proxy/test")
    def test_proxy(body: dict):
        """Try a proxy before saving it: the exit IP sites will see, and how fast it answers. Errors in plain words."""
        from . import engine
        proxy = parse_proxy(str(body.get("proxy") or "").strip() or None)
        if not proxy:
            raise HTTPException(400, "Enter the proxy's host and port.")
        t0 = time.perf_counter()
        r = engine.check_proxy(proxy, timeout=10, samples=2)
        ev = dict(ok=bool(r.get("ok")), latency_ms=r.get("ms"), duration_ms=int((time.perf_counter() - t0) * 1000),
                  proxy_scheme=(proxy.get("server") or "").split("://")[0] or None, has_proxy_auth=bool(proxy.get("username")))
        if r.get("ok"):
            an.track("proxy_tested", **ev, is_stable=bool(r.get("stable", True)), is_ipv6=bool(r.get("ipv6")))
            return {k: r[k] for k in ("ok", "ip", "ms", "stable") if k in r} | ({"warning": "The exit IP changes between connections, so sites would see different IPs."} if not r.get("stable", True) else {})
        err = r.get("error", "")
        if "407" in err or "auth" in err.lower():
            msg, kind = "The proxy rejected the username or password.", "auth_rejected"
        elif "timeout" in err.lower():
            msg, kind = "The proxy didn't answer in time. Check the host and port, or try again.", "timeout"
        else:
            msg, kind = "Couldn't connect through this proxy. Check the host, port, username and password.", "connect_failed"
        an.track("proxy_tested", **ev, error_kind=kind)
        return {"ok": False, "error": msg}

    @app.get("/api/profiles/{pid}/proxy")
    def get_proxy(pid: int):
        p = client().profile(pid).get("proxy")
        an.track("profile_proxy_revealed", profile_id=pid, has_proxy=bool(p), has_proxy_name=bool((p or {}).get("name")))
        return {"proxy": proxy_url(p), "name": (p or {}).get("name", "")}

    @app.post("/api/profiles/{pid}/cookies")
    def cookies_in(pid: int, body: dict):
        from .engine import import_cookies, parse_cookies
        if jobs.alive(f"run-{pid}"):
            raise HTTPException(409, "stop the profile first")
        raw = str(body["text"])
        with an.timed("cookies_imported", profile_id=pid, api="ui", format=_cookie_format(raw)) as t:
            cookies = parse_cookies(raw)
            t.set(cookie_count=len(cookies), reddit_cookie_count=_reddit_count(cookies))
            return import_cookies(client(), pid, cookies, log=lambda m: None)

    def export_cookies_for(pid: int, api: str) -> list:
        from .engine import export_cookies
        if jobs.alive(f"run-{pid}"):
            raise HTTPException(409, "stop the profile first")
        with an.timed("cookies_exported", profile_id=pid, api=api) as t:
            out = export_cookies(client(), pid, log=lambda m: None)
            t.set(cookie_count=len(out), reddit_cookie_count=_reddit_count(out))
            return out

    @app.get("/api/profiles/{pid}/cookies")
    def cookies_out(pid: int):
        return export_cookies_for(pid, "ui")

    @app.post("/api/profiles/{pid}/export")
    def export(pid: int, body: dict):
        from .engine import export_bundle
        c = client()
        with an.timed("profile_exported", profile_id=pid, has_passphrase=bool(body.get("passphrase"))) as t:
            blob = export_bundle(c, pid, body.get("passphrase") or None)
            t.set(size_bytes=len(blob))
        name = c.profile(pid)["name"].replace('"', "")
        return Response(blob, media_type="application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{name}.pigeonprofile"'})

    @app.post("/api/import")
    def import_(body: dict):
        from .engine import import_bundle
        c = client()
        data = base64.b64decode(body["data"])
        with an.timed("profile_imported", size_bytes=len(data), has_passphrase=bool(body.get("passphrase")), has_name=bool(body.get("name"))):
            return import_bundle(c, team(c), data, body.get("passphrase") or None, body.get("name") or None)

    @app.post("/api/templates")
    def add_template(body: TemplateIn):
        parse_proxy(body.proxy or None)
        c = client()
        with an.timed("template_created", os=body.os, has_proxy=bool(body.proxy.strip()), has_start_url=bool(body.start_url.strip()),
                      tag_count=len(body.tags), canvas=body.canvas):
            return c.add_template(team(c), body.name, body.model_dump(exclude={"name"}))

    @app.delete("/api/templates/{xid}")
    def del_template(xid: int):
        with an.timed("template_deleted"):
            return client().delete_template(xid)

    @app.post("/api/runners")
    def add_runner(body: dict):
        c = client()
        with an.timed("runner_added", is_https=str(body.get("url", "")).startswith("https://")):
            return c.add_runner(team(c), body["name"], body["url"], body["key"])

    @app.delete("/api/runners/{rid}")
    def del_runner(rid: int):
        with an.timed("runner_deleted"):
            return client().delete_runner(rid)

    @app.post("/api/invite")
    def invite(body: dict):
        c = client()
        with an.timed("member_invited", role=body.get("role", "member")):
            return c.invite(team(c), body.get("role", "member"))

    @app.post("/api/members/{uid}/role")
    def role(uid: int, body: dict):
        c = client()
        with an.timed("member_role_changed", role=body.get("role")):
            return c.set_role(team(c), uid, body["role"])

    @app.delete("/api/members/{uid}")
    def kick(uid: int):
        c = client()
        with an.timed("member_removed"):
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
        args = body.get("args") or {}
        with an.timed("agent_op_requested", profile_id=pid, op=str(body.get("op") or ""),
                      arg_names=sorted(args)[:20] if isinstance(args, dict) else []):
            return _session(pid, "POST", "/pigeon/op", {"op": body.get("op"), "args": args})

    @app.post("/api/profiles/{pid}/pigeon/job")
    def pigeon_job(pid: int, body: dict):
        args = body.get("args") or {}
        with an.timed("agent_job_requested", profile_id=pid, job_kind=str(body.get("kind") or ""),
                      arg_names=sorted(args)[:20] if isinstance(args, dict) else []):
            return _session(pid, "POST", "/pigeon/job", {"kind": body.get("kind"), "args": args})

    @app.post("/api/profiles/{pid}/pigeon/stop")
    def pigeon_stop(pid: int):
        with an.timed("agent_stop_requested", profile_id=pid):
            return _session(pid, "POST", "/pigeon/stop")

    @app.post("/api/profiles/{pid}/pigeon")  # kept for the small attach/stop controls on the profile row
    def pigeon(pid: int, body: dict):
        if body.get("action") == "stop":
            with an.timed("agent_stop_requested", profile_id=pid):
                return _session(pid, "POST", "/pigeon/stop")
        with an.timed("agent_start_requested", profile_id=pid, mode=str(body.get("mode", "find"))):
            return _session(pid, "POST", "/pigeon/start", {"mode": body.get("mode", "find")})

    @app.get("/api/pigeon/brain")
    def pigeon_brain(days: float = 14, limit: int = 40):
        """The team's shared memory: totals by kind, subreddit and account, plus the latest events."""
        c = client()
        tid = team(c)
        cfg = c.pigeon_config(tid)
        setup = cfg["setup"] or {}
        an.track("shared_memory_viewed", days=days, limit=limit, subreddit_count=len(setup.get("subreddits") or []),
                 has_product=bool((setup.get("product") or {}).get("name")))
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
            an.track("settings_changed", setting="ai_key", ok=False, error_kind="invalid")
            raise HTTPException(400, "That doesn't look like an API key.")
        save_key(key)
        an.track("settings_changed", setting="ai_key", ok=True, is_set=True)
        return {"ok": True}

    @app.delete("/api/pigeon/key")
    def pigeon_key_clear():
        from .agent.state import save_key
        save_key("")
        an.track("settings_changed", setting="ai_key", ok=True, is_set=False)
        return {"ok": True}

    @app.get("/api/rotate-key/preview")
    def rotate_preview():
        c = client()
        out = c.rotation_preview(team(c))
        an.track("team_key_rotation_previewed")
        return out

    @app.post("/api/rotate-key")
    def rotate_key():
        from .client import rotate_team_key
        c = client()
        with an.timed("team_key_rotated"):
            return rotate_team_key(c, team(c), log=lambda m: None)

    @app.get("/api/overview")
    def overview():
        c = client()
        out = c.overview(team(c))
        an.track("overview_viewed")
        return out

    @app.post("/api/backup")
    def backup(body: dict):
        from .engine import export_team
        c = client()
        with an.timed("team_backup_exported") as t:
            blob = export_team(c, team(c), body["passphrase"], log=lambda m: None)
            t.set(size_bytes=len(blob))
        return Response(blob, media_type="application/octet-stream",
                        headers={"Content-Disposition": 'attachment; filename="pigeon-team-backup.pigeonbackup"'})

    @app.post("/api/restore")
    def restore(body: dict):
        from .engine import import_team
        c = client()
        data = base64.b64decode(body["data"])
        with an.timed("team_backup_restored", size_bytes=len(data)) as t:
            out = import_team(c, team(c), data, body["passphrase"], log=lambda m: None)
            t.set(profile_count=out.get("profiles"), template_count=out.get("templates"))
            return out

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
        an.track("review_viewed", draft_count=len(drafts), not_here_count=len(not_here),
                 account_count=len({d["profile_id"] for d in drafts}))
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
        live = control.is_live(pid)
        msg_len = len(str(args.get("message") or "")) if isinstance(args, dict) else 0
        with an.timed("review_action", profile_id=pid, op=op, is_live=live, is_edited=msg_len > 0, message_len=msg_len):
            if live:
                return _session(pid, "POST", "/pigeon/op", {"op": op, "args": args})
            return with_state(client(), pid, lambda st: ops.run_state_op(ops.Ctx(st), op, args), home=engine.PROFILES)

    @app.get("/api/audit")
    def audit(category: Optional[str] = None, profile_id: Optional[int] = None):
        c = client()
        out = c.audit(team(c), 200, category=category, profile_id=profile_id)
        an.track("audit_viewed", category=category, has_profile_filter=profile_id is not None, row_count=len(out))
        return out

    @app.get("/api/audit/counts")
    def audit_counts():
        c = client()
        return c.audit_counts(team(c))

    @app.post("/api/audit")
    def post_audit_route(body: dict):
        c = client()
        with an.timed("audit_posted", action=str(body.get("action") or ""), has_profile=body.get("profile_id") is not None,
                      detail_len=len(str(body.get("detail") or ""))):
            return c.post_audit(team(c), body["action"], profile_id=body.get("profile_id"), detail=body.get("detail", ""))

    @app.get("/api/logging")
    def get_logging():
        c = client()
        return c.logging_config(team(c))

    @app.put("/api/logging")
    def put_logging(body: dict):
        c = client()
        cfg = body.get("config", body)
        names = sorted(cfg)[:50] if isinstance(cfg, dict) else []
        with an.timed("settings_changed", setting="logging", keys=names, key_count=len(names),
                      preset=cfg.get("preset") if isinstance(cfg, dict) and isinstance(cfg.get("preset"), str) else None,
                      enabled_count=sum(1 for v in cfg.values() if v is True) if isinstance(cfg, dict) else 0):
            return c.set_logging_config(team(c), cfg)

    @app.get("/api/apikey")
    def get_api_key(request: Request):
        an.track("automation_key_viewed")
        return {"key": api_key(), "base": f"http://{request.headers.get('host') or '127.0.0.1:4410'}/v1"}  # the port this app is on

    @app.post("/api/browser/install")
    def install_browser():
        with an.timed("browser_install_started", is_installed=browser_installed()):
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
        return new_profile(c, team(c), body, source="automation")

    @app.post("/v1/profiles/bulk")
    def v1_bulk(body: BulkIn):
        c = client()
        return bulk(c, team(c), body, api="automation")

    @app.get("/v1/profiles/{pid}")
    def v1_get(pid: int):
        return with_local([client().profile(pid)])[0]

    @app.patch("/v1/profiles/{pid}")
    def v1_patch(pid: int, body: EditProfile):
        return patch(client(), pid, body, api="automation")

    @app.delete("/v1/profiles/{pid}")
    def v1_delete(pid: int):
        with an.timed("profile_deleted", profile_id=pid, api="automation"):
            return client().delete_profile(pid)

    @app.post("/v1/profiles/{pid}/start")
    def v1_start(pid: int, body: Optional[dict] = None):
        opts = body or {}
        with an.timed("profile_run_started", profile_id=pid, where="local", api="automation", is_headless=bool(opts.get("headless")),
                      has_require_proxy=bool(opts.get("require_proxy")), has_unique_ip=bool(opts.get("unique_ip"))):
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
        with an.timed("session_ctl_forwarded", profile_id=pid, method=method, ctl_path=path.split("?")[0][:80]):
            return control.request(pid, method, path, body.get("body"), home=engine.PROFILES, timeout=float(body.get("timeout") or 130.0))

    @app.get("/v1/shared/usage")
    def v1_shared_usage():
        from . import shared
        return shared.usage(shared.brain())

    @app.post("/v1/profiles/{pid}/stop")
    def v1_stop(pid: int):
        jobs.stop(f"run-{pid}")
        stopped(pid, "automation")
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
        with an.timed("cookies_imported", profile_id=pid, api="automation", format=_cookie_format(text)) as t:
            cookies = parse_cookies(text)
            t.set(cookie_count=len(cookies), reddit_cookie_count=_reddit_count(cookies))
            return import_cookies(client(), pid, cookies, log=lambda m: None)

    @app.get("/v1/profiles/{pid}/cookies")
    def v1_cookies_out(pid: int):
        return export_cookies_for(pid, "automation")

    @app.post("/v1/profiles/{pid}/cloud")
    def v1_cloud(pid: int, body: Optional[dict] = None):
        return cloud(pid, {**(body or {}), "_api": "automation"})

    if (WEB / "_next").is_dir():
        from fastapi.staticfiles import StaticFiles
        app.mount("/_next", StaticFiles(directory=WEB / "_next"), name="next-assets")
    return app


def _browsers() -> Optional[int]:
    try:
        from . import allowance
        return allowance.browsers()
    except Exception:
        return None


def _local(server: str) -> bool:
    from urllib.parse import urlsplit
    from .netguard import is_loopback_host
    try:
        return is_loopback_host(urlsplit(server).hostname or "")
    except Exception:
        return False


def _cookie_format(text: str) -> str:
    """Which cookie format was pasted: the format's name only, never the cookies."""
    t = text.lstrip()
    return "json" if t[:1] in ("[", "{") else ("netscape" if t else "empty")


def _reddit_count(cookies: list) -> int:
    return sum(1 for c in cookies if isinstance(c, dict) and "reddit.com" in str(c.get("domain", "")))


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
    an.set_surface("desktop_api")
    an.track("desktop_app_started", port=port, is_native=native, is_browser_installed=browser_installed(),
             is_web_ui=(WEB / "index.html").exists())
    t_start = time.time()
    server = uvicorn.Server(uvicorn.Config(make_app(), host="127.0.0.1", port=port, log_level="warning"))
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
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    webview.create_window("Pigeon", url, width=1200, height=800, min_size=(900, 600))
    webview.start()
    an.track("desktop_app_closed", duration_ms=int((time.time() - t_start) * 1000), is_native=True)
    an.flush(2.0)
    server.should_exit = True
