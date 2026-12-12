"""Pigeon Model Context Protocol (MCP) Server.

Exposes Pigeon's anti-detect browser engine, persistent profiles, residential proxy routing,
and stealth Reddit automation as standard MCP tools for coding agents (Claude Desktop,
Cursor, Windsurf, Roo Code, Cline, Antigravity, etc.).
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode, urlsplit

from mcp.server.mcpserver import MCPServer

from pigeon.engine import prepare_launch, check_proxy
from pigeon.agent import governor
from pigeon import shared
from pigeon.agent.bridge import Bridge
from pigeon import analytics as an
from pigeon.mcp import INSTRUCTIONS, tracked_tool
from pigeon.netguard import direct_client
from pigeon.reddit_only import install_guard, is_reddit_url
from pigeon.logging_sop import (
    DEFAULT_LOGGING_CONFIG,
    LEGACY_PRESETS,
    LOGGING_PRESETS,
    normalize_logging_config,
    should_log_action,
)

server = MCPServer(
    name="Pigeon Anti-Detect Reddit Automation",
    description="High-stealth Reddit automation with residential proxies and anti-detect browser profiles.",
    instructions=INSTRUCTIONS,
)

REQUIRE_PROXY = False  # `--require-proxy`, and always on over HTTP: a server's own IP is a datacenter IP
SEND_ENABLED = True  # `pigeon mcp --no-send` turns it off: live comments and DMs from the direct tools below are then refused
SUB_RE = re.compile(r"^[A-Za-z0-9_]{2,21}$")
USER_RE = re.compile(r"^[A-Za-z0-9_-]{3,20}$")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def _reddit_or_error(url: str) -> Optional[dict]:
    """Loft only opens Reddit. Returns an error result for anything else, else None."""
    if not is_reddit_url(url):
        return {"ok": False, "error": f"Loft only opens Reddit; {url[:80]!r} isn't a reddit.com URL."}
    return None


def _limits_state(root: Path):
    """The agent's own limits (daily cap with warm-up ramp, active hours, pacing, pauses, who was already contacted), kept in this
    standalone profile's folder, so a live send here is held to exactly what the agent would hold it to."""
    from pigeon.agent.state import State
    return State(root / "pigeon.json")


def _preview_limits(profile_dir: Optional[str], what: str, user: str = "") -> dict:
    """Would a live send be allowed right now? Read-only: nothing is created if the profile folder doesn't exist."""
    root, _, _ = _resolve_paths(profile_dir)
    if not root.exists():
        return {"ok": True, "note": "no limits recorded yet for this profile"}
    st = _limits_state(root)
    if what == "dm" and st.was_contacted(user):
        return {"ok": False, "reason": f"u/{user} was already messaged from this account"}
    g = governor.check_dm(st) if what == "dm" else governor.check_comment(st)
    out = {"ok": g["ok"], "reason": g.get("reason", "")}
    try:
        out["shared"] = shared.usage(shared.brain(_get_profile_info(profile_dir)))  # the pool all accounts draw from
    except Exception as e:
        out["shared"] = {"shared": False, "note": f"not checked: {e}"}
    return out


def _sending() -> bool:
    """Live sends from the direct tools: on for the server and for this request (over HTTP a client may ask for read-only)."""
    from pigeon.mcp import REQUEST_NO_SEND
    return SEND_ENABLED and not REQUEST_NO_SEND.get()


def _proxy_gate(info: dict) -> Optional[dict]:
    """With --require-proxy, a direct tool won't open a browser for a profile that has no proxy (it would use this machine's own IP)."""
    if REQUIRE_PROXY and not info.get("proxy"):
        return {"ok": False, "error": "This server was started with --require-proxy and this profile has no proxy, so it would use the machine's own IP. "
                                      "Give the profile a proxy in Loft (proxy_open_loft), then try again."}
    return None


def _no_send() -> dict:
    return {"ok": False, "error": "This server was started with --no-send, so live comments and DMs are refused (dry_run=True still works)."}

