"""pigeon CLI: server, runner, account, team, profile, cookie, bundle, template and automation commands."""
from __future__ import annotations

import argparse
import os
import getpass
import json
import runpy
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from .compat import default_dir, env
from . import names
from .client import Client, PigeonError, load_config, save_config
from .reddit_only import NotReddit


class BadInput(ValueError):
    """User input we can't use (CLI prints it, the desktop API returns 400)."""


def parse_proxy(url: str | None) -> dict | None:
    """http://user:pass@host:port | socks5://host:port -> Playwright proxy dict."""
    if not url:
        return None
    url = url.strip()
    parts = url.split(":")
    if "://" not in url and "@" not in url and len(parts) == 4:  # host:port:user:pass, the way many providers hand them out
        from urllib.parse import quote
        url = f"http://{quote(parts[2], safe='')}:{quote(parts[3], safe='')}@{parts[0]}:{parts[1]}"
    try:
        u = urlsplit(url if "://" in url else "http://" + url)
        ok = bool(u.hostname and u.port)
    except ValueError:
        ok = False
    if not ok:  # never repeat the value back: it may carry a password
        raise BadInput("That proxy isn't in a form I can read. Use scheme://user:pass@host:port (http, https or socks5), or host:port:user:pass.")
    out = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
    if u.username:
        from urllib.parse import unquote
        out["username"] = unquote(u.username)  # credentials arrive URL-encoded (an @ or : in a password must be)
        out["password"] = unquote(u.password or "")
    return out


def proxy_url(p: dict | None) -> str:
    if not p:
        return ""
    if p.get("username"):
        scheme, rest = p["server"].split("://", 1)
        return f"{scheme}://{p['username']}:{p.get('password', '')}@{rest}"
    return p["server"]


def read_proxies(path: str | None) -> list[dict] | None:
    if not path:
        return None
    lines = [l.strip() for l in Path(path).read_text(encoding="utf-8-sig").splitlines() if l.strip() and not l.startswith("#")]
    return [parse_proxy(l) for l in lines] or None


def _team(c: Client, cfg: dict, override: int | None = None) -> int:
    if override:
        return override
    if cfg.get("team"):
        return cfg["team"]
    teams = c.me()["teams"]
    if not teams:
        raise SystemExit("you are in no team: `pigeon team create NAME` or `pigeon join CODE`")
    cfg = load_config()
    cfg["team"] = teams[0]["id"]
    save_config(cfg)
    return cfg["team"]


def _set_team(tid: int) -> None:
    cfg = load_config()
    cfg["team"] = tid
    save_config(cfg)


def _uid(c: Client, tid: int, email: str) -> int:
    for m in c.members(tid):
        if m["email"] == email.lower():
            return m["id"]
    raise SystemExit(f"{email} is not in this team")


def _runner(c: Client, tid: int, name: str | None) -> dict:
    rs = c.runners(tid)
    if not rs:
        raise SystemExit("no cloud runners: an admin adds one with `pigeon runner add NAME URL KEY`")
    if name:
        for r in rs:
            if r["name"] == name:
                return r
        raise SystemExit(f"no runner named {name}")
    return rs[0]


def _names_to_ids(args, c: Client, cfg: dict) -> None:
    """Every profile argument may be a name ("Titru1") or an id: turn names into ids before any command runs."""
    if args.cmd in ("team", "teams", "whoami", "join", "register", "login"):
        return
    one, many = getattr(args, "id", None), getattr(args, "ids", None)
    if not names.needs_lookup(one, many):
        args.id = None if one is None else names.resolve(one, [])
        if many is not None:
            args.ids = [names.resolve(x, []) for x in many]
        return
    profs = c.profiles(_team(c, cfg, getattr(args, "team", None)))
    try:
        if one is not None:
            args.id = names.resolve(one, profs)
        if many is not None:
            args.ids = [names.resolve(x, profs) for x in many]
    except names.NoSuchProfile as e:
        raise SystemExit(str(e))


