"""`pigeon setup` and `pigeon connect-claude`: put Pigeon in someone's OWN Claude, with everything on their own machine.

Nothing here runs on a server: the browser (Camoufox) opens on their computer, visibly, each profile through its own proxy, with the Pigeon
extension loaded, and Claude drives it through `pigeon mcp` (stdio) started by Claude itself. Only the team server (accounts, shared limits,
who was already contacted) is shared, and it never sees decrypted profiles.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

SERVER_NAME = "pigeon"


def pigeon_command() -> list[str]:
    """How Claude should start this program: the absolute interpreter (or the frozen desktop binary), so it works from any folder."""
    from .desktop import self_cmd
    return self_cmd()


def mcp_args(no_send: bool = False) -> list[str]:
    return ["mcp"] + (["--no-send"] if no_send else [])


def desktop_config_path(system: str | None = None, home: Path | None = None, env: dict | None = None) -> Path | None:
    """Claude Desktop's config file on this OS (None where Claude Desktop doesn't exist)."""
    system, home, env = system or platform.system(), home or Path.home(), os.environ if env is None else env
    if system == "Darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if system == "Windows":
        return Path(env.get("APPDATA") or home / "AppData" / "Roaming") / "Claude" / "claude_desktop_config.json"
    return None


def add_to_claude_desktop(path: Path, cmd: list[str], args: list[str]) -> str:
    """Add (or update) Pigeon in Claude Desktop's config, keeping every other server and setting. Backs the file up before the first change."""
    cfg: dict = {}
    if path.exists():
        try:
            cfg = json.loads(path.read_text() or "{}")
        except json.JSONDecodeError:
            return f"Claude Desktop's config at {path} isn't valid JSON, so I left it alone. Fix it, or add Pigeon by hand: {json.dumps({'command': cmd[0], 'args': cmd[1:] + args})}"
    entry = {"command": cmd[0], "args": cmd[1:] + args}
    servers = cfg.setdefault("mcpServers", {})
    if servers.get(SERVER_NAME) == entry:
        return "Claude Desktop: already set up"
    if path.exists():
        backup = path.with_name(path.name + ".pigeon-backup")
        if not backup.exists():
            shutil.copy2(path, backup)
    servers[SERVER_NAME] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n")
    tmp.replace(path)
    return "Claude Desktop: added Pigeon (restart Claude Desktop to load it)"


def add_to_claude_code(cmd: list[str], args: list[str], run: Callable = subprocess.run, claude: str | None = None) -> str:
    """Register Pigeon with Claude Code for this user (all projects). Replaces an older Pigeon entry so the command is always current."""
    claude = claude or shutil.which("claude")
    if not claude:
        return "Claude Code: not found (skip, or install it and run `pigeon connect-claude` again)"
    run([claude, "mcp", "remove", SERVER_NAME, "--scope", "user"], capture_output=True, text=True)
    r = run([claude, "mcp", "add", "--scope", "user", SERVER_NAME, "--", *cmd, *args], capture_output=True, text=True)
    if r.returncode != 0:
        return f"Claude Code: couldn't add Pigeon ({(r.stderr or r.stdout or '').strip()[:200]})"
    return "Claude Code: added Pigeon (check with /mcp)"


def connect_claude(no_send: bool = False, code: bool = True, desktop: bool = True, *, run: Callable = subprocess.run,
                   desktop_path: Path | None = None, claude: str | None = None) -> list[str]:
    cmd, args = pigeon_command(), mcp_args(no_send)
    out = []
    if code:
        out.append(add_to_claude_code(cmd, args, run=run, claude=claude))
    if desktop:
        p = desktop_path or desktop_config_path()
        out.append(add_to_claude_desktop(p, cmd, args) if p else "Claude Desktop: not available on this OS")
    return out


