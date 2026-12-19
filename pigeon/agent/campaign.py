"""The campaign brain: how long the campaign has run, which phase that puts it in, and what today's session should do.

A campaign starts on an account's first session. Its schedule is a list of phases by day (warm up first, then joining the
conversation, then outreach), each with a daily quota per action. Today's work is the phase's quota minus what was already done
today. Posting also waits for enough karma, and DMs ramp up through the outreach phase.

Pigeon does everything except write: browsing, reading, upvoting, joining, finding people and threads, and delivering what was
written. Claude writes every comment, post, reply and DM. `needs_words` is the list of what Claude has to write next, and the
session delivers whatever Claude has written, within today's quota. Pure logic here (no browser), so it can be tested."""
from __future__ import annotations

import copy
import math
import random
import time
from datetime import date, timedelta

from . import cadence
from .. import communities

DAY = 86400
ACTIONS = ("browse_min", "upvote", "join", "comment", "post", "dm")
# Pigeon's own ceilings per day, whatever a schedule asks for: they keep an account looking like one person.
CEILING = dict(browse_min=90, upvote=60, join=6, comment=12, post=2, dm=60)
DM_RAMP = [5, 8, 12, 18, 25, 35, 45, 60]  # DMs/day by day of the phase that allows them (as the governor's warm-up ramp)

# The plan, day by day (day 1 = the campaign's first day): comments and DMs per day, and the days a post is made. The totals are
# 200 comments, 200 DMs and 5 posts. plan_for spreads each day's number by up to one either way, per account, keeping the totals
# exact, so no two accounts look alike. After the last planned day, that day's numbers carry on.
PLAN_COMMENT = [2,2,2,2,2,2,2,1,3,3,3,3,3,3,4,3,4,4,4,4,4,4,3,3,5,5,5,5,5,5,5,5,6,6,6,6,5,5,5,6,6,6,6,6,5,5,5,6]
PLAN_DM = [0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2,2,2,2,3,3,3,3,5,5,5,5,5,5,5,5,7,7,7,8,8,8,7,8,10,10,10,10,10,10,10,10]
PLAN_POST_DAYS = [19,27,35,43,47]
PLAN_DAYS = len(PLAN_DM)
PLAN_UPVOTES = (3, 9)  # a random number of upvotes a day, from the home feed (plus the threads we comment in)

# Browse and join come from the account's cadence (agent/cadence.py); upvote, comment, dm and post come from the plan (plan_for).
DEFAULT_SCHEDULE: list[dict] = [
    dict(name="Warm up", from_day=1, to_day=7,
         goal="Look like a new person finding their way around: read, upvote, join a few communities, and leave the first few comments from the plan. No DMs or posts yet.",
         quota=dict(browse_min=20, upvote=8, join=2, comment=0, post=0, dm=0)),
    dict(name="Join the conversation", from_day=8, to_day=14,
         goal="Keep commenting where you can genuinely help, to build karma and a history. No DMs or posts yet.",
         quota=dict(browse_min=20, upvote=10, join=2, comment=0, post=0, dm=0)),
    dict(name="Outreach", from_day=15, to_day=None,
         goal="Keep commenting, reply to everyone who answers, DM people who fit, and post once the account has the karma.",
         quota=dict(browse_min=15, upvote=10, join=1, comment=0, post=0, dm=0), post_min_karma=50),
]


def schedule_of(st) -> list[dict]:
    return (st.campaign or {}).get("schedule") or DEFAULT_SCHEDULE


