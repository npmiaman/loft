"""Product analytics (PostHog), the Python side of docs/ANALYTICS.md.

Off unless POSTHOG_KEY is set, and then still off if PIGEON_TELEMETRY=0 or `telemetry: false` is in the app's config.json. When off,
nothing is queued and no network call is made.

Every property goes through `scrub()` first: content text, secrets, proxy details, cookies, keys and Reddit usernames are dropped by
key name, URLs lose their userinfo and query string, long strings are cut. Send counts, lengths and booleans instead of text, and
`hash_id()` (a salted SHA-256) when two accounts must be told apart.

Transport: a background daemon thread batches to `{host}/batch/` every 5 s or 50 events through `netguard.direct_client()`, so a
profile proxy or an HTTP_PROXY in the environment never sees it. Nothing here raises or blocks the caller; past 10 000 queued events
new ones are dropped.

Under pytest (PYTEST_CURRENT_TEST) or with PIGEON_TELEMETRY_TEST=1, events go to the in-memory list `captured` instead of the network
(still only when a key is set and telemetry is on). `use_network()` switches a test back to the real batcher."""
from __future__ import annotations

import atexit
import functools
import hashlib
import json
import os
import platform
import re
import sys
import threading
import time
import traceback
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit, urlunsplit

DEFAULT_HOST = "https://us.i.posthog.com"
# Pigeon's PostHog project. A project key (phc_) is write-only and made to ship in clients. POSTHOG_KEY overrides it; set it
# to an empty string to turn analytics off.
DEFAULT_KEY = "phc_Cw4bveTq7dzh8JLymRKChaihrDSQqXtoaNXGRdrFDA78"
FLUSH_EVERY = 5.0
BATCH_SIZE = 50
MAX_QUEUE = 10_000
MAX_INGEST = 200
MAX_STR = 200

# The contract's scrubber rule, identical on every surface.
FORBIDDEN = re.compile(r"(pass|secret|token|cookie|proxy_url|proxy$|key$|apikey|api_key|auth|fingerprint|invite|passphrase|text|body|"
                       r"content|message$|prompt|draft|html|username|email_body)", re.I)
ALLOW_SUFFIX = ("_count", "_len", "_ms")
ALLOW_PREFIX = ("has_", "is_")
# This surface's explicit allow-list: PostHog's own keys, and error_message (whose value is cleaned by _clean_error).
ALLOW_KEYS = {"error_message", "$set", "$set_once", "$groups", "$group_type", "$group_key", "$group_set", "$anon_distinct_id",
              "$current_url", "$pathname", "$host", "$referrer", "$screen_name", "$exception_list", "$exception_type",
              "$exception_message", "$exception_level", "$exception_source", "$lib", "$lib_version", "$session_id", "$window_id",
              "$process_person_profile", "$insert_id"}
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+", re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

_lock = threading.RLock()
_queue: deque = deque()
_wake = threading.Event()
_worker: Optional[threading.Thread] = None
_state: dict[str, Any] = {"surface": None, "super": {}, "distinct_id": None, "groups": {}, "file": None, "cfg": (None, None)}
captured: list[dict] = []  # test sink
_sink: Optional[str] = None  # None: decide from the environment; "memory" or "network" when a test forces it


# ------------------------------------------------------------------ switches
def _key() -> Optional[str]:
    return os.environ.get("POSTHOG_KEY", DEFAULT_KEY).strip() or None


def _host() -> str:
    return ((os.environ.get("POSTHOG_HOST") or "").strip() or DEFAULT_HOST).rstrip("/")


def _testing() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST")) or os.environ.get("PIGEON_TELEMETRY_TEST") == "1"


def _home() -> Path:
    try:
        from . import client
        return Path(client.HOME)
    except Exception:
        from .compat import default_dir, env
        return Path(env("HOME") or default_dir(".pigeon-app", ".loft", ("config.json", "profiles"))).expanduser()


def _config_file() -> Path:
    try:
        from . import client
        return Path(client.CONFIG)
    except Exception:
        return _home() / "config.json"


def _config_opt() -> Optional[bool]:
    """`telemetry` from the app's config.json (None when unset). Cached by the file's mtime: this runs on every event."""
    f = _config_file()
    try:
        m = f.stat().st_mtime_ns
    except OSError:
        return None
    mt, val = _state["cfg"]
    if _state.get("cfg_path") == str(f) and mt == m:
        return val
    try:
        v = json.loads(f.read_text()).get("telemetry")
        val = None if v is None else bool(v)
    except Exception:
        val = None
    _state["cfg_path"], _state["cfg"] = str(f), (m, val)
    return val