def _print_profiles(ps: list) -> None:
    if not ps:
        print("no profiles")
        return
    # the name comes first: it's what every command takes (`pigeon run Titru1`). The id still works and stays at the end.
    print(f"{'NAME':24} {'OS':8} {'CANVAS':6} {'VER':>4}  {'ACCESS':6} {'PROXY':28} {'ID':>4}  STATUS")
    for p in sorted(ps, key=lambda p: p["name"].casefold()):
        run = f"running: {p['running']['by']} @ {p['running']['device']}" if p["running"] else ""
        proxy = (p["proxy"] or {}).get("server", "-")
        print(f"{p['name'][:24]:24} {p['os']:8} {p.get('canvas', 'noise'):6} {p['version']:>4}  "
              f"{p['access']:6} {proxy[:28]:28} {p['id']:>4}  {run}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pigeon", description="Team browser profiles on Camoufox")
    ap.add_argument("--team", type=int, help="team id (default: saved/first team)")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("server", help="run the cloud server")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=4400)
    s.add_argument("--data", default=None, help="data dir (default ~/.pigeon-server)")
    s.add_argument("--db", help="postgresql://user:pass@host/db (default: SQLite in the data dir)")
    s.add_argument("--blobs", help="s3://bucket/prefix (default: files in the data dir; PIGEON_S3_ENDPOINT for non-AWS)")
    s.add_argument("--tls-cert")
    s.add_argument("--tls-key")
    s.add_argument("--self-signed", metavar="HOSTS", help="comma-separated names/IPs for a generated cert")
    s.add_argument("--insecure", action="store_true", help="allow plain HTTP on a non-loopback address")

    a = sub.add_parser("app", help="open the desktop app")
    a.add_argument("--port", type=int, default=4410)
    a.add_argument("--browser", action="store_true", help="use your browser instead of a native window")
    a.add_argument("--no-window", action="store_true", help="serve only (automation API), open nothing")

    for name in ("register", "login"):
        x = sub.add_parser(name)
        x.add_argument("email")
        x.add_argument("--server")
        x.add_argument("--ca", help="CA/cert PEM to trust for a self-signed server")
        if name == "register":
            x.add_argument("--name", default="")
            x.add_argument("--invite")
    sub.add_parser("whoami")
    sub.add_parser("teams")
    t = sub.add_parser("team", help="team create NAME | team use ID")
    t.add_argument("action", choices=["create", "use"])
    t.add_argument("value")
    i = sub.add_parser("invite")
    i.add_argument("--role", default="member", choices=["member", "admin"])
    j = sub.add_parser("join")
    j.add_argument("code")
    sub.add_parser("members")
    r = sub.add_parser("role")
    r.add_argument("email")
    r.add_argument("role", choices=["owner", "admin", "member"])
    k = sub.add_parser("kick")
    k.add_argument("email")
    au = sub.add_parser("audit")
    au.add_argument("-n", type=int, default=40)

    sub.add_parser("ls")
    n = sub.add_parser("new", help="create a profile with a fresh stable fingerprint")
    n.add_argument("name")
    n.add_argument("--os", default=None, choices=["windows", "macos", "linux"],
                   help="default: this machine's OS, which can use real canvas + real fonts (passes Pixelscan)")
    n.add_argument("--proxy", help="scheme://user:pass@host:port")
    n.add_argument("--start-url", default=None)
    n.add_argument("--notes", default="")
    n.add_argument("--tag", action="append", default=None)
    n.add_argument("--canvas", choices=["noise", "real"], default=None)
    n.add_argument("--template", help="template name to start from")
    b = sub.add_parser("bulk", help="create many profiles")
    b.add_argument("count", type=int)
    b.add_argument("--name", default="Profile {n}", help="name pattern, {n} = number")
    b.add_argument("--start", type=int, default=1)
    b.add_argument("--os", default=None, choices=["windows", "macos", "linux"])
    b.add_argument("--proxies", help="file with one proxy URL per line, assigned round-robin")
    b.add_argument("--tag", action="append", default=[])
    b.add_argument("--start-url", default="")
    e = sub.add_parser("edit")
    e.add_argument("id", metavar="PROFILE", help="profile name or id")
    e.add_argument("--name")
    e.add_argument("--proxy")
    e.add_argument("--no-proxy", action="store_true")
    e.add_argument("--start-url")
    e.add_argument("--notes")
    e.add_argument("--canvas", choices=["noise", "real"])
    run = sub.add_parser("run", help="launch a profile; syncs back when you close it")
    run.add_argument("id", metavar="PROFILE", help="profile name or id")
    run.add_argument("--headless", action="store_true")
    run.add_argument("--url", default=None, help="open this page instead of the profile's start page")
    ex = sub.add_parser("exec", help="run a Python automation script against a profile (gets `context`)")
    ex.add_argument("id", metavar="PROFILE", help="profile name or id")
    ex.add_argument("script")
    ex.add_argument("--headless", action="store_true")
    sh = sub.add_parser("share")
    sh.add_argument("id", metavar="PROFILE", help="profile name or id")
    sh.add_argument("email")
    sh.add_argument("--level", default="run", choices=["run", "edit"])
    us = sub.add_parser("unshare")
    us.add_argument("id", metavar="PROFILE", help="profile name or id")
    us.add_argument("email")
    ul = sub.add_parser("unlock", help="admin: force-release a stuck run lock")
    ul.add_argument("id", metavar="PROFILE", help="profile name or id")
    d = sub.add_parser("rm")
    d.add_argument("id", metavar="PROFILE", help="profile name or id")
    v = sub.add_parser("versions")
    v.add_argument("id", metavar="PROFILE", help="profile name or id")

    ck = sub.add_parser("cookies", help="cookies import ID FILE | cookies export ID [FILE]")
    ck.add_argument("action", choices=["import", "export"])
    ck.add_argument("id", metavar="PROFILE", help="profile name or id")
    ck.add_argument("file", nargs="?")
    xp = sub.add_parser("export", help="export a profile to a .pigeonprofile bundle")
    xp.add_argument("id", metavar="PROFILE", help="profile name or id")
    xp.add_argument("file")
    xp.add_argument("--no-passphrase", action="store_true", help="write it unencrypted (contains cookies!)")
    ip = sub.add_parser("import", help="import a .pigeonprofile bundle as a new profile")
    ip.add_argument("file")
    ip.add_argument("--name")

    bk = sub.add_parser("backup", help="admin: encrypted backup of the whole team to a file")
    bk.add_argument("file")
    rs = sub.add_parser("restore", help="restore a team backup into the current team (adds profiles)")
    rs.add_argument("file")
    sub.add_parser("overview", help="admin dashboard: counts, storage, who's running, key health")

    tp = sub.add_parser("template", help="template ls | add NAME [opts] | rm ID")
    tp.add_argument("action", choices=["ls", "add", "rm"])
    tp.add_argument("value", nargs="?")
    tp.add_argument("--os", choices=["windows", "macos", "linux"], default="windows")
    tp.add_argument("--proxy")
    tp.add_argument("--start-url", default="")
    tp.add_argument("--tag", action="append", default=[])
    tp.add_argument("--canvas", choices=["noise", "real"], default="noise")

    rn = sub.add_parser("runner", help="runner serve | add NAME URL KEY | ls | rm ID")
    rn.add_argument("action", choices=["serve", "add", "ls", "rm"])
    rn.add_argument("args", nargs="*")
    rn.add_argument("--host", default="127.0.0.1")
    rn.add_argument("--port", type=int, default=4420)
    rn.add_argument("--key", help="runner API key (serve); generated if omitted")
    rn.add_argument("--tls-cert")
    rn.add_argument("--tls-key")
    rn.add_argument("--self-signed", metavar="HOSTS")
    rn.add_argument("--insecure", action="store_true")
    cr = sub.add_parser("cloud", help="run a profile on a cloud runner and print the viewer link")
    cr.add_argument("id", metavar="PROFILE", help="profile name or id")
    cr.add_argument("--runner")

    sub.add_parser("rotate-key", help="admin: new team key, re-encrypt everything, re-key remaining members")
    sub.add_parser("apikey", help="show the local automation API key (desktop app /v1)")
    ex_ = sub.add_parser("extension", help="the Pigeon extension every profile loads: status | install")
    ex_.add_argument("action", nargs="?", default="status", choices=["status", "install"])
    mc = sub.add_parser("mcp", help="run Pigeon as an MCP server (stdio) so Claude can run profiles and supervise the agent")
    mc.add_argument("--allow-governor", action="store_true", help="let Claude change the daily cap, active hours and pacing (off by default)")
    mc.add_argument("--require-proxy", action="store_true", help="refuse to run any job on a profile that isn't confirmed to be on a proxy")
    mc.add_argument("--no-send", action="store_true", help="leave out every tool that contacts people (send_lead, post_comment, dm/full runs)")
    mc.add_argument("--http", action="store_true", help="serve over HTTP (Streamable HTTP at /mcp) instead of stdio, for a Loft that runs on a server; needs PIGEON_MCP_TOKEN")
    mc.add_argument("--host", default="127.0.0.1", help="--http: address to listen on (default 127.0.0.1: put Caddy in front for TLS)")
    mc.add_argument("--port", type=int, default=4430, help="--http: port (default 4430)")
    mc.add_argument("--public-host", action="append", default=[], metavar="DOMAIN", help="--http: the domain Caddy serves (repeatable); other Host headers are refused")
    mc.add_argument("--insecure", action="store_true", help="--http: allow a non-loopback address (only if something else already terminates TLS)")
    mc.add_argument("--allow-direct-ip", action="store_true", help="--http: let profiles run without a proxy (a server's own IP is a datacenter IP: Reddit distrusts it)")
    sub.add_parser("mcp-token", help="print a new random token for `pigeon mcp --http`")
    br = sub.add_parser("bridge", help="connect this machine's local Loft + Camoufox browsers to a hosted MCP server (Option B)")
    br.add_argument("url", nargs="?", default=os.environ.get("PIGEON_REMOTE_URL") or "", help="hosted MCP URL, e.g. https://mcp.trypigeon.in")
    br.add_argument("--app-url", default="http://127.0.0.1:4410/v1", help="local Loft /v1 URL (default http://127.0.0.1:4410/v1)")
    br.add_argument("--name", default=None, help="optional name for this browser node (defaults to hostname)")
    br.add_argument("--unique-ip", action="store_true", help="refuse to start a local browser if another active one shares its proxy or exit IP")
    st = sub.add_parser("setup", help="set up Pigeon on this computer for your own Claude: browser, extension, sign-in check, and add it to Claude Code / Claude Desktop")
    st.add_argument("--no-send", action="store_true", help="register Pigeon read-and-draft only (Claude can't send)")
    st.add_argument("--skip-browser", action="store_true", help="don't download Camoufox now")
    st.add_argument("--server", default="", help="your team's Pigeon server, e.g. https://pigeon.example.com (signs you in if you aren't)")
    st.add_argument("--email", default="", help="your Pigeon account (the password is asked for, or read from PIGEON_PASSWORD)")
    st.add_argument("--register", action="store_true", help="create the account instead of signing in (with --invite from your team)")
    st.add_argument("--invite")
    st.add_argument("--team", default="My team", help="name for your team if you don't have one yet (an invite already gives you one)")
    cc = sub.add_parser("connect-claude", help="add Pigeon to Claude Code and Claude Desktop (local, stdio)")
    cc.add_argument("--no-send", action="store_true")
    cc.add_argument("--only", choices=["code", "desktop"])
    sub.add_parser("host-init", help="first-boot setup of a Loft that runs on a server: owner account, team, Pigeon extension (deploy/host)")
    sub.add_parser("fetch-browser", help="download the Camoufox browser (~1.3 GB)")
    from .agent.cli import register as register_pigeon
    register_pigeon(sub)
    return ap


