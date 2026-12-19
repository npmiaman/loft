"""Per-client subreddit playbooks: how each subreddit works, what it allows, and how we may (or may not) show up in it.

One JSON file per client in HOME/communities/<client>.json (client data stays out of the repo; built from each sub's own rules,
fetched from Reddit, plus timing stats from our corpus). Each sub entry says:
  tier      A work it daily / B comment regularly, product rarely / C occasional, product never / X avoid
  mention   never | if_asked | relevant_reply | promo_thread | mod_approval   (where the product may be named)
  post      no | help_only | promo_thread | mod_approval                      (what may be posted)
  links_ok, requirements, comment_mix, comment_types, post_formats, never, human_steps, timing, rules (quoted in full)

Claude reads them (MCP: communities / community) before writing, `check` lints a draft against them, and the agent refuses to
deliver a comment, reply or post that breaks them. A client is matched to an account by its product profile's name or URL.
With no file for the client nothing here changes behaviour.

On top of what may be said, each sub says how much and when (enforced, per account):
  limits    comments_per_day, comments_per_week, posts_per_week, posts_per_month, promo_per_week   (rolling 24h / 7d / 30d)
  schedule  comment_hours, post_hours ("HH-HH" blocks), post_days, in the sub's time zone
  promo     min_day (campaign day), min_karma, warmup_comments (our plain comments in the sub first), ratio (at most 1 promo
            in every N of our comments there), days (only these weekdays, if set)
and so, at any moment, each sub is in one of three modes for an account:
  off       nothing at all (tier X)
  normal    help, comment and post like any member; the product is never named
  promo     the product may be named, the way the sub's `mention` rule says
`mode` works that out from the account's history in the sub (State.sub_log), its campaign day and karma; `guard` refuses a
comment, reply or post that breaks it. Missing fields fall back to the tier's defaults (`normalize`)."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .client import HOME

MENTIONS = ("never", "if_asked", "relevant_reply", "promo_thread", "mod_approval")
POSTS = ("no", "help_only", "promo_thread", "mod_approval")
DISCLOSURE = re.compile(r"disclos|\bi work (on|with|at|for)\b|\bi(?:'m| am) (?:building|the founder|a founder|one of the|part of)|"
                        r"\bi (?:built|make|run|co-?founded|founded)\b|\bour (?:team|product|tool|brand)\b|\bwe (?:built|make|run)\b|"
                        r"\baffiliat|\bfounder\b", re.I)
LINK = re.compile(r"https?://|www\.|\b[\w-]+\.(?:com|in|io|ai|co|app|net|org)\b", re.I)
# a thread asking for something: a question, a recommendation, options (for subs where the product may be named only if asked)
ASKS = re.compile(r"\?|\brecommend|\bsuggest|looking for|\bany (?:good |decent |cheap |free )?(?:tools?|apps?|software|platforms?|products?|options?)\b|"
                  r"\bwhat (?:do|are|is|tool|software|app|platform)|\bwhich\b|\bbest\b|\balternatives?\b|\boptions?\b|"
                  r"\bhow (?:do|did|can|should|to)\b|\badvice\b|\bhelp\b", re.I)
ROLES = ("promo", "plain")  # promo: names the product and comments plainly; plain: never names it
PROMO_THREAD = re.compile(r"promot|megathread|marketplace|vendor|self[- ]?promo|weekly .*thread|showcase", re.I)
AI_TELLS = [("—", "em dash: reads as AI-written (several of these subs remove AI content)"), (r"\bdelve", "'delve'"),
            (r"hope (this|that) helps", "'hope this helps'"), (r"^great question", "'great question'"), (r"\bas an ai\b", "'as an AI'"),
            (r"\bgame[- ]?changer\b", "'game changer'"), (r"\bseamless(ly)?\b", "'seamless'")]


TIERS = ("A", "B", "C", "X")
DAY = 86400
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
BLOCKS = tuple(f"{h:02d}-{h + 3:02d}" for h in range(0, 24, 3))
# how much one account does in one sub, by tier (a sub's own `limits` override these; a `post` of "no" makes posts 0)
TIER_LIMITS = {
    "A": dict(comments_per_day=3, comments_per_week=12, posts_per_week=1, posts_per_month=2, promo_per_week=2),
    "B": dict(comments_per_day=2, comments_per_week=6, posts_per_week=1, posts_per_month=1, promo_per_week=1),
    "C": dict(comments_per_day=1, comments_per_week=3, posts_per_week=1, posts_per_month=1, promo_per_week=1),
    "X": dict(comments_per_day=0, comments_per_week=0, posts_per_week=0, posts_per_month=0, promo_per_week=0),
}
# when the product may be named at all (the client's `promo_policy` and a sub's `promo` override these). Day 15 is when the
# default campaign's Outreach phase starts; 1 in 10 is Reddit's own self-promotion guideline.
DEFAULT_PROMO = dict(min_day=15, min_karma=50, warmup_comments=5, ratio=10, days=[], from_date="", until_date="", account_ratio=0, max_per_day=0)
# the whole account, across every sub in the playbook (0/False = no limit). Comments only: replies to people who engaged are exempt.
DEFAULT_PACE = dict(comments_per_day=0, min_gap_minutes=0, same_sub_in_a_row=True, plain_any_day=False, karma_by_day=6)
# plain_any_day: a plain comment of our own (not a planned one, not naming the product) may go on any day, inside the sub's
# hours; planned comments and product mentions keep the sub's days. karma_by_day: the campaign day by which the account
# should have the karma a sub asks for (built in the subs that ask for none).
# DMs (an account with a client playbook): only_after_reply = only people who replied to one of our comments or wrote to us first
DEFAULT_DM = dict(only_after_reply=False, max_chars=0, must_disclose=False, no_links=False, never_from_tiers=[])
REQUIRED_CLIENT = ("client", "title", "product", "disclosure", "claims_note", "ground_rules", "subreddits")
REQUIRED_SUB = ("tier", "fit", "mention", "mention_rule", "post", "post_rule", "links_ok", "requirements", "comment_types", "never")


class Blocked(RuntimeError):
    """The playbook refuses this now. rewrite=True: the words must change (Claude rewrites); False: wait (a cap or a window)."""
    def __init__(self, msg: str, rewrite: bool):
        super().__init__(msg)
        self.rewrite = rewrite


def folder() -> Path:
    return Path(os.environ.get("PIGEON_COMMUNITIES") or HOME / "communities")


def clients() -> list[str]:
    d = folder()
    return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []


def load(client: str) -> dict:
    f = folder() / f"{client.lower()}.json"
    if not f.is_file():
        raise KeyError(f"No playbook for client {client!r}. Known: {', '.join(clients()) or 'none'} (in {folder()}).")
    return normalize(json.loads(f.read_text()))


def _blocks(spec) -> list[str]:
    """"HH-HH" blocks (any span, e.g. "21-02"), kept as given; validated."""
    out = []
    for b in spec or []:
        m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", str(b).strip())
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 24:
            raise ValueError(f"hours must look like '09-12', got {b!r}")
        out.append(f"{int(m.group(1)):02d}-{int(m.group(2)):02d}")
    return out


def _schedule_from_timing(t: dict, tz: str) -> dict:
    """Comment any time but the sub's dead hours; post in its better half of the day, not on its weakest day. The stats are noisy
    (see data_note), so this is wide on purpose: it keeps posts out of dead hours, it doesn't chase a best hour."""
    quiet = set(t.get("quiet_hours") or [])
    rates = t.get("hit_rate_by_3h") or {}
    comment = [b for b in BLOCKS if b not in quiet]
    if rates:
        ranked = sorted((b for b in BLOCKS if b in rates and b not in quiet), key=lambda b: -rates[b])
        post = sorted(set(ranked[:4]) | set(t.get("best_hours") or []))
    else:
        post = list(comment)
    weak = set(t.get("weak_days") or [])
    return dict(tz=t.get("tz") or tz, comment_hours=comment, post_hours=post, post_days=[d for d in WEEKDAYS if d not in weak])