def enabled() -> bool:
    try:
        if not _key():
            return False
        if os.environ.get("PIGEON_TELEMETRY", "").strip().lower() in ("0", "false", "off", "no"):
            return False
        return _config_opt() is not False
    except Exception:
        return False


def opt(enabled_: bool) -> None:
    """Store the person's choice (`telemetry` in config.json). Turning it off also drops anything still queued."""
    try:
        from .client import load_config, save_config
        cfg = load_config()
        cfg["telemetry"] = bool(enabled_)
        save_config(cfg)
        _state["cfg"] = (None, None)
        if not enabled_:
            with _lock:
                _queue.clear()
    except Exception:
        pass


def notice_seen() -> bool:
    """Whether the person has seen the first-run analytics notice in the dashboard (`telemetry_notice` in config.json).
    Session replay waits for it, so nobody is recorded before being told."""
    try:
        from .client import load_config
        return bool(load_config().get("telemetry_notice"))
    except Exception:
        return False


def mark_notice_seen() -> None:
    try:
        from .client import load_config, save_config
        cfg = load_config()
        cfg["telemetry_notice"] = True
        save_config(cfg)
    except Exception:
        pass


# ------------------------------------------------------------------ identity
def _persist() -> bool:
    return not _testing() or os.environ.get("PIGEON_TELEMETRY_TEST") == "persist"


def _ident() -> dict:
    """{"install_id", "salt", and after a sign-in "distinct_id" and "team"} from telemetry.json, created on first use."""
    with _lock:
        if _state["file"] is not None:
            return _state["file"]
        f = _home() / "telemetry.json"
        d: dict = {}
        if _persist():
            try:
                d = json.loads(f.read_text())
            except Exception:
                d = {}
        changed = False
        if not isinstance(d.get("install_id"), str):
            d["install_id"], changed = str(uuid.uuid4()), True
        if not isinstance(d.get("salt"), str):
            d["salt"], changed = uuid.uuid4().hex, True
        if changed:
            _save_ident(d)
        _state["file"] = d
        return d


def _save_ident(d: dict) -> None:
    if not _persist():
        return
    try:
        f = _home() / "telemetry.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=2))
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(f)
    except Exception:
        pass


def install_id() -> str:
    return _ident()["install_id"]


def distinct_id() -> str:
    return _state["distinct_id"] or _ident().get("distinct_id") or install_id()


def host_hash(server_host: str) -> str:
    h = (urlsplit(server_host).hostname or server_host or "") if "://" in (server_host or "") else (server_host or "")
    return hashlib.sha256(h.strip().lower().encode()).hexdigest()[:12]


def hash_id(value: Any) -> str:
    """A salted SHA-256 of an identifier (a Reddit username, say): stable on this install, meaningless anywhere else."""
    try:
        v = str(value or "").strip().lower().removeprefix("/").removeprefix("u/").strip("/")
        return hashlib.sha256((_ident()["salt"] + ":" + v).encode()).hexdigest()[:16]
    except Exception:
        return ""


def set_surface(name: str) -> None:
    _state["surface"] = name


def set_super(**props) -> None:
    try:
        _state["super"].update(scrub(props))
    except Exception:
        pass


def _app_version() -> str:
    try:
        from importlib.metadata import version
        return version("pigeon")
    except Exception:
        return "0.0.0"


@functools.lru_cache(maxsize=1)
def _static_super() -> dict:
    return {"app_version": _app_version(), "os": {"darwin": "macos"}.get(sys.platform, "windows" if os.name == "nt" else sys.platform),
            "os_version": platform.release(), "python_version": platform.python_version(),
            "env": os.environ.get("PIGEON_ENV") or ("prod" if getattr(sys, "frozen", False) else "dev"), "$lib": "pigeon-python"}


def super_props() -> dict:
    out = dict(_static_super())
    out.update(surface=_state["surface"] or "python", install_id=install_id())
    team = _state["groups"].get("team") or _ident().get("team")
    if team:
        out["$groups"] = {"team": team}
    out.update(_state["super"])
    return out


def identify(user_id: Any, server_host: str, person: Optional[dict] = None) -> None:
    """After a sign-in: from now on events belong to `u:<user id>@<server host hash>`, merged with this install's anonymous id."""
    try:
        if not enabled() or user_id is None:
            return
        hh = host_hash(server_host)
        did = f"u:{user_id}@{hh}"
        d = _ident()
        anon = install_id()
        first = d.get("distinct_id") != did
        _state["distinct_id"] = did
        if first:
            d["distinct_id"] = did
            _save_ident(d)
        props = dict(person or {})
        props.setdefault("server_host_hash", hh)
        _enqueue("$identify", {"$anon_distinct_id": anon, "$set": scrub(props),
                               "$set_once": {"first_seen_surface": _state["surface"] or "python"}})
    except Exception:
        pass


