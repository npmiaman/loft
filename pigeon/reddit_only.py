"""Loft is for Reddit and nothing else. Every connection a profile's browser makes goes through Pigeon's local proxy
(`gateway.py`), which holds it to that, so it holds for the desktop app, the CLI, the Python SDK (`open_profile`), `pigeon exec`
scripts, and Claude through the MCP server.

What is blocked: any connection to a host that isn't Reddit: other sites, third-party ads, trackers, analytics, pixels, fonts,
embeds. Every one would ride the profile's paid residential proxy for nothing. What is allowed: Reddit's own hosts (including its own
ads and event tracking, so the account's traffic still looks like a normal browser's), the captcha providers a login or post can need
(their whole hosts: the gateway sees host names, not paths), the model API and this machine. So "Continue with Google/Apple" can't
open and logins go by username and password. `PIGEON_ALLOW_HOSTS` (comma-separated) adds hosts if Reddit starts needing a new third
party; `PIGEON_BLOCK_VIDEO=0` lets Reddit video play; `PIGEON_IMAGES=lite` also skips full-size originals (i.redd.it, previews stay).

The filtering is NOT done with a Playwright request route: a route makes Playwright switch the browser's HTTP cache off, and then every
page re-downloads Reddit's scripts over the proxy."""
from __future__ import annotations

from typing import Callable
from urllib.parse import urlsplit

from .compat import env

REDDIT_DOMAINS = ("reddit.com", "redd.it", "redditmedia.com", "redditstatic.com")
LOCAL_SCHEMES = ("about", "data", "blob", "moz-extension", "chrome-extension")
# Third parties a Reddit page can really need. Host suffix -> required path prefix ("" = any path). google.com and gstatic.com are
# allowed only for their reCAPTCHA paths, so Google search, Tag Manager and Analytics stay blocked.
THIRD_PARTY_ALLOWED = {
    "www.google.com": "/recaptcha/", "www.gstatic.com": "/recaptcha/", "recaptcha.net": "",
    "hcaptcha.com": "", "challenges.cloudflare.com": "",
    "deepseek.com": "",  # the model API (also sent direct, see engine.DIRECT_HOSTS)
}
# Host suffixes the gateway lets through besides Reddit (see allowed_host).
CAPTCHA_HOSTS = ("www.google.com", "www.gstatic.com", "recaptcha.net", "hcaptcha.com", "challenges.cloudflare.com")
MODEL_HOSTS = ("deepseek.com",)
FULL_IMAGE_HOSTS = ("i.redd.it",)
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")
VIDEO_HOSTS = ("v.redd.it", "packaged-media.redd.it")
VIDEO_EXTS = (".mp4", ".m3u8", ".m4s", ".mpd", ".ts", ".webm")


class NotReddit(ValueError):
    """Something asked Loft to open a site that isn't Reddit."""


def is_reddit_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in REDDIT_DOMAINS)


def is_reddit_url(url: str) -> bool:
    """True for an http(s) URL on a Reddit host. Relative or scheme-less input is not a Reddit URL."""
    try:
        u = urlsplit((url or "").strip())
    except ValueError:
        return False
    return u.scheme in ("http", "https") and is_reddit_host(u.hostname or "") and not u.username  # no user@host tricks


def allowed_navigation(url: str) -> bool:
    scheme = urlsplit(url).scheme.lower()
    return scheme in LOCAL_SCHEMES or is_reddit_url(url)


def _extra_hosts() -> tuple[str, ...]:
    return tuple(h.strip().lower().lstrip(".") for h in (env("ALLOW_HOSTS", "") or "").split(",") if h.strip())


def _host_match(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith("." + suffix)


def allowed_request(url: str) -> bool:
    """Whether a profile's browser may fetch this URL at all (any request, not just page loads)."""
    try:
        u = urlsplit((url or "").strip())
    except ValueError:
        return False
    scheme = u.scheme.lower()
    if scheme in LOCAL_SCHEMES:
        return True
    if scheme not in ("http", "https", "ws", "wss"):
        return False
    host = (u.hostname or "").lower().rstrip(".")
    if is_reddit_host(host) or host in LOCAL_HOSTS:
        return True
    path = u.path or "/"
    for suffix, prefix in THIRD_PARTY_ALLOWED.items():
        if _host_match(host, suffix) and path.startswith(prefix):
            return True
    return any(_host_match(host, h) for h in _extra_hosts())


def _flag(name: str, default: str) -> bool:
    return (env(name, default) or default).strip().lower() not in ("0", "false", "no", "off")


def allowed_host(host: str, *, block_video: bool | None = None, images: str | None = None) -> bool:
    """Whether the gateway may open a connection to this host for a profile's browser."""
    host = (host or "").lower().rstrip(".").strip("[]")
    if not host:
        return False
    if host in LOCAL_HOSTS or host == "::1":
        return True
    if is_reddit_host(host):
        if (block_video if block_video is not None else _flag("BLOCK_VIDEO", "1")) and any(_host_match(host, h) for h in VIDEO_HOSTS):
            return False
        if (images or env("IMAGES", "full") or "full").strip().lower() == "lite" and any(_host_match(host, h) for h in FULL_IMAGE_HOSTS):
            return False
        return True
    return any(_host_match(host, h) for h in (*CAPTCHA_HOSTS, *MODEL_HOSTS, *_extra_hosts()))


def check_start_url(url: str | None) -> str:
    """Validate a profile's start page: empty (Reddit's front page) or a Reddit URL. Raises ValueError otherwise."""
    url = (url or "").strip()
    if url and not is_reddit_url(url):
        raise NotReddit(f"Loft only opens Reddit. The start page must be on reddit.com, not {url[:80]!r}.")
    return url


def is_heavy_video_request(req) -> bool:
    """True for video/audio streams (especially v.redd.it HLS/DASH segments) that burn residential proxy MBs."""
    rtype = (getattr(req, "resource_type", "") or "").lower()
    if rtype == "media":
        return True
    try:
        u = urlsplit((getattr(req, "url", "") or "").strip())
    except ValueError:
        return False
    host = (u.hostname or "").lower().rstrip(".")
    path = (u.path or "").lower()
    if any(host == h or host.endswith("." + h) for h in VIDEO_HOSTS):
        return rtype in ("", "fetch", "xhr", "other", "media") or path.endswith(VIDEO_EXTS) or "/dash" in path or "/hls" in path
    return False


def _video_blocking_on(override: bool | None) -> bool:
    if override is not None:
        return bool(override)
    return (env("BLOCK_VIDEO", "1") or "1").strip().lower() not in ("0", "false", "no", "off")


def install_guard(context, log: Callable[[str], None] = print, *, block_video: bool | None = None) -> None:
    """Expose what the profile's gateway route blocked. The blocking itself happens in the gateway (see the module docstring):
    nothing here touches `context.route`, which would turn the browser cache off."""
    route = getattr(context, "pigeon_gateway", None)
    context.pigeon_blocked_hosts = route.blocked if route is not None else set()  # type: ignore[attr-defined]