def normalize(pb: dict) -> dict:
    """Fill every sub's limits, schedule and promo rules (tier defaults, the client's policy, the sub's own) and check the file is
    whole. Raises ValueError naming what is wrong. Idempotent: what it fills it would fill the same way again."""
    miss = [k for k in REQUIRED_CLIENT if k not in pb]
    if miss:
        raise ValueError(f"playbook is missing {', '.join(miss)}")
    pb.setdefault("match", [pb["client"]])
    pb.setdefault("mentions", [rf"\b{re.escape(pb['client'])}\b"])
    pb.setdefault("banned_claims", [])
    pb.setdefault("data_note", "")
    pb.setdefault("timezone", "UTC")
    policy = {**DEFAULT_PROMO, **(pb.get("promo_policy") or {})}
    pb["promo_policy"] = policy
    _dates(policy, "promo_policy")
    pb["pace"] = {**DEFAULT_PACE, **(pb.get("pace") or {})}
    pb["dm_policy"] = {**DEFAULT_DM, **(pb.get("dm_policy") or {})}
    pb.setdefault("style_rules", [])
    for r in pb["style_rules"]:
        if not isinstance(r, dict) or not r.get("pattern") or r.get("level", "problem") not in ("problem", "warning"):
            raise ValueError("style_rules: each is {pattern, why, level: problem|warning}")
        re.compile(r["pattern"])
    tier_limits = {t: {**TIER_LIMITS[t], **((pb.get("limits_by_tier") or {}).get(t) or {})} for t in TIERS}
    if not isinstance(pb["subreddits"], dict) or not pb["subreddits"]:
        raise ValueError("subreddits must be a non-empty object: {name: {...}}")
    for key, s in pb["subreddits"].items():
        s.setdefault("name", key)
        miss = [k for k in REQUIRED_SUB if k not in s]
        if miss:
            raise ValueError(f"r/{key} is missing {', '.join(miss)}")
        if s["tier"] not in TIERS:
            raise ValueError(f"r/{key}: tier must be one of {', '.join(TIERS)}")
        if s["mention"] not in MENTIONS:
            raise ValueError(f"r/{key}: mention must be one of {', '.join(MENTIONS)}")
        if s["post"] not in POSTS:
            raise ValueError(f"r/{key}: post must be one of {', '.join(POSTS)}")
        lim = {**tier_limits[s["tier"]], **(s.get("limits") or {})}
        if s["post"] == "no":
            lim.update(posts_per_week=0, posts_per_month=0)
        if s["mention"] == "never":
            lim["promo_per_week"] = 0
        for k, v in lim.items():
            if not isinstance(v, int) or v < 0:
                raise ValueError(f"r/{key}: limits.{k} must be a whole number >= 0")
        s["limits"] = lim
        s["promo"] = {**policy, **(s.get("promo") or {})}
        bad = [d for d in s["promo"].get("days") or [] if d not in WEEKDAYS]
        if bad:
            raise ValueError(f"r/{key}: promo.days must be from {', '.join(WEEKDAYS)}")
        _dates(s["promo"], f"r/{key}: promo")
        sch = s.get("schedule") or _schedule_from_timing(s.get("timing") or {}, pb["timezone"])
        sch = dict(tz=sch.get("tz") or pb["timezone"], comment_hours=_blocks(sch.get("comment_hours") or BLOCKS),
                   post_hours=_blocks(sch.get("post_hours") or BLOCKS), post_days=list(sch.get("post_days") or WEEKDAYS),
                   comment_days=list(sch.get("comment_days") or WEEKDAYS))
        bad = [d for d in sch["post_days"] + sch["comment_days"] if d not in WEEKDAYS]
        if bad:
            raise ValueError(f"r/{key}: schedule days must be from {', '.join(WEEKDAYS)}")
        try:
            ZoneInfo(sch["tz"])
        except Exception:
            raise ValueError(f"r/{key}: unknown time zone {sch['tz']!r}")
        s["schedule"] = sch
        s.setdefault("comment_mix", {})
        s.setdefault("post_formats", [])
        s.setdefault("human_steps", [])
        s.setdefault("examples", [])
        s.setdefault("subscribers", 0)
        if "min_karma" not in s:  # "30 karma", "Minimum 100 comment karma" in the sub's requirements
            nums = [int(n) for r in s["requirements"] for n in re.findall(r"(\d+)\s*\+?\s*(?:\w+\s+)?karma", str(r), re.I)]
            s["min_karma"] = max(nums or [0])
        if not isinstance(s["min_karma"], int) or s["min_karma"] < 0:
            raise ValueError(f"r/{key}: min_karma must be a whole number >= 0")
    pb.setdefault("accounts", [])
    for a in pb["accounts"]:  # [{profile: 6, name: "Leap2", role: promo|plain}]: which of the client's accounts may name it
        if not isinstance(a, dict) or not isinstance(a.get("profile"), int) or a.get("role") not in ROLES:
            raise ValueError(f"accounts: each is {{profile: <id>, name, role: {'|'.join(ROLES)}}}")
    if pb.get("plan"):
        _plan(pb)
    return pb


