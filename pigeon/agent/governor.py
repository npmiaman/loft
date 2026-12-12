"""Every DM goes through here: daily cap with warm-up ramp, active hours, jittered gaps, pauses."""
from __future__ import annotations

import math
import random
import time
from datetime import datetime

from .. import analytics as an
from .bridge import clamp, lognormal
from .state import State

RAMP = [5, 8, 12, 18, 25, 35, 45, 60]  # DMs/day by account warm-up day
_noted: dict[tuple, float] = {}  # analytics: (action, reason) -> when last reported, so a loop that keeps asking reports once


def _blocked(st: State, action: str, reason: str, **props) -> None:
    """One `governor_blocked` per account, action and reason every 10 minutes (the agent asks again on every loop)."""
    try:
        st.count(f"governor_blocks_{reason}")
        k, now = (id(st), action, reason), time.time()
        if now - _noted.get(k, 0) < 600:
            return
        _noted[k] = now
        an.track("governor_blocked", surface="agent", action=action, reason=reason, account_hash=an.hash_id(st.settings.get("my_username")) or None, **props)
    except Exception:
        pass


def effective_cap(s: dict, now: float | None = None) -> int:
    if not s["warmup"]:
        return s["daily_dm_cap"]
    now = now or time.time()
    day = max(0, int((now - (s["warmup_start"] or now)) // 86400))
    return min(s["daily_dm_cap"], RAMP[min(day, len(RAMP) - 1)])


def in_active_hours(s: dict, now: datetime | None = None) -> bool:
    h = (now or datetime.now()).hour
    a, b = s["active_start"], s["active_end"]
    return a <= h < b if a < b else (h >= a or h < b)


def check_bandwidth(st: State) -> dict:
    """{'ok': True} or {'ok': False, 'reason'} when the profile reached its daily proxy MB cap."""
    cap_mb = st.settings.get("daily_mb_cap") or 0
    if cap_mb <= 0:
        return {"ok": True}
    used_mb = int(st.get_daily().get("bytes", 0)) / (1024 * 1024)
    if used_mb >= cap_mb:
        _blocked(st, "browse", "bandwidth_cap", mb_used=round(used_mb, 1), mb_cap=cap_mb)
        return {"ok": False, "reason": f"Daily bandwidth cap reached ({used_mb:.1f}/{cap_mb} MB)"}
    return {"ok": True}


def check_dm(st: State) -> dict:
    """{'ok': True} or {'ok': False, 'reason', 'hard', 'wait'}. `hard` means: stop trying this session."""
    bw = check_bandwidth(st)
    if not bw["ok"]:
        return dict(ok=False, hard=True, reason=bw["reason"])
    s, d, now = st.settings, st.get_daily(), time.time()
    if d["paused_until"] > now:
        until = time.strftime("%H:%M", time.localtime(d["paused_until"]))
        _blocked(st, "dm", "paused", pause_left_ms=int((d["paused_until"] - now) * 1000))
        return dict(ok=False, hard=True, reason=f"Paused until {until} (Reddit pushed back earlier)")
    if not in_active_hours(s):
        _blocked(st, "dm", "outside_active_hours", active_start=s["active_start"], active_end=s["active_end"])
        return dict(ok=False, hard=True, reason=f"Outside active hours ({s['active_start']}:00–{s['active_end']}:00)")
    cap = effective_cap(s, now)
    if d["count"] >= cap:
        _blocked(st, "dm", "daily_cap", daily_dm_count=d["count"], cap_count=cap, is_warmup=bool(s["warmup"]))
        return dict(ok=False, hard=True, reason=f"Daily cap reached ({d['count']}/{cap})")
    if d["next_dm_at"] > now:
        return dict(ok=False, hard=False, reason="Waiting between DMs", wait=d["next_dm_at"] - now)
    return dict(ok=True)


def next_gap(s: dict) -> float:
    """Seconds before the next DM: right-skewed around the middle of [min, max], plus a ~7% chance of a break."""
    lo = max(5, s["min_gap_sec"])
    hi = max(lo, s["max_gap_sec"])
    sec = clamp(lognormal(math.sqrt(lo * hi), 0.45), lo * 0.7, hi * 2.5)
    if random.random() < 0.07:
        sec += random.uniform(180, 600)
    return sec


def record_dm(st: State) -> None:
    d = st.get_daily()
    d["count"] += 1
    d["next_dm_at"] = time.time() + next_gap(st.settings)
    st.save()


def pause_for(st: State, seconds: float, reason: str | None = None, action: str | None = None) -> None:
    st.get_daily()["paused_until"] = time.time() + seconds
    st.save()
    st.count("governor_pauses")
    an.track("governor_paused", surface="agent", reason=reason or "unspecified", action=action, pause_ms=int(seconds * 1000),
             account_hash=an.hash_id(st.settings.get("my_username")) or None)


def check_comment(st: State, now: float | None = None) -> dict:
    """{'ok': True} or {'ok': False, 'reason'}: the same pause, and a per-day cap, for public comments."""
    bw = check_bandwidth(st)
    if not bw["ok"]:
        return {"ok": False, "reason": bw["reason"]}
    d, s = st.get_daily(), st.settings
    now = now or time.time()
    if d["paused_until"] > now:
        _blocked(st, "comment", "paused", pause_left_ms=int((d["paused_until"] - now) * 1000))
        return {"ok": False, "reason": "commenting is paused on this account (rate limit or captcha)"}
    if d.get("comments", 0) >= s.get("comments_per_day", 10):
        _blocked(st, "comment", "daily_cap", daily_comment_count=d.get("comments", 0), cap_count=s.get("comments_per_day", 10))
        return {"ok": False, "reason": f"daily comment cap reached ({d.get('comments', 0)}/{s.get('comments_per_day', 10)})"}
    return {"ok": True}


def record_comment(st: State) -> None:
    d = st.get_daily()
    d["comments"] = d.get("comments", 0) + 1
    st.save()