def reset() -> None:
    """Signed out: back to the anonymous install id, no team."""
    try:
        d = _ident()
        d.pop("distinct_id", None)
        d.pop("team", None)
        _save_ident(d)
        _state["distinct_id"] = None
        _state["groups"] = {}
        _state["super"].pop("team_id", None)
    except Exception:
        pass


def group(team_id: Any, server_host: str, props: Optional[dict] = None) -> None:
    try:
        if not enabled() or team_id is None:
            return
        key = f"team:{team_id}@{host_hash(server_host)}"
        _state["groups"] = {"team": key}
        _state["super"]["team_id"] = team_id
        d = _ident()
        if d.get("team") != key:
            d["team"] = key
            _save_ident(d)
        _enqueue("$groupidentify", {"$group_type": "team", "$group_key": key, "$group_set": scrub(props or {})})
    except Exception:
        pass


# ------------------------------------------------------------------ scrubbing
def _allowed(k: str) -> bool:
    return k in ALLOW_KEYS or k.endswith(ALLOW_SUFFIX) or k.startswith(ALLOW_PREFIX)


def clean_url(s: str) -> str:
    try:
        u = urlsplit(s)
        host = u.hostname or ""
        if u.port:
            host = f"{host}:{u.port}"
        return urlunsplit((u.scheme, host, u.path, "", ""))
    except Exception:
        return ""


def _strip_urls(s: str) -> str:
    return _URL.sub(lambda m: clean_url(m.group(0)), s) if "://" in s else s


def _clean_str(s: str) -> str:
    s = _strip_urls(s)
    return s if len(s) <= MAX_STR else s[:MAX_STR]


def _clean_error(s: Any) -> str:
    """An error message: URLs lose userinfo and query first (so `user:pw@host` is never mistaken for an email), then emails go."""
    return _clean_str(_EMAIL.sub("<email>", _strip_urls(str(s or ""))))


def _value(v: Any, depth: int) -> Any:
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str):
        return _clean_str(v)
    if isinstance(v, dict):
        return scrub(v, depth + 1) if depth < 4 else None
    if isinstance(v, (list, tuple, set)):
        return [_value(x, depth + 1) for x in list(v)[:100]] if depth < 4 else None
    return _clean_str(str(v))


def scrub(props: Optional[dict], depth: int = 0) -> dict:
    out: dict = {}
    if not isinstance(props, dict):
        return out
    for k, v in props.items():
        try:
            k = str(k)
            if FORBIDDEN.search(k) and not _allowed(k):
                continue
            if k in ("error_message", "$exception_message"):
                out[k] = _clean_error(v)
                continue
            out[k] = _value(v, depth)
        except Exception:
            continue
    return out


# ------------------------------------------------------------------ capture
def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _enqueue(event: str, props: dict, timestamp: Optional[str] = None, distinct: Optional[str] = None) -> None:
    p = super_props()
    p.update(props)
    did = distinct or distinct_id()
    p["distinct_id"] = did
    item = {"event": event, "properties": p, "distinct_id": did, "timestamp": timestamp or _now()}
    if _mode() == "memory":
        with _lock:
            captured.append(item)
        return
    with _lock:
        if len(_queue) >= MAX_QUEUE:
            return
        _queue.append(item)
        n = len(_queue)
    _ensure_worker()
    if n >= BATCH_SIZE:
        _wake.set()


def track(event: str, **props) -> None:
    """Record one event. Never raises; does nothing when analytics is off. A `distinct_id` property attributes it to that person
    instead of this install (the team server, acting for many people, uses it)."""
    try:
        if not enabled():
            return
        did = props.pop("distinct_id", None)
        _enqueue(str(event)[:MAX_STR], scrub(props), distinct=str(did) if did else None)
    except Exception:
        pass


def capture_exception(exc: BaseException, **props) -> None:
    """An error, by class and where it happened. The message is cleaned (URLs, emails) and cut; locals and traceback text never leave."""
    try:
        if not enabled():
            return
        kind = type(exc).__name__
        frame = {}
        tb = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
        if tb:
            last = tb[-1]
            frame = {"filename": os.path.basename(last.filename), "lineno": last.lineno, "function": last.name}
        msg = _clean_error(exc)
        p = scrub(props)
        p.update({"error_kind": kind, "error_message": msg, "$exception_type": kind, "$exception_message": msg,
                  "$exception_list": [{"type": kind, "value": msg, "mechanism": {"handled": True, "type": "generic"},
                                       "stacktrace": {"type": "raw", "frames": [frame] if frame else []}}]})
        _enqueue("$exception", p)
    except Exception:
        pass