def _dates(d: dict, where: str) -> None:
    for k in ("from_date", "until_date"):
        if d.get(k):
            try:
                date.fromisoformat(d[k])
            except ValueError:
                raise ValueError(f"{where}.{k} must be YYYY-MM-DD, got {d[k]!r}")


def _plan(pb: dict) -> None:
    """A dated campaign of exact comments: plan = {start: Monday YYYY-MM-DD, weeks, fresh_per_week: {week: [lo, hi]},
    checklist, weekly, comments: [{id, sub, thread, url, tier, promo (names the product), week, text, how, if_reply, check}]}."""
    p = pb["plan"]
    try:
        start = date.fromisoformat(p.get("start", ""))
    except ValueError:
        raise ValueError("plan.start must be the Monday of week 1, YYYY-MM-DD")
    if start.weekday() != 0:
        raise ValueError(f"plan.start {start} is a {WEEKDAYS[start.weekday()]}: week 1 starts on a Monday")
    p.setdefault("weeks", max([c.get("week", 1) for c in p.get("comments") or []] or [1]))
    p.setdefault("fresh_per_week", {})
    p.setdefault("checklist", [])
    p.setdefault("weekly", [])
    seen = set()
    for c in p.get("comments") or []:
        miss = [k for k in ("id", "sub", "thread", "tier", "week", "text") if not c.get(k)]
        if miss:
            raise ValueError(f"plan comment {c.get('id', '?')} is missing {', '.join(miss)}")
        if c["id"] in seen:
            raise ValueError(f"plan comment id {c['id']} is used twice")
        seen.add(c["id"])
        if not sub(pb, c["sub"]):
            raise ValueError(f"plan comment {c['id']}: r/{c['sub']} isn't in the playbook")
        c["promo"] = bool(c.get("promo"))
        c.setdefault("lane", "promo" if c["promo"] else "")  # which account role posts it ("" = either)
        if c["lane"] not in ("",) + ROLES or (c["promo"] and c["lane"] != "promo"):
            raise ValueError(f"plan comment {c['id']}: lane must be promo or plain (a comment naming the product: promo)")
        if c.get("due"):  # a dated plan: the day it goes out (YYYY-MM-DD, client time); week is then just a label
            try:
                date.fromisoformat(c["due"])
            except ValueError:
                raise ValueError(f"plan comment {c['id']}: due must be YYYY-MM-DD")
        c.setdefault("url", "")
        for k in ("how", "if_reply", "check", "does", "why"):
            c.setdefault(k, "")


def save(pb: dict) -> Path:
    """Validate a whole client playbook and write it (HOME/communities/<client>.json). Raises ValueError if it isn't whole."""
    raw = json.loads(json.dumps(pb))  # what's written is what was SET: tier defaults stay defaults, so a later tier change moves them
    client = re.sub(r"[^a-z0-9_-]", "", str(raw.get("client", "")).lower())
    if not client:
        raise ValueError("client must be a short name like 'titru'")
    raw["client"] = client
    pb = normalize(json.loads(json.dumps(raw)))
    for k, s in pb["subreddits"].items():
        for ex in (s.get("examples") or []) if s["tier"] != "X" else []:  # an avoided sub keeps its research as it was
            r = check(pb, k, ex.get("text", ""), ex.get("kind", "comment"), ex.get("thread", ""))
            if r["problems"]:
                raise ValueError(f"r/{k}: an example breaks the playbook: {' | '.join(r['problems'])}")
    for c in (pb.get("plan") or {}).get("comments") or []:
        r = check(pb, c["sub"], c["text"], "comment", c["thread"])
        if r["problems"]:
            raise ValueError(f"plan comment {c['id']} breaks the playbook: {' | '.join(r['problems'])}")
        if r["names_product"] != c["promo"]:
            raise ValueError(f"plan comment {c['id']}: promo is {c['promo']} but the text {'names' if r['names_product'] else 'does not name'} {pb['title']}")
    d = folder()
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{client}.json"
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, indent=1, ensure_ascii=False))
    tmp.replace(f)
    return f


def set_sub(client: str, name: str, fields: dict) -> dict:
    """Change (or add) one sub in a client's playbook: e.g. approved=true once mods OK the product, or new limits."""
    load(client)  # exists and is whole
    pb = json.loads((folder() / f"{client.lower()}.json").read_text())  # the file as set, not with defaults filled in
    want = re.sub(r"^/?r/", "", name, flags=re.I).lower()
    key = next((k for k in pb["subreddits"] if k.lower() == want), re.sub(r"^/?r/", "", name, flags=re.I))
    cur = pb["subreddits"].get(key)
    merged = {**(cur or {}), **fields, "name": key}
    for k in ("limits", "promo", "schedule"):  # partial changes keep the rest
        if cur and isinstance(fields.get(k), dict):
            merged[k] = {**(cur.get(k) or {}), **fields[k]}
    pb["subreddits"][key] = merged
    save(pb)
    return sub(load(client), key)