def clean_schedule(raw) -> list[dict]:
    """A schedule someone edited (Claude, from an SOP or the user's words) made safe to run: numbers clamped to the ceilings,
    phases sorted and made contiguous from day 1, the last one open-ended. Raises ValueError if there is nothing to run."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("a schedule is a list of phases: [{name, from_day, to_day, quota: {browse_min, upvote, join, comment, post, dm}}]")
    phases = []
    for i, p in enumerate(raw):
        if not isinstance(p, dict):
            raise ValueError(f"phase {i + 1} is not an object")
        q = p.get("quota") or {}
        unknown = set(q) - set(ACTIONS)
        if unknown:
            raise ValueError(f"unknown action(s) {', '.join(sorted(unknown))}; choices: {', '.join(ACTIONS)}")
        quota = {k: max(0, min(int(q.get(k) or 0), CEILING[k])) for k in ACTIONS}
        start = max(1, int(p.get("from_day") or 1))
        end = p.get("to_day")
        phases.append(dict(name=str(p.get("name") or f"Phase {i + 1}")[:60], from_day=start,
                           to_day=None if end in (None, "", 0) else max(start, int(end)), goal=str(p.get("goal") or "")[:300],
                           quota=quota, dm_ramp=bool(p.get("dm_ramp")), post_min_karma=max(0, int(p.get("post_min_karma") or 0))))
    phases.sort(key=lambda p: p["from_day"])
    for i, p in enumerate(phases):  # contiguous: each phase starts the day after the one before it ends; the last never ends
        p["from_day"] = 1 if i == 0 else phases[i - 1]["to_day"] + 1
        nxt = phases[i + 1]["from_day"] if i + 1 < len(phases) else None
        p["to_day"] = None if nxt is None else max(p["from_day"], nxt - 1)
    return phases


def day_of(st, now: float | None = None) -> int:
    """Day of the campaign, 1 on the day it started. 0 before it has started."""
    start = (st.campaign or {}).get("start") or 0
    if not start:
        return 0
    camp = st.campaign
    if camp.get("cadence"):  # calendar days in the account's country: sessions start at a different hour each day
        return (date.fromisoformat(cadence.date_of(camp, now)) - date.fromisoformat(cadence.date_of(camp, start))).days + 1
    return int(((now or time.time()) - start) // DAY) + 1


def phase_for(schedule: list[dict], day: int) -> dict:
    day = max(1, day)
    for p in schedule:
        if p["from_day"] <= day and (p["to_day"] is None or day <= p["to_day"]):
            return p
    return schedule[-1]


def done_today(st) -> dict:
    d = st.get_daily()
    return dict(browse_min=int(d.get("browse_sec", 0) // 60), upvote=d.get("upvotes", 0), join=d.get("joins", 0),
                comment=d.get("comments", 0), post=d.get("posts", 0), dm=d.get("count", 0))


def _spread(values: list[int], base: list[int], rng: random.Random) -> list[int]:
    """Move single units between days, each day staying within one of its planned number; the total never changes. Days planned
    at zero stay at zero (no DMs before outreach)."""
    for _ in range(len(values) * 4):
        i, j = rng.sample(range(len(values)), 2)
        if base[i] and base[j] and values[i] > max(0, base[i] - 1) and values[j] < base[j] + 1:
            values[i] -= 1
            values[j] += 1
    return values


def plan_for(camp: dict, day: int) -> dict:
    """Upvotes, comments, DMs and posts for one campaign day. The same account and day always get the same numbers."""
    day = max(1, day)
    seed = camp.get("seed")
    upvote = random.Random(f"{seed}:upvote:{day}").randint(*PLAN_UPVOTES)  # upvotes go on after the plan ends
    if day > PLAN_DAYS:  # the table ends on day 48: no more comments, DMs or posts
        return dict(upvote=upvote, comment=0, dm=0, post=0)
    comments = _spread(list(PLAN_COMMENT), PLAN_COMMENT, random.Random(f"{seed}:comment"))
    dms = _spread(list(PLAN_DM), PLAN_DM, random.Random(f"{seed}:dm"))
    return dict(upvote=upvote, comment=comments[day - 1], dm=dms[day - 1], post=1 if day in PLAN_POST_DAYS_SET else 0)


PLAN_POST_DAYS_SET = set(PLAN_POST_DAYS)


def quota_for(st, day: int, date_str: str) -> tuple[dict, dict]:
    """(phase, quota) for one campaign day: the schedule's numbers, the cadence's draw for that date, the six-week plan and the DM cap."""
    ph = phase_for(schedule_of(st), day)
    quota = dict(ph["quota"])
    camp = st.campaign or {}
    if not camp.get("schedule"):  # an edited schedule keeps its own numbers; the cadence then only sets the time
        quota.update(cadence.draw(camp, ph["name"], date_str, day))
        quota.update(plan_for(camp, day))
    if ph.get("dm_ramp") and quota["dm"]:
        quota["dm"] = min(quota["dm"], DM_RAMP[min(day - ph["from_day"], len(DM_RAMP) - 1)])
    cap = st.settings.get("daily_dm_cap")
    if cap is not None and quota["dm"] > cap:
        quota["dm"] = cap
    return ph, quota


def today(st, karma: int | None = None, now: float | None = None) -> dict:
    """What today asks for: {day, phase, goal, quota, done, left, karma, notes, next}. Before the first session: day 1's plan."""
    sched = schedule_of(st)
    day = max(1, day_of(st, now))
    camp = st.campaign or {}
    ph, quota = quota_for(st, day, cadence.date_of(camp, now))
    share = camp.get("phase_share") or {}  # a session that is one part of today's work: only that part's share is asked for
    if share.get("date") == cadence.date_of(camp, now) and 0 < share.get("share", 1) < 1:
        quota = {k: math.ceil(v * share["share"]) for k, v in quota.items()}
    notes: list[str] = []
    karma = karma if karma is not None else (st.campaign or {}).get("karma")
    need = ph.get("post_min_karma") or 0
    if quota["post"] and need and (karma is None or karma < need):
        notes.append(f"Posting waits for {need} karma (now {'unknown' if karma is None else karma}).")
        quota["post"] = 0
    done = done_today(st)
    left = {k: max(0, quota[k] - done[k]) for k in ACTIONS}
    i = sched.index(ph)
    nxt = sched[i + 1] if i + 1 < len(sched) else None
    at = cadence.next_session(camp, st.settings, now)
    return dict(cadence=camp.get("cadence"), timezone=cadence.zone_name(camp) if camp.get("cadence") else None,
                next_session=at.isoformat(timespec="minutes") if at else None, day=day, started=bool(day_of(st, now)), phase=ph["name"], goal=ph.get("goal", ""), quota=quota, done=done, left=left,
                karma=karma, notes=notes, phase_ends=ph["to_day"],
                next=dict(name=nxt["name"], from_day=nxt["from_day"]) if nxt else None)