DEFAULT_PROFILE_DIR = Path("reddit_session_data").resolve()


def _resolve_paths(profile_dir: Optional[str] = None) -> tuple[Path, Path, Path]:
    root = Path(profile_dir).resolve() if profile_dir else DEFAULT_PROFILE_DIR
    meta_file = root / "profile_meta.json"
    user_data = root / "browser_data"
    return root, meta_file, user_data


def _get_profile_info(profile_dir: Optional[str] = None) -> dict:
    _, meta_file, _ = _resolve_paths(profile_dir)
    if not meta_file.exists():
        raise FileNotFoundError(f"Profile metadata not found at {meta_file}")
    return json.loads(meta_file.read_text(encoding="utf-8"))


# ==============================================================================
# MCP Tools
# ==============================================================================

@server.tool()
@tracked_tool
def get_profile_status(profile_dir: Optional[str] = None) -> dict:
    """Inspects the persistent profile, active proxy status, and exit identity.

    Args:
        profile_dir: Optional path to profile directory (defaults to reddit_session_data).
    """
    root, meta_file, user_data = _resolve_paths(profile_dir)
    if not meta_file.exists():
        return {"ok": False, "error": f"Profile not found at {root}"}

    info = json.loads(meta_file.read_text(encoding="utf-8"))
    proxy_chk = check_proxy(info.get("proxy", {})) if info.get("proxy") else {"ok": False, "error": "No proxy configured"}

    cookies_sqlite = user_data / "cookies.sqlite"
    has_cookies = cookies_sqlite.exists()

    sop_cfg = info.get("logging_config") or DEFAULT_LOGGING_CONFIG

    return {
        "ok": True,
        "profile_dir": str(root),
        "proxy": {
            "server": info.get("proxy", {}).get("server"),
            "working": proxy_chk.get("ok", False),
            "exit_ip": proxy_chk.get("ip"),
            "latency_ms": proxy_chk.get("ms"),
        },
        "fingerprint": {
            "browser": info.get("fingerprint", {}).get("browser", "Firefox"),
            "os": info.get("os", "windows"),
            "screen": info.get("fingerprint", {}).get("screen", {}),
        },
        "session": {
            "cookies_present": has_cookies,
            "browser_data_dir": str(user_data),
        },
        "logging_sop": {
            "preset": sop_cfg.get("preset", "standard"),
            "actions_logged": [k for k, v in sop_cfg.get("actions", {}).items() if v],
        }
    }


@server.tool()
@tracked_tool
def browse_reddit_feed(subreddit: str = "webdev", sort: str = "hot", max_posts: int = 10, profile_dir: Optional[str] = None) -> dict:
    """Browses a subreddit feed using the anti-detect browser and extracts candidate posts.

    Args:
        subreddit: Name of the subreddit without 'r/' (e.g. 'webdev', 'technology', 'AskReddit').
        sort: Sort mode ('hot', 'new', 'top').
        max_posts: Maximum number of posts to scan (default 10).
        profile_dir: Optional custom profile directory.
    """
    from camoufox.sync_api import Camoufox

    if not SUB_RE.match(subreddit or "") or sort not in ("hot", "new", "top", "rising"):
        return {"ok": False, "error": "subreddit must be a bare subreddit name (letters, digits, _) and sort one of hot/new/top/rising."}
    root, _, user_data = _resolve_paths(profile_dir)
    info = _get_profile_info(profile_dir)
    if (gate := _proxy_gate(info)):
        return gate
    opts = prepare_launch(info, user_data, headless=True)
    target_url = f"https://www.reddit.com/r/{subreddit}/{sort}/"

    with Camoufox(**opts) as context:
        install_guard(context, lambda m: None)  # Reddit only, like every Loft browser
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(35000)
        page.goto(target_url, wait_until="domcontentloaded")
        time.sleep(4)

        bridge = Bridge(page, pace=1.0)
        bridge.ensure()

        browse_res = bridge.cmd({"cmd": "browse", "maxPosts": max_posts, "seconds": 15})
        posts = browse_res.get("posts", [])

        # Log via SOP
        sop_cfg = info.get("logging_config") or DEFAULT_LOGGING_CONFIG
        should_log_action(sop_cfg, "browse")

        return {
            "ok": True,
            "subreddit": subreddit,
            "sort": sort,
            "url": target_url,
            "post_count": len(posts),
            "posts": posts
        }


