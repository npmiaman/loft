"""The Pigeon extension (Firefox build) as something Loft installs once and loads into every profile.

Creating a profile needs it installed first: the extension is what puts the Pigeon panel and agent in the browser, so a profile
without it is a browser with nothing to do. `status()` says where things stand, `install()` puts it in place, `require()` is the gate."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from .client import HOME, PigeonError

MARK = ".pigeon-installed.json"
REPO_EXT = Path(__file__).resolve().parent.parent / "extension"  # the extension's source, inside this repo


def home() -> Path:
    return Path(os.environ.get("PIGEON_EXTENSION_HOME") or HOME / "extension")


def gate_on() -> bool:
    """The gate is on unless PIGEON_EXTENSION_GATE=off (for CI and the test-suite, never for people)."""
    return os.environ.get("PIGEON_EXTENSION_GATE", "on").lower() != "off"


def _manifest(d: Path) -> dict:
    try:
        return json.loads((d / "manifest.json").read_text())
    except (OSError, ValueError):
        return {}


def source() -> Path | None:
    """A built Firefox extension we can install from: PIGEON_EXTENSION_SRC, packaged assets, or the repo's own build."""
    for c in (os.environ.get("PIGEON_EXTENSION_SRC"), Path(__file__).parent / "ext_assets", REPO_EXT / ".output" / "firefox-mv3"):
        if c and (Path(c) / "manifest.json").exists():
            return Path(c)
    return None


def status() -> dict:
    d = home()
    m = _manifest(d)
    installed = bool(m) and (d / MARK).exists()
    return {"installed": installed, "version": m.get("version") if installed else None, "path": str(d) if installed else None,
            "required": gate_on(),  # False only with PIGEON_EXTENSION_GATE=off (CI, tests): then nothing is blocked on it
            "can_install": bool(source()) or (REPO_EXT / "package.json").exists() and bool(shutil.which("npm"))}


def installed_build() -> str:
    """The build id of the extension installed right now ('' if none): what running copies compare themselves with."""
    try:
        return str(json.loads((home() / "loft.json").read_text()).get("build") or "")
    except (OSError, ValueError):
        return ""


def ext_token() -> str:
    """The extension's own key to Loft: it can only list and delete profiles (/ext/*), never what Loft's main API key can (cookies, runs,
    starting browsers). Kept in Loft's config; written into the installed extension's loft.json, which web pages can't read."""
    import secrets
    from .client import load_config, save_config
    cfg = load_config()
    if not cfg.get("ext_token"):
        cfg["ext_token"] = "pext_" + secrets.token_urlsafe(24)
        save_config(cfg)
    return cfg["ext_token"]


def install(build_if_missing: bool = True, app_url: str | None = None) -> dict:
    src = source()
    if not src and build_if_missing and (REPO_EXT / "package.json").exists() and shutil.which("npm"):
        try:
            subprocess.run(["npm", "run", "build:firefox"], cwd=REPO_EXT, check=True, capture_output=True, timeout=300)
        except (subprocess.SubprocessError, OSError) as e:
            raise PigeonError(500, f"Building the Pigeon extension failed: {str(e)[:200]}")
        src = source()
    if not src:
        raise PigeonError(500, "No Pigeon extension build found. Run `npm install && npm run build:firefox` in loft/extension, "
                               "or set PIGEON_EXTENSION_SRC to a built firefox-mv3 folder.")
    dst = home()
    tmp = dst.with_name(dst.name + ".new")
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(src, tmp)
    (tmp / MARK).write_text(json.dumps({"at": time.time(), "from": str(src), "version": _manifest(tmp).get("version")}))
    # Tells the extension it is running inside a Loft profile (its pages read it with fetch(getURL('loft.json'))): there, the browser's traffic
    # rides the account's proxy, so it won't fetch the product website itself (the agent does that, direct). A store install has no such file.
    # It also says where Loft is and carries the extension's own narrow key (list and delete profiles only, see ext_token).
    # "build" is new on every install: a running extension compares it with Loft's current one and reloads itself when they differ.
    (tmp / "loft.json").write_text(json.dumps({"loft": True, "app": (app_url or os.environ.get("PIGEON_APP_URL") or "http://127.0.0.1:4410").rstrip("/"),
                                               "token": ext_token(), "build": f"{_manifest(tmp).get('version')}-{int(time.time() * 1000)}"}))
    shutil.rmtree(dst, ignore_errors=True)
    tmp.replace(dst)
    return status()


def require() -> None:
    """The gate for creating a profile. Raises a 412 whose detail says what to do."""
    if gate_on() and not status()["installed"]:
        raise PigeonError(412, "Install the Pigeon extension first: `pigeon extension install` (or the Install button when adding an account). "
                               "Every profile loads it, and a new profile can't be created without it.")


def addons() -> list[str]:
    """What to pass Camoufox so the profile loads the extension."""
    s = status()
    return [s["path"]] if s["installed"] else []