def needs_words(st, plan: dict) -> list[dict]:
    """What Claude has to write for this account, most urgent first: replies to people who answered us, then today's comments, DMs
    and post. Each: {kind, id, why, ...context}. Only as many comments/DMs/posts as today still allows."""
    out: list[dict] = []
    pb = communities.for_product(st.product)  # the client's per-subreddit playbook, if there is one

    modes: dict[str, dict] = {}

    def mode_of(sub: str) -> dict | None:
        if not (pb and sub):
            return None
        if sub.lower() not in modes:
            modes[sub.lower()] = communities.mode(pb, sub, st)
        return modes[sub.lower()]

    def how_here(sub: str, item: dict | None = None) -> dict:
        """What this sub allows and where this account stands in it now, so Claude writes to it: mode 'normal' = never name the
        product; 'promo' = it may be named the way the sub's rule says. A draft the agent refused comes back with the reason."""
        b = communities.brief(pb, sub) if pb and sub else None
        m = mode_of(sub)
        out = {"community": b} if b else {}
        if m:
            out.update(mode=m["mode"], **({"not_promo_because": m["why"]} if m["why"] else {}))
        rej = (item or {}).get("rejected")
        if rej:
            out["fix"] = rej if isinstance(rej, str) else rej.get("why")
            if isinstance(rej, dict):
                out["your_last_draft"] = rej.get("draft", "")[:1200]
        return out

    def can_comment(sub: str) -> bool:  # don't ask for words the sub won't take now (off-limits, or its comment cap is used up)
        m = mode_of(sub)
        return not m or (m["mode"] != "off" and (not m["known"] or m["left"]["comments_today"] > 0))

    for e in st.engagements:  # someone replied to our comment or post, or mentioned us: always answer (any phase)
        if e.get("status") == "new" and not (e.get("reply_draft") or "").strip():
            out.append(dict(kind="reply", id=e["id"], to=e.get("author", ""), subreddit=e.get("subreddit", ""), theirs=e.get("text", "")[:600],
                            how="reply_later(kind='engagement', id=..., text=...)", **how_here(e.get("subreddit", ""), e)))
    for l in st.leads.values():  # they answered our DM
        if l.get("status") == "replied" and not (l.get("reply_draft") or "").strip():  # 'replied': they spoke last
            out.append(dict(kind="dm_reply", id=l["username"], to=l["username"],
                            how="read_conversation first, then reply_later(kind='dm', id=username, text=...)"))
    left = plan["left"]
    ready_comments = sum(1 for o in st.opportunities if o.get("status") == "pending" and (o.get("draft") or "").strip())
    want = max(0, left["comment"] - ready_comments)
    for o in [o for o in st.opportunities if o.get("status") == "pending" and not (o.get("draft") or "").strip()
              and can_comment(o.get("subreddit", ""))][:want]:
        out.append(dict(kind="comment", id=o["id"], subreddit=o.get("subreddit", ""), title=o.get("title", ""), url=o.get("post_url", ""),
                        theirs=(o.get("snippet") or "")[:600], how="opportunity_edit(id=..., draft=...) (skip it with opportunity_skip if it doesn't fit)",
                        **how_here(o.get("subreddit", ""), o)))
    ready_dms = sum(1 for l in st.leads.values() if l.get("status") == "ready")
    want = max(0, left["dm"] - ready_dms)
    for l in [l for l in st.list_leads() if l.get("status") == "queued" and not (l.get("message") or "").strip()][:want]:
        out.append(dict(kind="dm", id=l["username"], to=l["username"], subreddit=l.get("subreddit", ""), title=l.get("post_title", ""),
                        url=l.get("post_url", ""), theirs=(l.get("snippet") or "")[:600], how="lead_edit + lead_approve (or lead_skip)"))
    if left["post"] and not any(campaign_post(i) for i in st.post_ideas):
        subs = [s["name"] for s in st.subreddits if s.get("enabled") and s.get("rules_risk") != "high"  # never where promotion is banned
                and communities.may_post(pb, s["name"])  # nor where the sub's playbook says comment only
                and (not mode_of(s["name"]) or not mode_of(s["name"])["known"] or mode_of(s["name"])["left"]["posts"] > 0)][:5]  # nor past its post cap
        if subs:
            out.append(dict(kind="post", id="", subreddits=subs, how="idea_add(subreddit, title, body): the session posts it in the sub's posting window",
                            **({"communities": {n: {**communities.brief(pb, n), **{k: v for k, v in how_here(n).items() if k != "community"},
                                                    "posting_window_next": mode_of(n)["next_post_window"]} for n in subs}} if pb else {})))
    for i in st.post_ideas:  # a post the agent refused as written: rewrite it (idea_add again) or drop it
        if i.get("written_by") == "claude-rejected":
            out.append(dict(kind="post_fix", id=i["id"], subreddit=i["subreddit"], title=i["title"], fix=i.get("rejected", ""),
                            how="idea_add(subreddit, title, body) with the fix (the old one stays off the schedule)", **how_here(i["subreddit"])))
    return out