def for_product(product: dict | None) -> dict | None:
    """The client playbook for an account's product profile (matched on its name or URL), or None."""
    if not product:
        return None
    hay = f"{product.get('name') or ''} {product.get('url') or ''}".lower()
    for c in clients():
        try:
            pb = load(c)
        except (KeyError, ValueError):
            continue
        if any(re.search(rf"(?<![a-z0-9]){re.escape(m.lower())}(?![a-z0-9])", hay) for m in pb.get("match") or [c]):
            return pb
    return None


def sub(pb: dict, name: str) -> dict | None:
    n = (name or "").lower().removeprefix("r/")
    return next((s for k, s in pb["subreddits"].items() if k.lower() == n), None)


def overview(pb: dict) -> dict:
    """The client's rules and every sub in one line, best first."""
    subs = sorted(pb["subreddits"].values(), key=lambda s: (s["tier"], -(s.get("subscribers") or 0)))
    return dict(client=pb["client"], product=pb["product"], disclosure=pb["disclosure"], claims=pb["claims_note"],
                ground_rules=pb["ground_rules"], data=pb["data_note"],
                promo_policy=pb["promo_policy"],
                subreddits=[dict(name=s["name"], tier=s["tier"], mention=s["mention"], post=s["post"], fit=s["fit"],
                                 how_much=s["limits"], promo_only_when=promo_terms(s)) for s in subs])


def brief(pb: dict, name: str) -> dict | None:
    """What Claude needs in hand to write one comment/post in this sub (attached to campaign work items)."""
    s = sub(pb, name)
    if not s:
        return None
    t = s.get("timing") or {}
    return dict(client=pb["client"], tier=s["tier"], product=s["mention_rule"], post=s["post_rule"], links_ok=s["links_ok"],
                disclosure=pb["disclosure"] if s["mention"] != "never" else None, claims=pb["claims_note"],
                must=s["requirements"], write=s["comment_types"], mix=s["comment_mix"], never=s["never"],
                best_time={k: t[k] for k in ("tz", "best_days", "best_hours") if k in t} or t.get("note"),
                how_much=s["limits"], when=s["schedule"], promo_only_when=promo_terms(s))


def promo_terms(s: dict) -> str:
    """The sub's promotion conditions in one sentence."""
    if s["tier"] == "X":
        return "never: this sub is off-limits"
    if s["mention"] == "never":
        return "never: normal comments and posts only, the product is never named here"
    p = s["promo"]
    parts = [f"from campaign day {p['min_day']}", f"with {p['min_karma']}+ account karma" if p["min_karma"] else "",
             f"after {p['warmup_comments']} plain comments here" if p["warmup_comments"] else "",
             f"at most 1 in {p['ratio']} of our comments here" if p["ratio"] else "",
             f"{s['limits']['promo_per_week']} a week at most", f"only on {', '.join(p['days'])}" if p.get("days") else "",
             f"from {p['from_date']}" if p.get("from_date") else "", f"until {p['until_date']}" if p.get("until_date") else "",
             f"and at most 1 in {p['account_ratio']} of the account's comments overall" if p.get("account_ratio") else "",
             "only once the mods approve it" if s["mention"] == "mod_approval" else "",
             "only in the sub's promotion thread" if s["mention"] == "promo_thread" else "",
             "only when the person asked for a recommendation" if s["mention"] == "if_asked" else ""]
    return "; ".join(x for x in parts if x)


def may_post(pb: dict | None, name: str) -> bool:
    if not pb:
        return True
    s = sub(pb, name)
    return bool(s) and s["tier"] != "X" and s["post"] != "no"


def mentions_product(pb: dict, text: str) -> bool:
    flags = 0 if pb.get("mentions_case_sensitive") else re.I
    return any(re.search(p, text, flags) for p in pb.get("mentions") or [rf"\b{re.escape(pb['client'])}\b"])


def check(pb: dict, name: str, text: str, kind: str = "comment", thread_title: str = "") -> dict:
    """Lint a draft against the client's rules and the sub's playbook. `problems` must be fixed before it goes out (the agent
    refuses to deliver it); `warnings` are worth a second look."""
    problems: list[str] = []
    warnings: list[str] = []
    s = sub(pb, name)
    body = text or ""
    named = mentions_product(pb, body)
    if not s:
        warnings.append(f"No playbook for r/{name}: read its rules (research_a_community) before writing.")
    else:
        if s["tier"] == "X":
            problems.append(f"r/{s['name']} is on the avoid list: {s['fit']}")
        if kind == "post" and s["post"] == "no":
            problems.append(f"r/{s['name']}: {s['post_rule']}")
        if named:
            m = s["mention"]
            if m == "never":
                problems.append(f"r/{s['name']} never allows naming {pb['title']}: {s['mention_rule']}")
            elif m == "mod_approval" and not s.get("approved"):
                problems.append(f"r/{s['name']} needs mod approval before naming {pb['title']} (not approved yet).")
            elif m == "promo_thread" and not PROMO_THREAD.search(thread_title or ""):
                problems.append(f"r/{s['name']} allows {pb['title']} only in its promotion thread; this thread doesn't look like one.")
            elif kind == "post" and s["post"] in ("help_only", "no"):
                problems.append(f"r/{s['name']}: posts must not name {pb['title']}.")
            elif m == "if_asked" and not ASKS.search(thread_title or "") and not planned_id(pb, body):
                problems.append(f"r/{s['name']} allows {pb['title']} only when the thread asks for a tool or a recommendation, and this "
                                f"title doesn't ({thread_title or 'no title given'!r}). Help without naming it.")
            elif m == "if_asked":
                warnings.append(f"r/{s['name']}: only name {pb['title']} if they asked for a recommendation (the title looks like a "
                                f"question; make sure the post really asks for one).")
        if not s["links_ok"] and LINK.search(body):
            problems.append(f"r/{s['name']}: no links.")
    if named and not DISCLOSURE.search(body):
        problems.append(f"Names {pb['title']} without saying we're involved. {pb['disclosure']}")
    for p in pb.get("banned_claims") or []:
        hit = re.search(p, body, re.I)
        if hit:
            problems.append(f"Claim not allowed: '{hit.group(0)}'. {pb['claims_note']}")
    for r in pb.get("style_rules") or []:
        hit = re.search(r["pattern"], body, re.I | re.M)
        if hit:
            (warnings if r.get("level") == "warning" else problems).append(f"{r.get('why') or 'Style rule'}: '{hit.group(0)}'")
    for p, why in AI_TELLS:
        if re.search(p, body, re.I | re.M):
            warnings.append(f"Sounds AI-written: {why}.")
    return dict(ok=not problems, names_product=named, problems=problems, warnings=warnings)