@server.tool()
@tracked_tool
def read_reddit_thread(url: str, dwell_seconds: int = 12, profile_dir: Optional[str] = None) -> dict:
    """Reads a Reddit discussion thread with human dwell time, returning post content and top comments.

    Args:
        url: Full thread URL or permalink.
        dwell_seconds: Seconds to dwell on thread to simulate natural reading (default 12).
        profile_dir: Optional custom profile directory.
    """
    from camoufox.sync_api import Camoufox

    if (bad := _reddit_or_error(url)):
        return bad
    root, _, user_data = _resolve_paths(profile_dir)
    info = _get_profile_info(profile_dir)
    if (gate := _proxy_gate(info)):
        return gate
    opts = prepare_launch(info, user_data, headless=True)

    with Camoufox(**opts) as context:
        install_guard(context, lambda m: None)  # Reddit only, like every Loft browser
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(35000)
        page.goto(url, wait_until="domcontentloaded")
        time.sleep(4)

        bridge = Bridge(page, pace=1.0)
        bridge.ensure()

        read_res = bridge.cmd({"cmd": "readPost"})
        time.sleep(min(dwell_seconds, 60))

        sop_cfg = info.get("logging_config") or DEFAULT_LOGGING_CONFIG
        should_log_action(sop_cfg, "read")

        return {
            "ok": True,
            "url": url,
            "thread": read_res
        }


@server.tool()
@tracked_tool
def post_reddit_comment(thread_url: str, comment_text: str, dry_run: bool = True, profile_dir: Optional[str] = None) -> dict:
    """Publishes a comment to a Reddit thread with anti-detect typing pacing and captures proof.

    Args:
        thread_url: URL of the target Reddit thread.
        comment_text: The comment content to post.
        dry_run: When True (default), simulates the action and returns a preview without posting.
                 Set to False to execute the real live comment.
        profile_dir: Optional custom profile directory.
    """
    if (bad := _reddit_or_error(thread_url)):
        return bad
    if not dry_run and not _sending():
        return _no_send()
    if dry_run:
        return {
            "ok": True,
            "mode": "dry_run",
            "preview": {
                "target_thread": thread_url,
                "comment_length": len(comment_text),
                "paragraphs": len(comment_text.split("\n\n")),
                "comment_text": comment_text,
            },
            "limits": _preview_limits(profile_dir, "comment"),
            "notice": "Call with dry_run=False to execute live comment on Reddit."
        }

    root, _, _ = _resolve_paths(profile_dir)
    held = governor.check_comment(_limits_state(root))
    if not held["ok"]:
        return {"ok": False, "error": f"Held by the account's limits: {held['reason']}."}
    info = _get_profile_info(profile_dir)
    # the team's shared pool (all accounts) and one-comment-per-thread, exactly as the agent is held to it
    team = shared.brain(info)
    claim, why = shared.claim(team, "comment", thread_url, subreddit=shared.subreddit_of(thread_url), title="", body=comment_text, url=thread_url)
    if why:
        return {"ok": False, "error": why}
    try:
        res = _live_comment(thread_url, comment_text, profile_dir)
    except BaseException as e:
        shared.finish(team, claim, False, str(e))
        raise
    shared.finish(team, claim, bool(res.get("ok")), str(res.get("error", "")))
    return res