def campaign_post(idea: dict) -> bool:
    """A post Claude wrote for the campaign (idea_add), as opposed to one the model generated: only those are posted on the schedule."""
    return idea.get("written_by") == "claude" and bool((idea.get("title") or "").strip())


def start(st, now: float | None = None) -> None:
    st.campaign = {**(st.campaign or {}), "start": (st.campaign or {}).get("start") or (now or time.time())}


def restart(st, now: float | None = None) -> None:
    st.campaign = {**(st.campaign or {}), "start": now or time.time()}


def describe(plan: dict, words: list[dict]) -> str:
    q, d = plan["quota"], plan["done"]
    lines = [f"Day {plan['day']} · {plan['phase']}" + (f" (until day {plan['phase_ends']})" if plan["phase_ends"] else ""),
             plan["goal"], "today: " + ", ".join(f"{k.replace('_min', ' min')} {d[k]}/{q[k]}" for k in ACTIONS if q[k] or d[k])]
    lines += plan["notes"]
    if plan.get("cadence"):
        lines.append(f"cadence: {plan['cadence']}, next session {(plan['next_session'] or '-').replace('T', ' ')} ({plan['timezone']})")
    if plan["next"]:
        lines.append(f"next: {plan['next']['name']} from day {plan['next']['from_day']}")
    lines.append(f"for Claude to write: {len(words)}" + "".join(
        (f"\n  - {w['kind']} {w.get('id') or ''}".rstrip() + (f" r/{w['subreddit']}" if w.get("subreddit") else "")
         + (f" [{w['mode']}]" if w.get("mode") else "") + (" (rewrite: refused)" if w.get("fix") else "")) for w in words[:12]))
    return "\n".join(lines)