# ---------------------------------------------------------------- how much, when, and whether we may promote
def record(st, name: str, kind: str, text: str, now: float | None = None) -> None:
    """Note one comment, reply or post we made in a sub (and whether it named the product): what `mode` counts. A comment that
    is one of the plan's planned comments (same words) is marked done with its id."""
    pb = for_product(st.product)
    e = dict(t=now or time.time(), sub=(name or "").lower().removeprefix("r/"), kind=kind,
             promo=bool(pb and mentions_product(pb, text or "")))
    pid = planned_id(pb, text) if pb else None
    if pid:
        e["plan"] = pid
    st.sub_log.append(e)
    st.sub_log[:] = st.sub_log[-2000:]
    st.save()


def usage(log: list[dict], name: str, now: float | None = None) -> dict:
    """Our own activity in one sub: comments (replies count) and posts over the last 24h / 7d / 30d, product mentions, and
    plain comments ever."""
    now = now or time.time()
    n = (name or "").lower().removeprefix("r/")
    mine = [e for e in log if e.get("sub") == n]
    within = lambda e, d: now - e["t"] < d * DAY
    comments = [e for e in mine if e["kind"] in ("comment", "reply")]
    posts = [e for e in mine if e["kind"] == "post"]
    return dict(comments_day=sum(within(e, 1) for e in comments), comments_week=sum(within(e, 7) for e in comments),
                comments_month=sum(within(e, 30) for e in comments), posts_week=sum(within(e, 7) for e in posts),
                posts_month=sum(within(e, 30) for e in posts), promo_week=sum(within(e, 7) and e["promo"] for e in mine),
                promo_month=sum(within(e, 30) and e["promo"] for e in mine),
                plain_comments=sum(not e["promo"] for e in comments))


def account_ratio(pb: dict, st) -> dict:
    """The whole account's comments in this client's subs so far, and how many named the product (Reddit's 1 in 10 is per
    account, and some subs, e.g. r/elearning, write it into their rules)."""
    log = [e for e in (getattr(st, "sub_log", []) or []) if e["kind"] in ("comment", "reply")]
    return dict(limit=pb["promo_policy"].get("account_ratio") or 0, comments=len(log), promo=sum(bool(e["promo"]) for e in log))


def pace_block(pb: dict, st, name: str, now: float | None = None) -> str | None:
    """Why the account must wait before its next comment anywhere (its daily cap, the gap between comments, or the same sub
    twice in a row), or None. Replies to people who engaged with us don't count."""
    now = now or time.time()
    pace = account_pace(pb, st, now)
    mine = [e for e in (getattr(st, "sub_log", []) or []) if e["kind"] == "comment"]
    if pace["comments_per_day"] and sum(now - e["t"] < DAY for e in mine) >= pace["comments_per_day"]:
        return f"this account's {pace['comments_per_day']} comments for the last 24 hours are used (across all subs)"
    if not mine:
        return None
    last = max(mine, key=lambda e: e["t"])
    if pace["min_gap_minutes"] and now - last["t"] < pace["min_gap_minutes"] * 60:
        return f"last comment was {int((now - last['t']) // 60)} min ago: leave at least {pace['min_gap_minutes']} min between comments"
    if not pace["same_sub_in_a_row"] and last["sub"] == (name or "").lower().removeprefix("r/"):
        return f"the last comment was in r/{last['sub']} too: comment in another sub first (never two in a row in one sub)"
    return None


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def planned_id(pb: dict | None, text: str) -> str | None:
    """The plan comment these words are (posted word for word), or None."""
    want = _norm(text)
    for c in ((pb or {}).get("plan") or {}).get("comments") or []:
        if _norm(c["text"]) == want:
            return c["id"]
    return None


def plan_week(pb: dict, now: float | None = None) -> int:
    """The plan's week now: 1 in the week of plan.start, 0 before it."""
    p = pb.get("plan") or {}
    if not p.get("start"):
        return 0
    today = datetime.fromtimestamp(now or time.time(), ZoneInfo(pb["timezone"])).date()
    d = (today - date.fromisoformat(p["start"])).days
    return 0 if d < 0 else d // 7 + 1


