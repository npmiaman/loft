"""Non-overlapping residential proxy pool allocator.

Ensures every Reddit account / Camoufox profile receives a distinct proxy session from a configured pool
(set via `PIGEON_PROXY_POOL` or `PIGEON_PROXY_POOL_FILE` / `<HOME>/proxy_pool.txt`, never hardcoded in git)
so two accounts never clash on the same IP.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from . import analytics as an
from .cli import parse_proxy
from .client import HOME
from .engine import proxy_session_key

POOL_ENV = "PIGEON_PROXY_POOL"
POOL_FILE_ENV = "PIGEON_PROXY_POOL_FILE"


class ProxyPoolError(RuntimeError):
    """Raised when a proxy pool is exhausted or an assignment collides with an existing profile."""


def pool_path(home: Optional[Path] = None) -> Path:
    env_file = (os.environ.get(POOL_FILE_ENV) or "").strip()
    if env_file:
        return Path(env_file).expanduser()
    return (home or HOME) / "proxy_pool.txt"


def _parse_lines(lines: list[str]) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        px = parse_proxy(line)
        if not px:
            continue
        key = proxy_session_key(px)
        if key in seen:
            continue
        seen.add(key)
        if not px.get("name") and px.get("username"):
            px["name"] = px["username"][:60]
        out.append(px)
    return out


def load_proxy_pool(home: Optional[Path] = None) -> list[dict]:
    """Load unique configured proxies from `PIGEON_PROXY_POOL` or `proxy_pool.txt`."""
    raw = (os.environ.get(POOL_ENV) or "").strip()
    if raw:
        lines = [part for chunk in raw.splitlines() for part in chunk.replace(";", ",").split(",")]
        return _parse_lines(lines)
    p = pool_path(home)
    if not p.exists():
        return []
    return _parse_lines(p.read_text(encoding="utf-8").splitlines())


def used_proxy_keys(profiles: list[dict], *, exclude_pid: Optional[int] = None) -> dict[str, dict]:
    """Map expanded proxy session keys already claimed by profiles in the team."""
    used: dict[str, dict] = {}
    for prof in profiles:
        pid = prof.get("id")
        if exclude_pid is not None and pid == exclude_pid:
            continue
        px = prof.get("proxy")
        if not px or str(px.get("server", "")).startswith("(locked"):
            continue
        key = proxy_session_key(px, pid)
        if key:
            used[key] = prof
    return used


def validate_proxy_assignment(proxy: Optional[dict], profiles: list[dict], *, pid: Optional[int] = None) -> None:
    """Raise ProxyPoolError if `proxy` is already assigned to another profile in `profiles`."""
    if not proxy:
        return
    target_key = proxy_session_key(proxy, pid)
    if not target_key:
        return
    owner = used_proxy_keys(profiles, exclude_pid=pid).get(target_key)
    if owner is not None:
        an.track("proxy_collision_blocked", profile_count=len(profiles), is_edit=pid is not None)
        raise ProxyPoolError(
            f"That proxy is already assigned to profile {owner.get('id')} ({owner.get('name', owner.get('id'))}). "
            "Each Reddit account must use its own unique residential IP."
        )


def allocate_proxy(profiles: list[dict], *, home: Optional[Path] = None) -> Optional[dict]:
    """Return the first unused proxy from the configured pool, or None if no pool is configured."""
    pool = load_proxy_pool(home)
    if not pool:
        return None
    used = used_proxy_keys(profiles)
    for px in pool:
        if proxy_session_key(px) not in used:
            an.track("proxy_pool_allocated", ok=True, requested_count=1, pool_count=len(pool), used_count=len(used) + 1,
                     free_count=len(pool) - len(used) - 1)
            return dict(px)
    an.track("proxy_pool_allocated", ok=False, error_kind="exhausted", requested_count=1, pool_count=len(pool), used_count=len(used),
             free_count=0)
    raise ProxyPoolError(
        f"All {len(pool)} residential proxies in the pool are already assigned to existing profiles. "
        "Add more proxies or pass an explicit unused proxy."
    )


def allocate_batch(profiles: list[dict], count: int, *, home: Optional[Path] = None) -> Optional[list[dict]]:
    """Allocate `count` distinct unused proxies from the pool without reuse, or None if no pool is configured."""
    pool = load_proxy_pool(home)
    if not pool:
        return None
    used = used_proxy_keys(profiles)
    free = [dict(px) for px in pool if proxy_session_key(px) not in used]
    an.track("proxy_pool_allocated", ok=len(free) >= count, requested_count=count, pool_count=len(pool), used_count=len(used),
             free_count=len(free), error_kind=None if len(free) >= count else "exhausted")
    if len(free) < count:
        raise ProxyPoolError(
            f"Only {len(free)} unused residential proxies left in the {len(pool)}-proxy pool, "
            f"but {count} profiles were requested."
        )
    return free[:count]