def _live_comment(thread_url: str, comment_text: str, profile_dir: Optional[str]) -> dict:
    from camoufox.sync_api import Camoufox

    root, _, user_data = _resolve_paths(profile_dir)
    limits = _limits_state(root)
    info = _get_profile_info(profile_dir)
    if (gate := _proxy_gate(info)):
        return gate
    opts = prepare_launch(info, user_data, headless=True)

    with Camoufox(**opts) as context:
        install_guard(context, lambda m: None)  # Reddit only, like every Loft browser
        page = context.pages[0] if context.pages else context.new_page()
        page.set_viewport_size({"width": 1400, "height": 950})
        page.set_default_timeout(35000)

        page.goto(thread_url, wait_until="domcontentloaded")
        time.sleep(5)

        # Dismiss cookies
        page.evaluate("""() => {
            const b = Array.from(document.querySelectorAll('button')).find(el => /accept all|reject optional/i.test(el.innerText));
            if (b) b.click();
        }""")
        time.sleep(1)

        # Trigger composer
        rect = page.evaluate("""() => {
            const el = document.querySelector('comment-composer-host faceplate-textarea-input[data-testid="trigger-button"]');
            if (el) {
                el.scrollIntoView({ block: 'center' });
                const r = el.getBoundingClientRect();
                return { x: r.x, y: r.y, w: r.width, h: r.height };
            }
            return null;
        }""")
        if not rect:
            return {"ok": False, "error": "Comment trigger button not found on page"}

        page.mouse.click(rect['x'] + rect['w'] / 2, rect['y'] + rect['h'] / 2)
        time.sleep(2)

        # Type comment paragraphs
        paragraphs = comment_text.split("\n\n")
        for i, para in enumerate(paragraphs):
            page.keyboard.type(para, delay=16)
            if i < len(paragraphs) - 1:
                page.keyboard.press("Shift+Enter")
                page.keyboard.press("Shift+Enter")
                time.sleep(0.3)

        time.sleep(1.5)
        draft_img = str(root / "mcp_comment_draft.png")
        page.screenshot(path=draft_img)

        # Submit
        submit_btn = page.locator('comment-composer-host button:has-text("Comment"), shreddit-composer button:has-text("Comment")').first
        submit_btn.wait_for(state="visible", timeout=6000)
        time.sleep(1)
        submit_btn.click()
        time.sleep(7)

        posted_img = str(root / "mcp_comment_posted.png")
        page.screenshot(path=posted_img)

        # Check DOM for verification
        verified = page.evaluate("""(snippet) => {
            const comments = Array.from(document.querySelectorAll('shreddit-comment'));
            const matched = comments.find(c => c.innerText && c.innerText.includes(snippet));
            return {
                bodyContainsText: document.body.innerText.includes(snippet),
                matchedAuthor: matched ? matched.getAttribute('author') : null,
                totalComments: comments.length
            };
        }""", comment_text[:50])

        governor.record_comment(limits)
        sop_cfg = info.get("logging_config") or DEFAULT_LOGGING_CONFIG
        should_log_action(sop_cfg, "comment")

        return {
            "ok": True,
            "thread_url": thread_url,
            "verified": verified,
            "proof_screenshots": {
                "draft": draft_img,
                "posted": posted_img
            }
        }


@server.tool()
@tracked_tool
def send_reddit_dm(recipient: str, message: str, dry_run: bool = True, profile_dir: Optional[str] = None) -> dict:
    """Sends a direct message to a Reddit user via Chat with delivery verification.

    Args:
        recipient: Reddit username without 'u/' (e.g. 'Curious-Mind9401').
        message: The message body to send.
        dry_run: When True (default), validates the profile without sending.
                 Set to False to send the message.
        profile_dir: Optional custom profile directory.
    """
    clean_user = recipient.replace("u/", "").strip()
    if not USER_RE.match(clean_user):
        return {"ok": False, "error": f"{recipient!r} isn't a Reddit username."}
    if not dry_run and not _sending():
        return _no_send()
    if dry_run:
        return {
            "ok": True,
            "mode": "dry_run",
            "preview": {
                "recipient": clean_user,
                "message": message,
                "char_count": len(message)
            },
            "limits": _preview_limits(profile_dir, "dm", clean_user),
            "notice": "Call with dry_run=False to dispatch live message on Reddit."
        }

    root, _, _ = _resolve_paths(profile_dir)
    limits = _limits_state(root)
    if limits.was_contacted(clean_user):
        return {"ok": False, "error": f"u/{clean_user} was already messaged from this account. Not messaging them twice."}
    held = governor.check_dm(limits)
    if not held["ok"]:
        return {"ok": False, "error": f"Held by the account's limits: {held['reason']}.", "wait_seconds": held.get("wait")}
    info = _get_profile_info(profile_dir)
    # the team's shared pool (all accounts) and "nobody on the team messaged them already", exactly as the agent is held to it
    team = shared.brain(info)
    claim, why = shared.claim(team, "dm", clean_user, subreddit="", title="", body=message)
    if why:
        return {"ok": False, "error": why}
    try:
        res = _live_dm(clean_user, message, profile_dir)
    except BaseException as e:
        shared.finish(team, claim, False, str(e))
        raise
    shared.finish(team, claim, bool(res.get("ok")), str(res.get("error", "")))
    return res