def sign_in(server: str, email: str, password: str, *, register: bool = False, invite: str | None = None, name: str = "") -> str:
    """Sign this computer in to the team server, the way the app's own sign-in does (it remembers the team). Returns the server."""
    from .client import Client, load_config, save_config
    server = server.rstrip("/")
    c = Client(server=server, token="", persist=True)
    out = c.register(email, password, name, invite) if register else c.login(email, password)
    cfg = load_config()
    if out.get("team_id"):
        cfg["team"] = out["team_id"]
    save_config(cfg)
    return server


def ensure_team(name: str = "My team") -> str | None:
    """Profiles live in a team. Someone who signed up on their own has none yet: make one. Someone invited already has theirs, so
    nothing is created then. Returns the new team's name, or None."""
    from .client import Client, load_config, save_config
    c = Client(persist=True)
    teams = c.me().get("teams") or []
    cfg = load_config()
    if teams:
        if cfg.get("team") not in [t["id"] for t in teams]:
            cfg["team"] = teams[0]["id"]
            save_config(cfg)
        return None
    t = c.create_team(name)
    cfg = load_config()
    cfg["team"] = t["id"]
    save_config(cfg)
    return name


def setup(no_send: bool = False, code: bool = True, desktop: bool = True, fetch_browser: bool = True, *,
          server: str = "", email: str = "", password: str = "", register: bool = False, invite: str | None = None,
          team_name: str = "My team", log: Callable[[str], None] = print, run: Callable = subprocess.run,
          ask_password: Callable[[str], str] | None = None) -> int:
    """Everything a new person needs, in order; each step says what it did or what to do, and a failing step doesn't stop the rest."""
    from . import extension
    from .client import load_config
    from .desktop import browser_installed, self_cmd
    problems = 0

    if browser_installed():
        log("✓ browser: Camoufox is installed")
    elif not fetch_browser:
        log("✗ browser: Camoufox isn't installed. Run `pigeon fetch-browser` (about 1.3 GB)."); problems += 1
    else:
        log("… browser: downloading Camoufox (about 1.3 GB, one time)")
        r = run(self_cmd("fetch-browser"))
        if r.returncode == 0 and browser_installed():
            log("✓ browser: Camoufox installed")
        else:
            log("✗ browser: the download failed. Run `pigeon fetch-browser` and try again."); problems += 1

    try:
        st = extension.status()
        if not st["installed"]:
            st = extension.install()
        log(f"✓ extension: the Pigeon extension v{st.get('version')} is installed; every profile loads it")
    except Exception as e:
        log(f"✗ extension: {getattr(e, 'detail', None) or e}"); problems += 1

    cfg = load_config()
    if not cfg.get("token") and server and email:
        if not password:
            import getpass
            password = (ask_password or getpass.getpass)(f"Pigeon password for {email}: ")
        try:
            sign_in(server, email, password, register=register, invite=invite)
            log(f"✓ account: {'created and ' if register else ''}signed in as {email}")
        except Exception as e:
            log(f"✗ account: couldn't sign in as {email} at {server}: {getattr(e, 'detail', None) or e}"); problems += 1
        cfg = load_config()
        just_signed_in = bool(cfg.get("token"))
    else:
        just_signed_in = False
    if cfg.get("token"):
        if not just_signed_in:
            log(f"✓ account: signed in to {cfg.get('server')}")
        try:
            made = ensure_team(team_name)
            if made:
                log(f"✓ team: created {made!r} (you're its owner; invite teammates with `pigeon invite`)")
        except Exception as e:
            log(f"✗ team: {getattr(e, 'detail', None) or e}"); problems += 1
    else:
        if not (server and email):
            log("✗ account: not signed in. Run `pigeon setup --server https://<your Pigeon server> --email you@company.com`"
                " (add `--register --invite CODE` with the invite your team sent)."); problems += 1

    for line in connect_claude(no_send, code, desktop, run=run):
        ok = "added" in line or "already" in line
        log(("✓ " if ok else "• ") + line)

    log("")
    log("Next: open Claude and say \"list my Pigeon profiles\". The browser opens on this computer, on the profile's proxy;"
        " Pigeon starts its own background app when Claude first needs it.")
    return 1 if problems else 0