def plan_status(pb: dict, st, now: float | None = None) -> dict | None:
    """Where the account is in the client's dated plan: this week's planned comments still to post (and any overdue), how many
    fresh plain comments to add this week, and the account's product-mention ratio so far."""
    p = pb.get("plan")
    if not p:
        return None
    now = now or time.time()
    week = plan_week(pb, now)
    log = getattr(st, "sub_log", []) or []
    done = {e["plan"] for e in log if e.get("plan")}
    start = date.fromisoformat(p["start"])
    ws = start + timedelta(days=7 * (max(week, 1) - 1))
    this_week = [e for e in log if e["kind"] == "comment" and now - e["t"] < 7 * DAY]
    fresh = sum(not e.get("plan") for e in this_week)
    lo_hi = p["fresh_per_week"].get(str(week)) or p["fresh_per_week"].get(week) or [0, 0]
    item = lambda c: dict(id=c["id"], sub=c["sub"], thread=c["thread"], url=c["url"] or None, tier=c["tier"], names_product=c["promo"],
                          week=c["week"], text=c["text"], how=c["how"], check=c["check"] or None, if_reply=c["if_reply"])
    today = datetime.fromtimestamp(now, ZoneInfo(pb["timezone"])).date().isoformat()
    is_due = lambda c: c["due"] <= today if c.get("due") else 1 <= c["week"] <= week
    late = lambda c: c["due"] < today if c.get("due") else c["week"] < week
    r = role(pb, st)
    mine = [c for c in p.get("comments") or [] if c["lane"] in ("", r)]
    todo = sorted((c for c in mine if c["id"] not in done and is_due(c)), key=lambda c: (c.get("due") or "", c["week"]))
    due = []
    for c in todo:
        d = dict(item(c), due=c.get("due") or None, late=late(c))
        if c["promo"]:  # names Leap: say now if the rules hold it, so it isn't tried and refused
            m = mode(pb, c["sub"], st, now)
            if m["mode"] != "promo":
                d["waiting"] = " | ".join(m["why"])
        due.append(d)
    karma = [dict(sub=s["name"], needs=s["min_karma"], short=karma_short(s, st)) for s in pb["subreddits"].values()
             if s["tier"] != "X" and karma_short(s, st)]
    return dict(week=week, of=p["weeks"], role=r, planned_for_this_account=len(mine), karma_to_build=karma, dates=f"{ws} to {ws + timedelta(days=6)}", started=week >= 1, ended=week > p["weeks"],
                due=due, overdue=[d["id"] for d in due if d["late"]],
                due_today=[d["id"] for d in due if d.get("due") == today], done=sorted(done),
                fresh_plain_this_week=dict(done=fresh, target=lo_hi), account_ratio=account_ratio(pb, st),
                checklist=p["checklist"], weekly=p["weekly"] if datetime.fromtimestamp(now, ZoneInfo(pb["timezone"])).weekday() == 0 else [],
                note="Post each planned comment word for word with opportunity_add(url, draft=text) on its thread. No url yet: find "
                     "the thread by its title in the sub; if it's dead, locked or gone, skip it (don't move the words to another thread).")


def dm_block(st, lead: dict, text: str) -> str | None:
    """Why this account's client playbook refuses this first DM, or None (no playbook or no DM policy: None)."""
    pb = for_product(getattr(st, "product", None))
    if not pb:
        return None
    if role(pb, st) == "plain":
        return f"this is a plain account for {pb['title']}: it doesn't DM about it (the promo account does)"
    pol, u = pb["dm_policy"], (lead.get("username") or "").lower()
    eng = [e for e in (getattr(st, "engagements", []) or []) if (e.get("author") or "").lower() == u]
    if pol["only_after_reply"] and not eng and lead.get("source") != "inbound" and lead.get("status") != "replied":
        return f"{pb['title']} DMs go only to people who replied to one of our comments (or wrote to us first); u/{lead.get('username')} hasn't"
    if pol["never_from_tiers"] and eng:
        titles = {_norm(e.get("title")) for e in eng}
        for c in (pb.get("plan") or {}).get("comments") or []:
            if c["tier"] in pol["never_from_tiers"] and _norm(c["thread"]) in titles:
                return f"u/{lead.get('username')} replied on a tier {c['tier']} thread ({c['id']}): reply in the thread only, never DM"
    body = text or ""
    if pol["max_chars"] and len(body) > pol["max_chars"]:
        return f"the DM is {len(body)} characters: keep it under {pol['max_chars']}"
    if pol["must_disclose"] and not DISCLOSURE.search(body):
        return f"the first DM must say we work with {pb['title']}: {pb['disclosure']}"
    if pol["no_links"] and LINK.search(body):
        return "no links in the first DM"
    for r in pb.get("style_rules") or []:
        hit = re.search(r["pattern"], body, re.I | re.M)
        if hit and r.get("level", "problem") == "problem":
            return f"{r.get('why') or 'Style rule'}: '{hit.group(0)}'"
    return None


def _local(sch: dict, now: float) -> datetime:
    return datetime.fromtimestamp(now, ZoneInfo(sch["tz"]))


def _in_blocks(blocks: list[str], hour: int) -> bool:
    for b in blocks:
        a, z = (int(x) for x in b.split("-"))
        if (a <= hour < z) if a < z else (hour >= a or hour < z):
            return True
    return False


def _open(blocks: list[str], days: list[str], t: datetime) -> bool:
    """Inside one of these blocks on one of these days. A block that runs past midnight (e.g. "23-03") belongs to the day it
    started: Fri 23-03 includes Sat 01:00."""
    today, yesterday = WEEKDAYS[t.weekday()], WEEKDAYS[(t.weekday() - 1) % 7]
    for b in blocks:
        a, z = (int(x) for x in b.split("-"))
        if a < z:
            if a <= t.hour < z and today in days:
                return True
        elif (t.hour >= a and today in days) or (t.hour < z and yesterday in days):
            return True
    return False


def open_now(s: dict, kind: str, now: float | None = None) -> bool:
    """Is it a time to do this here (the sub's own clock)? kind: comment or post."""
    sch = s["schedule"]
    t = _local(sch, now or time.time())
    if kind == "post":
        return _open(sch["post_hours"], sch["post_days"], t)
    return _open(sch["comment_hours"], sch.get("comment_days") or list(WEEKDAYS), t)