def _live_dm(clean_user: str, message: str, profile_dir: Optional[str]) -> dict:
    from camoufox.sync_api import Camoufox

    root, _, user_data = _resolve_paths(profile_dir)
    limits = _limits_state(root)
    info = _get_profile_info(profile_dir)
    if (gate := _proxy_gate(info)):
        return gate
    opts = prepare_launch(info, user_data, headless=True)

    with Camoufox(**opts) as context:
        install_guard(context, lambda m: None)  # Reddit only, like every Loft browser
        page = context.pages[0] if context.pages else context.new_page()
        page.set_viewport_size({"width": 1400, "height": 950})
        page.set_default_timeout(35000)

        # 1. First visit profile to obtain direct chat endpoint
        profile_url = f"https://www.reddit.com/user/{clean_user}/"
        page.goto(profile_url, wait_until="domcontentloaded")
        time.sleep(5)

        chat_btn = page.locator('a:has-text("Start Chat"), [aria-label="Open chat"]').first
        if not chat_btn.is_visible(timeout=5000):
            return {"ok": False, "error": f"Chat is not enabled or available for user u/{clean_user}"}

        chat_href = chat_btn.get_attribute("href")
        chat_url = chat_href if chat_href and chat_href.startswith("http") else f"https://chat.reddit.com"

        page.goto(chat_url, wait_until="domcontentloaded")
        time.sleep(6)

        # Dismiss cookies
        page.evaluate("""() => {
            const b = Array.from(document.querySelectorAll('button')).find(el => /accept all|reject optional/i.test(el.innerText));
            if (b) b.click();
        }""")
        time.sleep(1)

        # Focus shadow DOM textarea
        page.evaluate("""() => {
            function deepQueryAll(selector, root = document) {
                const out = [];
                const walk = (node) => {
                    out.push(...Array.from(node.querySelectorAll(selector)));
                    for (const el of Array.from(node.querySelectorAll('*'))) {
                        if (el.shadowRoot) walk(el.shadowRoot);
                    }
                };
                if (root instanceof Element && root.shadowRoot) walk(root.shadowRoot);
                walk(root);
                return out;
            }
            const area = deepQueryAll('textarea').find(t => {
                const r = t.getBoundingClientRect();
                return r.width > 200 && r.height > 10;
            });
            if (area) {
                area.focus();
                area.click();
            }
        }""")
        time.sleep(1)

        page.keyboard.type(message, delay=18)
        time.sleep(1.5)

        draft_img = str(root / "mcp_dm_draft.png")
        page.screenshot(path=draft_img)

        # Send
        page.keyboard.press("Enter")
        time.sleep(5)

        sent_img = str(root / "mcp_dm_sent.png")
        page.screenshot(path=sent_img)

        verified = page.evaluate("""(snippet) => {
            function deepQueryAll(selector, root = document) {
                const out = [];
                const walk = (node) => {
                    out.push(...Array.from(node.querySelectorAll(selector)));
                    for (const el of Array.from(node.querySelectorAll('*'))) {
                        if (el.shadowRoot) walk(el.shadowRoot);
                    }
                };
                if (root instanceof Element && root.shadowRoot) walk(root.shadowRoot);
                walk(root);
                return out;
            }
            return deepQueryAll('*').some(el => (el.innerText || '').includes(snippet));
        }""", message)

        governor.record_dm(limits)  # typed and sent: it counts against the cap whether or not delivery could be verified
        limits.contacted[clean_user.lower()] = time.time()
        limits.save()
        sop_cfg = info.get("logging_config") or DEFAULT_LOGGING_CONFIG
        should_log_action(sop_cfg, "dm")

        return {
            "ok": True,
            "recipient": clean_user,
            "message": message,
            "delivered": verified,
            "proof_screenshots": {
                "draft": draft_img,
                "sent": sent_img
            }
        }