def error_kind(exc: BaseException) -> str:
    """A short code for a failure: the HTTP status for an HTTP-ish error, else the exception's class name."""
    st = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    return f"{type(exc).__name__}:{st}" if isinstance(st, int) else type(exc).__name__


class timed:
    """`with timed("x", a=1) as t: ... t.set(n=3)` or `@timed("x")`: one event with ok, duration_ms and, on failure, error_kind.
    Never swallows the caller's exception."""

    def __init__(self, event: str, **props):
        self.event, self.props, self.t0 = event, props, 0.0

    def set(self, **props) -> None:
        self.props.update(props)

    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, et, ev, tb):
        try:
            p = dict(self.props)
            p.setdefault("ok", et is None)
            p["duration_ms"] = int((time.perf_counter() - self.t0) * 1000)
            if ev is not None and not isinstance(ev, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                p.setdefault("error_kind", error_kind(ev))
            track(self.event, **p)
        except Exception:
            pass
        return False

    def __call__(self, fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            with timed(self.event, **self.props):
                return fn(*a, **kw)
        return wrapper


def config_for_client(person: Optional[dict] = None) -> dict:
    """What a page needs to start posthog-js (GET /api/telemetry/config)."""
    on = enabled()
    seen = notice_seen()
    try:
        sp = super_props()
        groups = sp.pop("$groups", {}) or {}
        sp.pop("$lib", None)
        return {"enabled": on, "key": _key() if on else None, "host": _host(), "distinct_id": distinct_id(), "install_id": install_id(),
                "person": scrub(person or {}), "groups": groups, "super": sp, "notice_seen": seen, "replay": seen}
    except Exception:
        return {"enabled": False, "key": None, "host": _host(), "distinct_id": "", "install_id": "", "person": {}, "groups": {},
                "super": {}, "notice_seen": seen, "replay": False}


def ingest(events: Any) -> int:
    """Events from a page or the extension (POST /api/telemetry): scrubbed again here, stamped with this app's identity, forwarded."""
    if not enabled() or not isinstance(events, list):
        return 0
    n = 0
    for e in events[:MAX_INGEST]:
        try:
            if not isinstance(e, dict) or not isinstance(e.get("event"), str) or not e["event"].strip():
                continue
            props = scrub(e.get("properties") or {})
            for k in ("distinct_id", "install_id", "$groups"):
                props.pop(k, None)  # identity is this app's, never the caller's
            ts = e.get("timestamp")
            if not (isinstance(ts, str) and len(ts) <= 40 and re.match(r"^\d{4}-\d\d-\d\d[T ][\d:.]+(Z|[+-]\d\d:?\d\d)?$", ts)):
                ts = None
            _enqueue(e["event"].strip()[:MAX_STR], props, ts)
            n += 1
        except Exception:
            continue
    return n


# ------------------------------------------------------------------ transport
def _mode() -> str:
    if _sink:
        return _sink
    return "memory" if _testing() else "network"


def use_network() -> None:
    """Tests: send to the real batcher (pointed at a fake PostHog via POSTHOG_HOST) instead of `captured`."""
    global _sink
    _sink = "network"


def use_memory() -> None:
    global _sink
    _sink = "memory"


def _reset_for_tests() -> None:
    global _sink
    _sink = None
    with _lock:
        _queue.clear()
        captured.clear()
        _state.update(surface=None, super={}, distinct_id=None, groups={}, file=None, cfg=(None, None))


def _ensure_worker() -> None:
    global _worker
    with _lock:
        if _worker is not None and _worker.is_alive():
            return
        _worker = threading.Thread(target=_run, name="pigeon-analytics", daemon=True)
        _worker.start()


def _run() -> None:
    while True:
        _wake.wait(FLUSH_EVERY)
        _wake.clear()
        try:
            _send_all(timeout=10.0)
        except Exception:
            pass


_send_lock = threading.Lock()


def _send_all(timeout: float) -> None:
    with _send_lock:
        while True:
            with _lock:
                if not _queue:
                    return
                batch = [_queue.popleft() for _ in range(min(BATCH_SIZE, len(_queue)))]
            key = _key()
            if not key:
                return
            try:
                from .netguard import direct_client
                with direct_client(timeout=timeout) as c:
                    c.post(_host() + "/batch/", json={"api_key": key, "batch": batch})
            except Exception:
                return  # dropped: analytics never retries into a hot loop


def flush(timeout: float = 3.0) -> None:
    """Send what is queued now, waiting at most `timeout` seconds."""
    try:
        if _mode() == "memory":
            return
        with _lock:
            if not _queue:
                return
        t = threading.Thread(target=_send_all, args=(timeout,), daemon=True)
        t.start()
        t.join(timeout)
    except Exception:
        pass


atexit.register(lambda: flush(2.0))