def default_schedule() -> list[dict]:
    return copy.deepcopy(DEFAULT_SCHEDULE)


def calendar(st, horizon: int = 28, now: float | None = None) -> dict:
    """One account's ramp-up calendar: every campaign day from day 1 (at least `horizon` days, and a week past today) with its date,
    phase, planned numbers and status (done, today, upcoming). Day 1 is the day the campaign started, in the account's own dates."""
    camp = st.campaign or {}
    plan = today(st, now=now)
    today_day = plan["day"]
    start = date.fromisoformat(cadence.date_of(camp, camp["start"])) if camp.get("start") else date.fromisoformat(cadence.date_of(camp, now))
    rows = []
    for n in range(1, min(120, max(horizon, today_day + 6)) + 1):
        d = start + timedelta(days=n - 1)
        ph, quota = quota_for(st, n, d.isoformat())
        status = "done" if n < today_day else "today" if n == today_day else "upcoming"
        rows.append(dict(day=n, date=d.isoformat(), phase=ph["name"], quota=quota, status=status))
    return dict(cadence=camp.get("cadence"), timezone=cadence.zone_name(camp), started=bool(camp.get("start")), today=today_day,
                today_date=cadence.date_of(camp, now), done=done_today(st), rows=rows)


def describe_calendar(cal: dict) -> str:
    """The calendar as text: one line per day, today marked."""
    keys = ("browse_min", "upvote", "join", "comment", "post", "dm")
    names = {"browse_min": "browse", "comment": "comment"}
    head = (f"{'day':>3}  {'date':<10}  {'phase':<22}" + "".join(f"{names.get(k, k):>9}" for k in keys) + "   ")
    lines = [f"cadence {cal['cadence'] or 'none'} · {cal['timezone'] or 'no time zone'} · "
             + ("day " + str(cal["today"]) + " today" if cal["started"] else "not started yet"), head]
    for r in cal["rows"]:
        mark = {"done": "past", "today": "▶ today", "upcoming": ""}[r["status"]]
        lines.append(f"{r['day']:>3}  {r['date']:<10}  {r['phase']:<22}" + "".join(f"{r['quota'][k]:>9}" for k in keys) + f"   {mark}")
    return "\n".join(lines)