@server.tool()
@tracked_tool
def configure_logging_sop(preset: str = "standard", custom_config: Optional[dict] = None, profile_dir: Optional[str] = None) -> dict:
    """Updates the Agency Logging SOP policy (standard, full, safety_only, stealth, custom).

    Args:
        preset: One of 'standard', 'full', 'safety_only', 'stealth', 'custom'.
        custom_config: Optional dict of category toggles if preset is 'custom'.
        profile_dir: Optional custom profile directory.
    """
    root, meta_file, _ = _resolve_paths(profile_dir)
    info = _get_profile_info(profile_dir)

    preset = LEGACY_PRESETS.get(preset, preset)  # "stealth" was renamed "minimal": an old name keeps working
    if preset != "custom" and preset in LOGGING_PRESETS:
        new_cfg = LOGGING_PRESETS[preset]
    elif custom_config:
        new_cfg = normalize_logging_config({**custom_config, "preset": "custom"})
    else:
        new_cfg = DEFAULT_LOGGING_CONFIG

    info["logging_config"] = new_cfg
    meta_file.write_text(json.dumps(info, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "active_preset": new_cfg.get("preset"),
        "config": new_cfg
    }


@server.tool()
@tracked_tool
def get_proof_screenshot(image_path: str) -> dict:
    """Loads a captured proof screenshot file and returns its base64 data for multimodal agent inspection.

    Args:
        image_path: Absolute or relative path to the image.
    """
    p = Path(image_path).resolve()
    inside = any(p.is_relative_to(r) for r in (DEFAULT_PROFILE_DIR, Path.cwd().resolve()))
    if p.suffix.lower() not in IMAGE_SUFFIXES or not inside:
        return {"ok": False, "error": "Only image files (png/jpg/webp/gif) inside the profile folder or the working directory can be read."}
    if not p.exists() or not p.is_file():
        return {"ok": False, "error": f"Screenshot file not found at {p}"}

    data = p.read_bytes()
    b64 = base64.b64encode(data).decode("utf-8")
    return {
        "ok": True,
        "path": str(p),
        "size_bytes": len(data),
        "format": p.suffix.lstrip("."),
        "base64": b64
    }


def _public_reddit_url(subreddit: str, url: str, sort: str, query: str, limit: int) -> tuple[str | None, dict | None]:
    lim = max(1, min(int(limit or 10), 25))
    if url:
        if (bad := _reddit_or_error(url)):
            return None, bad
        u = urlsplit(url.strip())
        path = (u.path or "/").rstrip("/")
        if not path.endswith(".json"):
            path = f"{path}.json"
        return f"https://www.reddit.com{path}?{urlencode({'limit': lim, 'raw_json': 1})}", None
    if not SUB_RE.match(subreddit or "") or sort not in ("hot", "new", "top", "rising"):
        return None, {"ok": False, "error": "Pass either a reddit.com url or a valid subreddit + sort (hot/new/top/rising)."}
    if query.strip():
        qs = urlencode({"q": query.strip(), "restrict_sr": 1, "sort": "new", "limit": lim, "raw_json": 1})
        return f"https://www.reddit.com/r/{subreddit}/search.json?{qs}", None
    return f"https://www.reddit.com/r/{subreddit}/{sort}.json?{urlencode({'limit': lim, 'raw_json': 1})}", None


def _parse_public_listing(data: Any, limit: int) -> dict:
    if isinstance(data, list) and data:
        p = ((data[0].get("data") or {}).get("children") or [{}])[0].get("data") or {}
        raw_comments = (data[1].get("data") or {}).get("children") or [] if len(data) > 1 else []
        comments = [{"author": c["data"].get("author"), "body": (c["data"].get("body") or "")[:1200], "score": c["data"].get("score")}
                    for c in raw_comments[:limit] if isinstance(c, dict) and c.get("kind") == "t1"]
        return {"kind": "thread", "post": {"title": p.get("title"), "author": p.get("author"), "subreddit": p.get("subreddit"),
                                           "selftext": (p.get("selftext") or "")[:4000], "url": p.get("permalink"), "score": p.get("score")},
                "comments": comments}
    children = ((data.get("data") or {}).get("children") or []) if isinstance(data, dict) else []
    posts = [{"id": c["data"].get("id"), "title": c["data"].get("title"), "author": c["data"].get("author"),
              "subreddit": c["data"].get("subreddit"), "permalink": c["data"].get("permalink"),
              "body": (c["data"].get("selftext") or "")[:1000], "score": c["data"].get("score"),
              "num_comments": c["data"].get("num_comments"), "created_utc": c["data"].get("created_utc")}
             for c in children[:limit] if isinstance(c, dict) and isinstance(c.get("data"), dict)]
    return {"kind": "feed", "post_count": len(posts), "posts": posts}


@server.tool()
@tracked_tool
def read_public_reddit(subreddit: str = "", url: str = "", sort: str = "hot", query: str = "", limit: int = 10) -> dict:
    """Reads public Reddit feeds, searches, or threads off-proxy via Reddit JSON (0 residential proxy bytes used).

    Args:
        subreddit: Subreddit name without 'r/' (used when url is omitted).
        url: Full reddit.com thread or subreddit URL.
        sort: Feed sort ('hot', 'new', 'top', 'rising') when browsing a subreddit.
        query: Optional search query inside the subreddit.
        limit: Max posts or top-level comments to return (1-25, default 10).
    """
    target, err = _public_reddit_url(subreddit, url, sort, query, limit)
    if err:
        return err
    try:
        with direct_client(timeout=15.0, headers={"User-Agent": "Mozilla/5.0 (compatible; PigeonResearch/1.0)"}) as c:
            r = c.get(target)
        if r.status_code != 200:
            return {"ok": False, "status": r.status_code, "url": target,
                    "error": f"Public Reddit JSON returned HTTP {r.status_code}; fall back to browse_reddit_feed or read_reddit_thread."}
        return {"ok": True, "url": target, "proxy_bytes": 0, **_parse_public_listing(r.json(), max(1, min(int(limit or 10), 25)))}
    except Exception as e:
        return {"ok": False, "url": target, "error": f"Public Reddit read failed: {e}"}


def configure(send: bool = True, allow_governor: bool = False, require_proxy: bool = False) -> None:
    """Mount the orchestrator tools (profiles, fleet, review queue, any op/job) on this server and set its limits."""
    global SEND_ENABLED, REQUIRE_PROXY
    from pigeon.mcp import Backend, register
    SEND_ENABLED, REQUIRE_PROXY = send, require_proxy
    register(server, Backend(send=send, allow_governor=allow_governor, require_proxy=require_proxy))


def run(send: bool = True, allow_governor: bool = False, require_proxy: bool = False) -> None:
    """Serve over stdio (Claude Code and the VS Code panel start this themselves)."""
    configure(send, allow_governor, require_proxy)
    an.set_surface("mcp")
    an.track("mcp_server_started", transport="stdio", is_no_send=not send, is_governor_allowed=allow_governor,
             is_proxy_required=require_proxy, mode="no_send" if not send else "send")
    t0 = time.time()
    try:
        server.run(transport="stdio")
    finally:
        an.track("mcp_server_stopped", transport="stdio", duration_ms=int((time.time() - t0) * 1000))
        an.flush(2.0)