def _serve(app, host, port, cert, key, self_signed, insecure, data_dir: Path):
    import uvicorn
    from .tls import check_bind, fingerprint, self_signed as make_cert
    if self_signed:
        cert, key = map(str, make_cert(data_dir / "tls", [h.strip() for h in self_signed.split(",")]))
        print(f"self-signed cert: {cert}\n  sha256 {fingerprint(Path(cert))}\n  clients: --ca {cert}")
    check_bind(host, bool(cert), insecure)
    uvicorn.run(app, host=host, port=port, ssl_certfile=cert, ssl_keyfile=key)


def main(argv=None) -> None:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.cmd is None:  # double-clicked desktop build
        args = ap.parse_args(["app"])
    cfg = load_config()

    if args.cmd == "server":
        from .server import create_app
        data = Path(args.data or default_dir(".pigeon-server", ".loft-server")).expanduser()
        _serve(create_app(data, db_url=args.db, blobs_url=args.blobs), args.host, args.port, args.tls_cert, args.tls_key, args.self_signed, args.insecure, data)
        return
    if args.cmd == "app":
        from .desktop import serve
        serve(args.port, native=not args.browser and not args.no_window, open_browser=not args.no_window)
        return
    if args.cmd == "fetch-browser":
        from camoufox.__main__ import cli
        sys.argv = ["camoufox", "fetch"]
        cli()
        return
    if args.cmd == "runner" and args.action == "serve":
        from .runner import create_runner
        key = args.key or secrets.token_urlsafe(24)
        if not args.key:
            print(f"runner key (give to an admin for `pigeon runner add`): {key}")
        _serve(create_runner(key), args.host, args.port, args.tls_cert, args.tls_key, args.self_signed,
               args.insecure, default_dir(".pigeon-runner", ".loft-runner"))
        return
    if args.cmd == "apikey":
        from .desktop import api_key
        print(api_key())
        return
    if args.cmd == "extension":
        from . import extension
        st = extension.install() if args.action == "install" else extension.status()
        print(f"Pigeon extension: {'installed v' + str(st['version']) + ' at ' + st['path'] if st['installed'] else 'NOT installed (run `pigeon extension install`)'}")
        return
    if args.cmd == "setup":
        from .connect import setup
        sys.exit(setup(no_send=args.no_send, fetch_browser=not args.skip_browser, server=args.server, email=args.email,
                       password=os.environ.get("PIGEON_PASSWORD", ""), register=args.register, invite=args.invite, team_name=args.team))
    if args.cmd == "connect-claude":
        from .connect import connect_claude
        for line in connect_claude(no_send=args.no_send, code=args.only in (None, "code"), desktop=args.only in (None, "desktop")):
            print(line)
        return
    if args.cmd == "host-init":
        from .hosting import main as host_init
        sys.exit(host_init())
    if args.cmd == "mcp-token":
        from .mcp_http import new_token
        print(new_token())
        return
    if args.cmd == "bridge":
        from .mcp_http import load_token
        from .relay import serve_bridge
        if not args.url:
            raise SystemExit("Pass the hosted MCP URL, e.g. `pigeon bridge https://mcp.trypigeon.in` (or set PIGEON_REMOTE_URL).")
        if not os.environ.get("PIGEON_MCP_TOKEN") and not os.environ.get("PIGEON_MCP_TOKEN_FILE") and sys.stdin.isatty():
            os.environ["PIGEON_MCP_TOKEN"] = getpass.getpass("Pigeon MCP token: ").strip()
        if args.unique_ip:
            os.environ["PIGEON_UNIQUE_IP"] = "1"
        tok = load_token()
        serve_bridge(args.url, tok, app_base=args.app_url, node_name=args.name)
        return
    if args.cmd == "mcp":
        try:
            if args.http:
                from .mcp_http import serve
                serve(args.host, args.port, send=not args.no_send, allow_governor=args.allow_governor,
                      require_proxy=args.require_proxy or not args.allow_direct_ip, public_hosts=args.public_host, insecure=args.insecure)
                return
            from .mcp_server import run
            run(send=not args.no_send, allow_governor=args.allow_governor, require_proxy=args.require_proxy)
        except ImportError:
            sys.exit("The MCP server needs its extra:  pip install 'pigeon[mcp]'")
        return

    if args.cmd in ("register", "login"):
        server = (args.server or cfg.get("server") or "http://127.0.0.1:4400").rstrip("/")
        c = Client(server=server, token="", persist=True, ca=args.ca)
        pw = getpass.getpass("password: ")
        if args.cmd == "register":
            out = c.register(args.email, pw, args.name, args.invite)
        else:
            out = c.login(args.email, pw)
        cfg = load_config()
        cfg["team"] = out.get("team_id")
        save_config(cfg)
        print(f"signed in to {server} as {args.email}")
        return

    if args.cmd in ("agent", "pigeon") and args.pcmd in ("config", "calendar") and not names.needs_lookup(getattr(args, "ids", None)):
        from .agent.cli import handle  # local only: no sign-in needed (a profile NAME needs the profile list, below)
        return handle(args, None)

    c = Client(persist=True)
    if not c.token:
        raise SystemExit("not signed in: `pigeon login EMAIL --server URL`")
    _names_to_ids(args, c, cfg)

    if args.cmd == "whoami":
        me = c.me()
        print(f"{me['email']} on {c.server}")
        for t in me["teams"]:
            lock = "" if t["id"] in c.keys else "  (key not on this device yet)"
            print(f"  team {t['id']}: {t['name']} ({t['role']}){'  <- current' if t['id'] == cfg.get('team') else ''}{lock}")
        return
    if args.cmd == "teams":
        for t in c.me()["teams"]:
            print(f"{t['id']:>4}  {t['name']}  ({t['role']})")
        return
    if args.cmd == "team":
        tid = c.create_team(args.value)["id"] if args.action == "create" else int(args.value)
        _set_team(tid)
        print(f"current team: {tid}")
        return
    if args.cmd == "join":
        out = c.accept(args.code)
        _set_team(out["team_id"])
        print(f"joined team {out['team_id']} as {out['role']}")
        return
    if args.cmd == "import":
        from .engine import import_bundle
        tid = _team(c, cfg, args.team)
        blob = Path(args.file).read_bytes()
        pw = getpass.getpass("bundle passphrase (empty if none): ") if blob[:4] == b"LFTB" else None
        p = import_bundle(c, tid, blob, pw, args.name)
        print(f"imported as profile {p['id']}: {p['name']} (v{p['version']})")
        return

    if args.cmd in ("agent", "pigeon"):
        from .agent.cli import handle
        return handle(args, c, lambda: _team(c, cfg, args.team))

    tid = _team(c, cfg, args.team)
    if args.cmd == "invite":
        print(f"invite code ({args.role}, 7 days, single use):\n  {c.invite(tid, args.role)['code']}\n"
              f"It contains the team's encryption key: send it privately.")
    elif args.cmd == "members":
        for m in c.members(tid):
            print(f"{m['id']:>4}  {m['email']:30} {m['role']}")
    elif args.cmd == "role":
        c.set_role(tid, _uid(c, tid, args.email), args.role)
        print("ok")
    elif args.cmd == "kick":
        c.remove_member(tid, _uid(c, tid, args.email))
        print("ok. They still hold the current team key: run `pigeon rotate-key` to lock them out.")
    elif args.cmd == "audit":
        for a in c.audit(tid, args.n):
            ts = time.strftime("%Y-%m-%d %H:%M", time.localtime(a["at"]))
            pid = f" #{a['profile_id']}" if a["profile_id"] else ""
            print(f"{ts}  {a['email'] or '-':24} {a['action']}{pid} {a['detail']}")
    elif args.cmd == "ls":
        _print_profiles(c.profiles(tid))
    elif args.cmd == "new":
        from .engine import default_canvas, new_fingerprint
        base: dict = {}
        if args.template:
            match = [t for t in c.templates(tid) if t["name"] == args.template]
            if not match:
                raise SystemExit(f"no template named {args.template}")
            base = match[0]["settings"]
        from . import extension
        from .engine import host_os
        from .reddit_only import check_start_url
        extension.require()
        os_name = args.os or base.get("os") or host_os()
        proxy = parse_proxy(args.proxy) if args.proxy else parse_proxy(base.get("proxy"))
        check_start_url(args.start_url if args.start_url is not None else base.get("start_url", ""))
        p = c.create_profile(tid, name=args.name, os=os_name, proxy=proxy,
                             start_url=args.start_url if args.start_url is not None else base.get("start_url", ""),
                             notes=args.notes, tags=args.tag if args.tag is not None else base.get("tags", []),
                             canvas=args.canvas or base.get("canvas") or default_canvas(os_name),
                             fingerprint=new_fingerprint(os_name))
        print(f"created profile {p['id']}: {p['name']} ({p['os']}, canvas {p['canvas']})")
    elif args.cmd == "bulk":
        from . import extension
        from .engine import bulk_create
        from .engine import host_os
        from .reddit_only import check_start_url
        extension.require()
        check_start_url(args.start_url)
        ps = bulk_create(c, tid, args.count, name=args.name, os_name=args.os or host_os(), proxies=read_proxies(args.proxies),
                         start_n=args.start, tags=args.tag, start_url=args.start_url)
        print(f"created {len(ps)} profiles: {ps[0]['id']}..{ps[-1]['id']}")
    elif args.cmd == "edit":
        fields = {k: v for k, v in dict(name=args.name, start_url=args.start_url, notes=args.notes,
                                        canvas=args.canvas).items() if v is not None}
        if args.no_proxy:
            fields["clear_proxy"] = True
        elif args.proxy:
            fields["proxy"] = parse_proxy(args.proxy)
        _print_profiles([c.patch_profile(args.id, **fields)])
    elif args.cmd == "run":
        from .engine import run_profile
        run_profile(c, args.id, headless=args.headless or env("HEADLESS") == "1", url=args.url)  # env: for servers and tests
    elif args.cmd == "exec":
        from .engine import open_profile
        with open_profile(c, args.id, headless=args.headless) as context:
            runpy.run_path(args.script, init_globals={"context": context, "profile": context.pigeon_info},
                           run_name="__main__")
    elif args.cmd == "share":
        c.share(args.id, _uid(c, tid, args.email), args.level)
        print("ok")
    elif args.cmd == "unshare":
        c.unshare(args.id, _uid(c, tid, args.email))
        print("ok")
    elif args.cmd == "unlock":
        c.unlock(args.id, force=True)
        print("ok")
    elif args.cmd == "rm":
        c.delete_profile(args.id)
        print("ok")
    elif args.cmd == "versions":
        print(json.dumps(c.versions(args.id), indent=2))
    elif args.cmd == "cookies":
        from .engine import export_cookies, import_cookies, parse_cookies
        if args.action == "import":
            if not args.file:
                raise SystemExit("cookies import ID FILE")
            out = import_cookies(c, args.id, parse_cookies(Path(args.file).read_text(encoding="utf-8-sig")))
            print(f"imported {out['cookies']} cookies (synced v{out['version']})")
        else:
            data = json.dumps(export_cookies(c, args.id), indent=2)
            if args.file:
                Path(args.file).write_text(data)
                Path(args.file).chmod(0o600)
                print(f"wrote {args.file}")
            else:
                print(data)
    elif args.cmd == "export":
        from .engine import export_bundle
        pw = None
        if not args.no_passphrase:
            pw = getpass.getpass("passphrase for the bundle: ")
            if pw != getpass.getpass("again: "):
                raise SystemExit("passphrases differ")
        Path(args.file).write_bytes(export_bundle(c, args.id, pw))
        Path(args.file).chmod(0o600)
        print(f"wrote {args.file}")
    elif args.cmd == "template":
        if args.action == "ls":
            for t in c.templates(tid):
                st = dict(t["settings"])
                if st.get("proxy"):
                    st["proxy"] = parse_proxy(st["proxy"])["server"]
                print(f"{t['id']:>4}  {t['name']:20} {json.dumps(st)}")
        elif args.action == "add":
            if not args.value:
                raise SystemExit("template add NAME [--os --proxy --start-url --tag --canvas]")
            parse_proxy(args.proxy)  # validate
            c.add_template(tid, args.value, {"os": args.os, "proxy": args.proxy or "", "start_url": args.start_url,
                                             "tags": args.tag, "canvas": args.canvas})
            print("ok")
        else:
            c.delete_template(int(args.value))
            print("ok")
    elif args.cmd == "runner":
        if args.action == "add":
            if len(args.args) != 3:
                raise SystemExit("runner add NAME URL KEY")
            c.add_runner(tid, *args.args)
            print("ok")
        elif args.action == "ls":
            for r in c.runners(tid):
                print(f"{r['id']:>4}  {r['name']:16} {r['url']}")
        elif args.action == "rm":
            c.delete_runner(int(args.args[0]))
            print("ok")
    elif args.cmd == "rotate-key":
        from .client import rotate_team_key
        pv = c.rotation_preview(tid)
        if pv["running"]:
            raise SystemExit("stop running profiles first: " +
                             ", ".join(f"{r['name']} ({r['device']})" for r in pv["running"]))
        print(f"Rotating the key for team {tid} will:")
        print(f"  - re-encrypt {pv['profiles']} profile(s) and all templates")
        print(f"  - re-key {len(pv['rekey'])} member(s): {', '.join(m['email'] for m in pv['rekey']) or '(none)'}")
        print(f"  - revoke {pv['invites_to_revoke']} unused invite(s)")
        if pv["without_key"]:
            print(f"  - LEAVE WITHOUT ACCESS (no keypair yet): {', '.join(m['email'] for m in pv['without_key'])}")
            print("    (they must be re-invited after rotation)")
        if input("Proceed? [y/N] ").strip().lower() != "y":
            raise SystemExit("aborted")
        out = rotate_team_key(c, tid)
        print(f"done: re-keyed {len(out['rekeyed'])} members; {out['invites_revoked']} unused invites revoked")
        if out["without_key"]:
            print(f"no key for users {out['without_key']}: re-invite them")
    elif args.cmd == "backup":
        from .engine import export_team
        pw = getpass.getpass("backup passphrase: ")
        if pw != getpass.getpass("again: "):
            raise SystemExit("passphrases differ")
        Path(args.file).write_bytes(export_team(c, tid, pw))
        Path(args.file).chmod(0o600)
        print(f"wrote {args.file}")
    elif args.cmd == "restore":
        from .engine import import_team
        pw = getpass.getpass("backup passphrase: ")
        out = import_team(c, tid, Path(args.file).read_bytes(), pw)
        print(f"restored {out['profiles']} profile(s) and {out['templates']} template(s) into team {tid}")
    elif args.cmd == "overview":
        o = c.overview(tid)
        mb = o["bytes"] / (1024 * 1024)
        print(f"Team {tid}  (key epoch {o['key_epoch']}{', ROTATING' if o['rotating'] else ''})")
        print(f"  profiles: {o['profiles']}   members: {o['members']}   open invites: {o['open_invites']}")
        print(f"  storage:  {o['versions']} snapshots, {mb:.1f} MB")
        print(f"  running:  " + (", ".join(f"{r['name']} ({r['email']} @ {r['device']})" for r in o["running"]) or "none"))
        if o["members_without_key"]:
            print(f"  NO KEY:   {', '.join(o['members_without_key'])} (can't open profiles; re-invite)")
        if o["last_rotation"]:
            print(f"  last key rotation: {time.strftime('%Y-%m-%d %H:%M', time.localtime(o['last_rotation']))}")
    elif args.cmd == "cloud":
        from .runner import start_cloud_session
        out = start_cloud_session(c, args.id, _runner(c, tid, args.runner))
        print(f"running in the cloud. Open on any device:\n  {out['view']}\nThe link is the key to this session: "
              f"don't share it.")


def entry() -> None:
    try:
        main()
    except PigeonError as e:
        print(f"error: {e.detail}", file=sys.stderr)
        sys.exit(1)
    except BadInput as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
    except NotReddit as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
    except ModuleNotFoundError as e:
        if e.name and e.name.split(".")[0] in ("camoufox", "pywebview", "webview"):
            print("error: this command needs the browser. Install it with:  pip install 'pigeon[client]'  "
                  "(or 'pigeon[desktop]' for the app).", file=sys.stderr)
            sys.exit(3)
        raise
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    entry()