def next_open(s: dict, kind: str, now: float | None = None) -> str | None:
    """When it next opens, in the sub's time ("Tue 15:00 Asia/Kolkata"); None if it's open now or never opens."""
    now = now or time.time()
    if open_now(s, kind, now):
        return None
    start = int(now // 3600 + 1) * 3600
    for h in range(0, 24 * 8):
        if open_now(s, kind, start + h * 3600):
            t = _local(s["schedule"], start + h * 3600)
            return f"{WEEKDAYS[t.weekday()]} {t:%H}:00 {s['schedule']['tz']}"
    return None


def mode(pb: dict, name: str, st, now: float | None = None) -> dict:
    """Where this account stands in this sub right now: mode (off | normal | promo), why not promo, what's used and left, and
    whether a comment or a post may go out now. `st` is the account's State (its sub_log, campaign day and karma)."""
    from .agent import campaign  # the campaign's day count; imported here (campaign imports this module)
    now = now or time.time()
    s = sub(pb, name)
    if not s:
        return dict(sub=name, mode="normal", known=False, why=[f"r/{name} isn't in {pb['client']}'s playbook: never name the product there"],
                    left=None, comment_open=True, post_open=False)
    lim, pr, u = s["limits"], s["promo"], usage(getattr(st, "sub_log", []) or [], s["name"], now)
    left = dict(comments_today=max(0, min(lim["comments_per_day"] - u["comments_day"], lim["comments_per_week"] - u["comments_week"])),
                posts=max(0, min(lim["posts_per_week"] - u["posts_week"], lim["posts_per_month"] - u["posts_month"])),
                promo_this_week=max(0, lim["promo_per_week"] - u["promo_week"]))
    out = dict(sub=s["name"], tier=s["tier"], known=True, limits=lim, used=u, left=left,
               comment_open=open_now(s, "comment", now), post_open=open_now(s, "post", now),
               next_comment_window=next_open(s, "comment", now), next_post_window=next_open(s, "post", now),
               post_allowed=s["post"] != "no" and s["tier"] != "X", mention=s["mention"], mention_rule=s["mention_rule"],
               min_karma=s["min_karma"], karma_short=karma_short(s, st))
    if pb["pace"]["plain_any_day"]:
        anyday = _any_day(s)
        out.update(plain_comment_open=open_now(anyday, "comment", now), next_plain_comment_window=next_open(anyday, "comment", now))
    if s["tier"] == "X":
        return dict(out, mode="off", why=[f"avoid: {s['fit']}"])
    day = campaign.day_of(st, now) if getattr(st, "campaign", None) else 0
    karma = (getattr(st, "campaign", None) or {}).get("karma")
    why: list[str] = []
    if role(pb, st) == "plain":
        why.append(f"this account is a plain account for {pb['title']}: it never names the product (another account does)")
    elif s["mention"] == "never":
        why.append("this sub never allows naming the product")
    else:
        if s["mention"] == "mod_approval" and not s.get("approved"):
            why.append("needs the mods' OK first (set approved once they give it)")
        if day < pr["min_day"]:
            why.append(f"campaign day {day}: promotion starts on day {pr['min_day']}")
        if pr["min_karma"] and (karma is None or karma < pr["min_karma"]):
            why.append(f"account karma {'unknown' if karma is None else karma}: needs {pr['min_karma']}")
        if u["plain_comments"] < pr["warmup_comments"]:
            why.append(f"{u['plain_comments']} plain comments here so far: needs {pr['warmup_comments']} before naming the product")
        if not left["promo_this_week"]:
            why.append(f"this week's {lim['promo_per_week']} product mention(s) here are used")
        if pr["ratio"] and (u["promo_month"] + 1) * pr["ratio"] > u["comments_month"] + 1:
            why.append(f"at most 1 in {pr['ratio']} of our comments here may name the product "
                       f"({u['promo_month']} of {u['comments_month']} in 30 days)")
        if pr.get("days") and WEEKDAYS[_local(s["schedule"], now).weekday()] not in pr["days"]:
            why.append(f"product mentions only on {', '.join(pr['days'])}")
        today = _local(s["schedule"], now).date().isoformat()
        if pr.get("from_date") and today < pr["from_date"]:
            why.append(f"product mentions start on {pr['from_date']}")
        if pr.get("until_date") and today > pr["until_date"]:
            why.append(f"product mentions here ended on {pr['until_date']}")
        per_day = pr.get("max_per_day") or 0
        if per_day and sum(1 for e in getattr(st, "sub_log", []) or [] if e["promo"] and now - e["t"] < DAY) >= per_day:
            why.append(f"this account already named the product {per_day}x in the last 24 hours")
        acc = account_ratio(pb, st)
        if acc["limit"] and (acc["promo"] + 1) * acc["limit"] > acc["comments"] + 1:
            why.append(f"at most 1 in {acc['limit']} of this account's comments may name the product "
                       f"({acc['promo']} of {acc['comments']} so far): add plain comments first")
    return dict(out, mode="normal" if why else "promo", why=why)


def profile_of(st) -> int | None:
    """The profile id this State belongs to (its file is HOME/profiles/<id>/data/pigeon.json)."""
    path = getattr(st, "path", None)
    try:
        return int(Path(path).parent.parent.name) if path else getattr(st, "profile", None)
    except ValueError:
        return None


def account_pace(pb: dict, st, now: float | None = None) -> dict:
    """The client's pace, with this account's own overrides (accounts[].pace): each account has its own limits. A ramp
    ({campaign day: comments a day}) eases a young account in: the cap is the ramp's step for today, never above comments_per_day."""
    from .agent import campaign
    pid = profile_of(st)
    own = next((a.get("pace") or {} for a in pb.get("accounts") or [] if a["profile"] == pid), {})
    pace = {**pb["pace"], **own}
    ramp = pace.get("ramp") or {}
    if ramp and getattr(st, "campaign", None):
        day = campaign.day_of(st, now or time.time())
        steps = [v for d, v in sorted((int(d), v) for d, v in ramp.items()) if d <= day]
        if steps:
            pace["comments_per_day"] = min(steps[-1], pace["comments_per_day"] or steps[-1])
            pace["today"] = f"campaign day {day}: {pace['comments_per_day']} comments a day (ramp)"
    return pace


def role(pb: dict, st) -> str:
    """This account's role for the client: promo (may name it) or plain (never does). No accounts listed: promo. Listed accounts
    but not this one: plain (an account nobody assigned never promotes)."""
    if not pb.get("accounts"):
        return "promo"
    pid = profile_of(st)
    return next((a["role"] for a in pb["accounts"] if a["profile"] == pid), "plain")


def karma_short(s: dict, st) -> str | None:
    """Why the account can't comment here yet for lack of karma (the sub's stated minimum), or None. Unknown karma: None."""
    k = (getattr(st, "campaign", None) or {}).get("karma")
    if s.get("min_karma") and k is not None and k < s["min_karma"]:
        return f"r/{s['name']} needs {s['min_karma']} karma to comment and the account has {k}"
    return None


def _any_day(s: dict) -> dict:
    return dict(s, schedule=dict(s["schedule"], comment_days=list(WEEKDAYS)))


def status(st, now: float | None = None) -> dict | None:
    """Every sub in the account's client playbook, with its mode now. None without a playbook."""
    pb = for_product(st.product)
    if not pb:
        return None
    subs = sorted(pb["subreddits"].values(), key=lambda s: (s["tier"], -(s.get("subscribers") or 0)))
    return dict(client=pb["client"], role=role(pb, st), pace=account_pace(pb, st, now), dm_policy=pb["dm_policy"], ground_rules=pb["ground_rules"],
                plan=plan_status(pb, st, now), subreddits=[mode(pb, s["name"], st, now) for s in subs])


def guard(st, name: str, text: str, kind: str, thread_title: str = "", now: float | None = None) -> None:
    """Raise Blocked if this account's client playbook refuses this text in this sub now. No playbook: no-op.
    kind: comment, reply (answering someone who engaged with us: no caps or hours, the same naming rules) or post."""
    pb = for_product(getattr(st, "product", None))
    if not pb:
        return
    r = check(pb, name, text, kind, thread_title)
    if r["problems"]:
        raise Blocked(f"Not posting in r/{name} ({pb['client']} playbook): " + " | ".join(r["problems"]), rewrite=True)
    m = mode(pb, name, st, now)
    if m["mode"] == "off":
        raise Blocked(f"r/{name} is off-limits for {pb['client']}: {' | '.join(m['why'])}", rewrite=True)
    if r["names_product"] and m["mode"] != "promo":
        raise Blocked(f"r/{name} is in normal mode for this account (no product mentions): {' | '.join(m['why'])}. "
                      f"Rewrite it without naming {pb['title']}.", rewrite=True)
    if not m["known"] or kind == "reply":
        return
    if m["karma_short"]:
        raise Blocked(f"{m['karma_short']}: build karma in the subs that ask for none first (aim to have it by campaign day "
                      f"{pb['pace']['karma_by_day']}), then come back", rewrite=False)
    if kind == "post":
        if not m["left"]["posts"]:
            raise Blocked(f"r/{name}: post limit reached ({m['limits']['posts_per_week']}/week, {m['limits']['posts_per_month']}/month)", rewrite=False)
        if not m["post_open"]:
            raise Blocked(f"r/{name}: not a posting time here; next window {m['next_post_window']}", rewrite=False)
    else:
        p = pace_block(pb, st, m["sub"], now)
        if p:
            raise Blocked(p, rewrite=False)
        if not m["left"]["comments_today"]:
            raise Blocked(f"r/{name}: comment limit reached ({m['limits']['comments_per_day']}/day, {m['limits']['comments_per_week']}/week)", rewrite=False)
        plain = not r["names_product"] and not planned_id(pb, text) and "plain_comment_open" in m
        if not (m["plain_comment_open"] if plain else m["comment_open"]):
            nxt = m["next_plain_comment_window"] if plain else m["next_comment_window"]
            raise Blocked(f"r/{name}: dead hours here; next window {nxt}", rewrite=False)


# ---------------------------------------------------------------- research for a new client
def timing_from(posts: list[dict], tz: str) -> dict:
    """Rhythm from a sub's recent posts ({created_utc, num_comments}): volume, and which 3-hour blocks and weekdays get more
    discussion than the sub's median. Few posts = a note instead of numbers (don't time a sub on noise)."""
    if len(posts) < 40:
        return dict(tz=tz, posts_in_sample=len(posts), note=f"only {len(posts)} recent posts: too few to time. Comment on fresh posts whenever you see them.")
    zone = ZoneInfo(tz)
    ts = sorted(p["created_utc"] for p in posts)
    span = max(1.0, (ts[-1] - ts[0]) / DAY)
    med = sorted(p.get("num_comments") or 0 for p in posts)[len(posts) // 2]
    by_b: dict[str, list[int]] = {}
    by_d: dict[str, list[int]] = {}
    for p in posts:
        t = datetime.fromtimestamp(p["created_utc"], zone)
        hit = int((p.get("num_comments") or 0) > med)
        by_b.setdefault(BLOCKS[t.hour // 3], []).append(hit)
        by_d.setdefault(WEEKDAYS[t.weekday()], []).append(hit)
    rate = lambda xs: round(sum(xs) / len(xs), 2)
    blocks = {b: rate(v) for b, v in by_b.items() if len(v) >= 4}
    days = {d: rate(v) for d, v in by_d.items() if len(v) >= 4}
    vol = {b: len(by_b.get(b, [])) for b in BLOCKS}
    rb, rd = sorted(blocks, key=lambda b: -blocks[b]), sorted(days, key=lambda d: -days[d])
    return dict(tz=tz, posts_in_sample=len(posts), days_in_sample=round(span, 1), posts_per_day=round(len(posts) / span, 1),
                median_comments=med, best_hours=rb[:2], quiet_hours=[b for b in BLOCKS if vol[b] <= max(1, len(posts) // 40)],
                best_days=rd[:2], weak_days=rd[-1:] if len(rd) > 3 else [], hit_rate_by_3h=blocks, hit_rate_by_day=days)


def sub_facts(reddit_json, name: str, tz: str = "UTC") -> dict:
    """What a sub is and allows, from Reddit itself: about, every rule in full, and its recent rhythm (for `timing`)."""
    try:
        about = reddit_json(f"/r/{name}/about.json")["data"]
    except Exception as e:
        return dict(name=name, error=f"couldn't read r/{name}: {e}")
    try:
        rules = [dict(name=r.get("short_name", ""), text=r.get("description") or "", applies_to=r.get("kind", "all"))
                 for r in reddit_json(f"/r/{name}/about/rules.json")["rules"]]
    except Exception:
        rules = []
    try:
        posts = [c["data"] for c in reddit_json(f"/r/{name}/new.json?limit=100")["data"]["children"]]
    except Exception:
        posts = []
    return dict(name=about.get("display_name") or name, subscribers=about.get("subscribers") or 0, type=about.get("subreddit_type"),
                nsfw=bool(about.get("over18")), submission_type=about.get("submission_type"),
                description=(about.get("public_description") or "")[:600], sidebar=(about.get("description") or "")[:4000],
                rules=rules, timing=timing_from([p for p in posts if p.get("created_utc")], tz),
                titles=[p.get("title", "")[:140] for p in posts[:30]])
