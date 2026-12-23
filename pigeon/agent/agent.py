"""The agent loop: a port of the extension's lib/agent.ts. It drives one Reddit tab through Bridge."""
from __future__ import annotations

import random
import re
import time

from . import brain, cadence, campaign, governor, ops
from .bridge import Bridge, Stop, clamp, lognormal
from .central import CentralBrain, Unreachable
from .llm import Llm
from .state import State
from .. import communities
from ..reddit_only import enter_reddit, is_reddit_url

REDDIT = "https://www.reddit.com"


_TIME = re.compile(r"\b\d+\s*(s|m|h|d|w|mo|y)\b|\b(yesterday|just now|now|today)\b", re.I)



def typing_timeout(text: str, base: float) -> float:
    """How long a typed action may take. The hands type like a person (persona.ts: 2.2 to 7.5 chars/s, plus thinking pauses,
    typos and a proofread), so a fixed limit cut long drafts off mid-typing and they were never sent (Leap2, 23 Dec: 911 chars
    against 180 s). About 0.75 s a character covers the slowest persona; the base stays the floor for short texts."""
    return min(max(base, 90 + 0.75 * len(text or "")), 1800)

def room_replied(text: str, unread: bool, lead: dict) -> bool:
    """Did the person answer? Judged from a chat-list row, without relying on an unread badge: the row names them, and its
    preview isn't our own message ("You: ..." or our text), so they spoke last. Read or unread."""
    flat = " ".join(text.split())
    m = re.search(rf"(?<![\w-]){re.escape(lead['username'])}(?![\w-])", flat, re.I)
    if not m:
        return False
    rest = _TIME.sub("", (flat[:m.start()] + " " + flat[m.end():])).strip(" :·-–\n")
    mine = (lead.get("message") or "").lower().strip()[:25]
    if re.search(r"(^|\s)you\s*[:·]", rest, re.I) or (mine and mine in rest.lower()):
        return False  # the last message in that room is ours
    return bool(unread) or len(rest) >= 3


class TeamHold(Exception):
    """A team-wide limit stopped a DM. scope 'team': stop DMs this session; 'subreddit': skip just that subreddit's leads."""

    def __init__(self, scope: str, reason: str):
        super().__init__(reason)
        self.scope, self.reason = scope, reason


class _Outcome(Stop):
    """Stop the session after a definite DM outcome (rate limit, captcha, repeated failures)."""


class Agent:
    def __init__(self, bridge: Bridge, st: State, llm: Llm | None, central: CentralBrain | None = None, diag_dir=None):
        self.b, self.st, self.llm, self.central, self.diag_dir = bridge, st, llm, central, diag_dir
        self.upvotes = 0
        self.opp_drafts = 0
        self.fails = 0
        self.deferred: set[str] = set()  # leads parked this session by a per-subreddit team limit
        self.upvote_limit: int | None = None  # a campaign session's: what today's quota leaves (else the per-session setting)
        self.upvote_ok = True  # random upvotes come from the home feed only: False while reading a community's feed

    def record(self, action: str, detail: str = "") -> bool:
        return self.st.record_activity(action, detail, central=self.central)

    @property
    def s(self) -> dict:
        return self.st.settings

    def _need_llm(self) -> Llm:
        if not self.llm:
            raise RuntimeError("No DeepSeek key: `pigeon agent config --deepseek-key KEY` or set DEEPSEEK_API_KEY.")
        return self.llm

    def snap(self, label: str) -> None:
        """When something fails on a real page, keep a screenshot and the HTML so it can be diagnosed afterwards."""
        if self.diag_dir:
            path = self.b.snapshot(self.diag_dir, label)
            if path:
                self.st.log("info", f"Saved a snapshot of the page for debugging: {path}.png / .html")

    @property
    def ctx(self) -> ops.Ctx:
        return ops.Ctx(self.st, self.llm, self.central)

    # ---------------------------------------------------------------- brain glue
    def ingest(self, entries: list[dict]) -> dict[str, dict]:
        """Score new authors and queue the ones that clear min_fit. Returns scores by item id."""
        mine = self.s["my_username"].lower()
        own = {mine} | (self.central.own_usernames() if self.central else set())
        fresh, seen = [], set()
        for e in entries:
            if (not e["author"] or e["author"].lower() in own or len(e["text"].strip()) < 25 or e["id"] in seen
                    or self.st.was_contacted(e["author"])):
                continue
            seen.add(e["id"])
            fresh.append(e)
        out: dict[str, dict] = {}
        if self.central and fresh:  # don't spend model calls on people the team already reached or is already working on
            names = sorted({e["author"] for e in fresh})
            skip = {k.lower() for k in self.central.seen("dm", names)} | {k.lower() for k in self.central.seen_other("lead", names)}
            if skip:
                self.st.log("info", f"Skipping {len(skip)} people the team already contacted or queued")
                fresh = [e for e in fresh if e["author"].lower() not in skip]
        if not fresh:
            return out
        results = brain.score_items(self._need_llm(), self.st.product,
                                    [{k: e[k] for k in ("id", "kind", "author", "subreddit", "title", "text")} for e in fresh])
        self.st.bump("scanned", len(fresh))
        by_id = {e["id"]: e for e in fresh}
        for r in results:
            out[r["id"]] = r
            e = by_id.get(r["id"])
            if not e or not r.get("dm_ok") or r.get("fit", 0) < self.s["min_fit"]:
                continue
            old = self.st.get_lead(e["author"])
            if old and (old["status"] != "queued" or old["fit"] >= r["fit"]):
                continue
            if not old and self.central:  # tell the team this person is ours to work, so no other account queues them too
                try:
                    cl = self.central.claim("lead", e["author"], subreddit=e["subreddit"], title=e["post_title"], url=e["post_url"])
                except Unreachable:
                    cl = None  # a lead claim is a courtesy; the DM claim is the one that must hold
                if cl is not None:
                    if not cl.ok:
                        continue  # someone else queued them first, or they are one of our own accounts
                    self.central.finish(cl, "done")
            self.st.put_lead(dict(username=e["author"], subreddit=e["subreddit"], post_url=e["post_url"],
                                  post_title=e["post_title"], snippet=e["text"][:600], fit=r["fit"], intent=r.get("intent", ""),
                                  reason=r.get("reason", ""), status="queued", source=e.get("source", "browse"), created_at=time.time()))
            if not old:
                self.st.bump("leads")
                self.st.log("ok", f"Lead u/{e['author']} · fit {r['fit']} · {r.get('reason', '')}")
        return out

    def pick_subreddit(self) -> dict | None:
        on = [x for x in self.st.subreddits if x["enabled"]]
        if not on:
            return None
        pool = sorted(on, key=lambda x: x.get("last_visited") or 0)[:4]
        return random.choices(pool, weights=[x["score"] + 10 for x in pool])[0]

    def maybe_upvote(self, scope: str, permalink: str, author: str = "", commented: bool = False) -> None:
        """One upvote, within today's random quota and only from the home feed. `commented`: the thread we just commented in gets
        its upvote regardless, and it does not count toward the quota."""
        limit = self.upvote_limit if self.upvote_limit is not None else self.s["max_upvotes_per_session"]
        if not self.s["upvotes"] or (not commented and (not self.upvote_ok or self.upvotes >= limit)):
            return
        claim = None
        if self.central:  # one upvote per post/comment from the whole team (several accounts piling on looks like brigading)
            try:
                claim = self.central.claim("upvote", permalink, target_user=author)
            except Unreachable:
                return  # an upvote isn't worth risking a double
            if not claim.ok:
                return
        ok = False
        try:
            r = self.b.cmd({"cmd": "upvote", "scope": scope, "permalink": permalink}, 30)
            ok = bool(r and r.get("ok"))
            if ok and not r.get("already"):
                if not commented:
                    self.upvotes += 1
                    self.st.bump("upvotes")
                    d = self.st.get_daily()
                    d["upvotes"] = d.get("upvotes", 0) + 1  # today's, for the campaign's quota
                self.record("action.upvote", f"{scope} {permalink}")
        finally:
            if claim:
                self.central.finish(claim, "done" if ok else "failed")

    def maybe_draft_opportunity(self, post: dict, r: dict) -> None:
        if not r.get("comment_fit") or self.opp_drafts >= 5 or any(o["id"] == post["id"] for o in self.st.opportunities):
            return
        if self.central and (self.central.seen("comment", [post["permalink"]]) or post["author"].lower() in self.central.own_usernames()):
            return  # the team already commented in this thread, or it's one of our own accounts' posts
        if self.s.get("writer") == "claude":  # finding is ours, writing is Claude's: queue the thread with an empty draft
            d = {"comment": "", "why": r.get("reason", "")}
        else:
            d = brain.draft_comment(self._need_llm(), self.st.product, post, self.ctx.team(post["subreddit"]))
            if not d.get("comment"):
                return
        self.opp_drafts += 1
        self.st.opportunities.insert(0, dict(
            id=post["id"], post_url=REDDIT + post["permalink"], title=post["title"], subreddit=post["subreddit"],
            author=post["author"], draft=d["comment"], why=d.get("why", ""), status="pending", created_at=time.time(),
            snippet=(post.get("body") or "")[:1500]))  # what the post says, for whoever writes the comment
        del self.st.opportunities[100:]
        self.st.save()
        self.st.log("info", f"Comment opportunity drafted in r/{post['subreddit']}: {post['title'][:60]}")

    # ---------------------------------------------------------------- browsing
    def visit_subreddit(self, sub: dict) -> None:
        name = sub["name"]
        self.st.log("info", f"Browsing r/{name}")
        self.record("action.browse", f"r/{name}")
        self.b.hud(f"🕊 Browsing <b>r/{name}</b>")
        self.b.open_sub(name)
        sub["last_visited"] = time.time()
        self.st.save()

        br = self.b.cmd({"cmd": "browse", "maxPosts": 25, "seconds": round(clamp(lognormal(36, 0.35), 18, 85))}, 300)
        posts = br.get("posts") or []
        self.st.log("info", f"Read {len(posts)} posts in r/{name}")
        self.record("action.browse", f"r/{name} ({len(posts)} posts scanned)")
        if not posts:
            self.st.log("warn", f"No posts could be read in r/{name} — Reddit's DOM may have changed or the page didn't load.")
            self.record("infra.error", f"no posts readable in r/{name}")
            self.snap(f"no-posts-{name}")
            return

        if self.s.get("writer") == "claude":
            return self._browse_like_a_person(name, posts)  # Claude finds and grades; this session just behaves like a person on the sub
        self.b.hud(f"🕊 Reading people in <b>r/{name}</b>…")
        results = self.ingest([dict(id=p["id"], kind="post", author=p["author"], subreddit=p.get("subreddit") or name,
                                    title=p["title"], text=p.get("body") or p["title"], post_url=p["permalink"],
                                    post_title=p["title"]) for p in posts])
        ranked = sorted(((p, results[p["id"]]) for p in posts
                         if p["id"] in results and results[p["id"]].get("fit", 0) >= max(40, self.s["min_fit"] - 15)),
                        key=lambda x: -x[1]["fit"])[:2]

        for p, r in ranked:
            self.b.check()
            self.b.hud(f"🕊 Reading <b>{p['title'][:40]}…</b>")
            self.b.click_nav(p["permalink"], REDDIT + p["permalink"])
            rp = self.b.cmd({"cmd": "readPost"}, 240)
            dwell = rp.get("dwell") or rp.get("seconds") or 30
            self.record("action.read", f"r/{name}: '{p['title'][:60]}' ({dwell}s)")
            if r["fit"] >= 75:
                self.maybe_upvote("post", p["permalink"], p["author"])
            self.maybe_draft_opportunity(rp.get("post") or p, r)
            cr = self.ingest([dict(id=c["id"], kind="comment", author=c["author"], subreddit=p.get("subreddit") or name,
                                   title=p["title"], text=c["text"], post_url=c["permalink"], post_title=p["title"])
                              for c in rp.get("comments") or []])
            authors = {c["id"]: c["author"] for c in rp.get("comments") or []}
            for cid in [k for k, v in cr.items() if v.get("fit", 0) >= 80 and v.get("dm_ok")][:2]:
                self.maybe_upvote("comment", cid, authors.get(cid, ""))
            self._back_to_listing(last=p is ranked[-1][0])

    def wander(self, why: str, lo: float = 300, hi: float = 900) -> None:
        """Before and after a comment, scroll around Reddit like a person for a random 5-15 minutes (founder): the home feed or one of
        the account's own subs, read a couple of posts, back, again, until the time is spent. Nothing is written or scored here."""
        try:
            self._wander(why, random.uniform(lo, hi))
        except Stop:
            raise
        except Exception as e:  # scrolling is never a reason to skip or fail the comment
            self.st.log("warn", f"wander {why}: {e}")

    def _wander(self, why: str, secs: float) -> None:
        end = time.time() + secs
        self.st.log("info", f"Scrolling around for {secs / 60:.0f} min {why}")
        self.record("action.browse", f"wander {secs / 60:.0f} min {why}")
        while time.time() < end - 30:
            self.b.check()
            sub = self.pick_subreddit() if random.random() < 0.6 else None
            name = sub["name"] if sub else "home"
            try:
                self.b.hud("🕊 Scrolling around" + (f" <b>r/{name}</b>" if sub else ""))
                if sub:
                    self.b.open_sub(name)
                else:
                    self.b.navigate(f"{REDDIT}/")
                left = max(18, min(85, end - time.time()))
                br = self.b.cmd({"cmd": "browse", "maxPosts": 25, "seconds": round(clamp(lognormal(36, 0.35), 18, left))}, 300)
                posts = br.get("posts") or []
                if posts and end - time.time() > 60:
                    self._browse_like_a_person(name, posts)
            except Stop:
                raise
            except Exception as e:  # a page that didn't load is no reason to skip the comment
                self.st.log("warn", f"wander on {name}: {e}")
                self.b.wait(min(20, max(1, end - time.time())))

    def _back_to_listing(self, last: bool) -> None:
        """Done with a post: back to the feed it came from (Reddit's back arrow, or the browser's), as a person does before opening the
        next one, instead of jumping straight from post to post. After the last post of a visit, usually back as well."""
        if last and random.random() < 0.3:
            return
        self.b.hud("🕊 Back to the feed")
        how = self.b.back()
        self.record("action.nav", f"back ({how})")

    def _browse_like_a_person(self, name: str, posts: list[dict]) -> None:
        """Warm-up behaviour without grading: open a couple of posts, read them for a human-length time, sometimes upvote.
        Nobody is queued and nothing is scored: finding is Claude's job (leads_add / opportunity_add)."""
        picks = random.sample(posts, min(2, len(posts)))
        self.upvote_ok = name == "home"
        for i, p in enumerate(picks):
            self.b.check()
            self.b.hud(f"🕊 Reading <b>{p['title'][:40]}…</b>")
            self.b.click_nav(p["permalink"], REDDIT + p["permalink"])
            rp = self.b.cmd({"cmd": "readPost"}, 240)
            self.record("action.read", f"r/{name}: '{p['title'][:60]}' ({rp.get('dwell') or rp.get('seconds') or 30}s)")
            if random.random() < 0.5:
                self.maybe_upvote("post", p["permalink"], p["author"])
            self._back_to_listing(last=i == len(picks) - 1)

    # ---------------------------------------------------------------- DMs
    def prepare_queued(self, limit: int) -> None:
        if self.s.get("writer") == "claude":
            return  # Claude writes the DMs: queued leads wait for lead_edit, they are not written here
        for l in [l for l in self.st.list_leads() if l["status"] == "queued"][:limit]:
            self.b.check()
            try:
                status = ops.write_message(self.ctx, l)
            except Exception as e:
                self.st.log("warn", f"Could not write DM for u/{l['username']}: {e}")
                continue
            self.st.save()
            self.st.log("info", {"draft": "Draft ready for approval", "ready": "Message ready",
                                 "skipped": "Skipped (team already contacted)"}[status] + f": u/{l['username']}")

    def send_dm(self, lead: dict, guards: bool = True) -> None:
        """guards=False (the NestCRM calendar): no already-messaged check, no client DM rules, no team claim."""
        u = lead["username"]
        if not guards:
            self._send_dm(lead)
            return
        if self.st.contacted.get(u.lower()) is not None:  # this account already messaged them (maybe before a Clear)
            self.st.patch_lead(u, status="skipped", error="this account already messaged them")
            self.st.log("info", f"Skipped u/{u}: already messaged from this account")
            return
        why = communities.dm_block(self.st, lead, lead.get("message") or "")  # the client's DM rules (who, how long, disclosure)
        if why:
            self.st.patch_lead(u, status="skipped", error=why)
            self.st.log("info", f"Not messaging u/{u}: {why}")
            return
        claim = None
        if self.central:  # reserve the person for this account first; refuse to send if we can't be sure nobody else has
            try:
                claim = self.central.claim("dm", u, subreddit=lead["subreddit"], title=lead["post_title"],
                                           body=lead["message"], url=lead["post_url"])
            except Unreachable as e:
                self.st.log("error", f"{e}. Not sending, to avoid messaging someone twice.")
                raise Stop()
            if claim.limit:
                self.st.log("warn", f"DM to u/{u} held: {claim.why()}")
                raise TeamHold(claim.limit.get("scope", "team"), claim.why())
            if not claim.ok:
                self.st.patch_lead(u, status="skipped", error=claim.why())
                self.st.log("info", f"Skipped u/{u}: {claim.why()}")
                return
        try:
            self._send_dm(lead)
        finally:
            if claim:  # settle the claim from what actually happened; anything unconfirmed is released
                now = self.st.get_lead(u) or {}
                status = {"sent": "done", "skipped": "blocked"}.get(now.get("status"), "failed")
                self.central.finish(claim, status, now.get("error") or ("" if status == "done" else "interrupted"))

    def _send_dm(self, lead: dict) -> None:
        u = lead["username"]
        self.st.log("info", f"DMing u/{u}")
        self.b.hud(f"🕊 Messaging <b>u/{u}</b>")
        self.b.navigate(f"{REDDIT}/user/{u}/")
        res = self.b.cmd({"cmd": "dm", "text": lead["message"]}, typing_timeout(lead["message"], 240))
        if not res.get("ok") and res.get("code") == "no-chat-button":
            self.st.log("info", "No chat button; trying the message-compose page")
            self.b.navigate(f"{REDDIT}/message/compose/?to={u}")
            res = self.b.cmd({"cmd": "dm", "text": lead["message"]}, typing_timeout(lead["message"], 240))
        if res.get("ok"):
            self.fails = 0
            self.st.patch_lead(u, status="sent", sent_at=time.time(), error=None)
            governor.record_dm(self.st)
            self.st.bump("dms")
            self.st.log("ok", f"Sent DM to u/{u}")
            return
        code, err = res.get("code"), res.get("error") or res.get("code")
        self.st.bump("errors")
        self.st.patch_lead(u, status="skipped" if code == "blocked" else "failed", error=err)
        self.st.log("error", f"DM to u/{u} failed: {err}")
        if code not in ("rate-limit", "captcha", "blocked"):
            self.snap(f"dm-{code}")  # a missing button or composer usually means Reddit's markup changed
        if code == "rate-limit":
            governor.pause_for(self.st, 6 * 3600)
            self.record("safety.ratelimit", "Reddit rate limiting: paused DMs for 6 hours")
            self.st.log("warn", "Reddit is rate limiting DMs. Paused DMs for 6 hours.")
            raise _Outcome()
        if code == "captcha":
            governor.pause_for(self.st, 24 * 3600)
            self.record("safety.ratelimit", "Captcha shown: paused for 24 hours")
            self.st.log("warn", "Captcha shown. Paused for 24h — solve it by hand in this profile (`pigeon run ID`), then resume.")
            raise _Outcome()
        if code != "blocked":
            self.fails += 1
            if self.fails >= 3:
                governor.pause_for(self.st, 3600)
                self.record("safety.pause", "3 DM failures in a row: paused for 1 hour")
                self.st.log("warn", "DM flow failed 3 times in a row — Reddit's chat UI may have changed. Stopping. Check the log.")
                raise _Outcome()

    def dm_tick(self, limit: int) -> bool:
        """Returns True when it's pointless to keep trying DMs this session."""
        for _ in range(limit):
            self.b.check()
            g = governor.check_dm(self.st)
            if not g["ok"]:
                if g.get("hard"):
                    self.st.log("info", f"DMs held: {g['reason']}")
                    self.record("safety.governor", f"DMs held: {g['reason']}")
                return bool(g.get("hard"))
            ready = lambda: [l for l in self.st.list_leads() if l["status"] == "ready" and l.get("message")
                             and l["username"].lower() not in self.deferred]
            leads = ready()
            if not leads:
                self.prepare_queued(3)
                leads = ready()
            if not leads:
                return False
            try:
                self.send_dm(leads[0])
            except TeamHold as h:
                if h.scope == "team":
                    return True  # the whole team has sent enough for today: nothing more to do this session
                self.deferred.add(leads[0]["username"].lower())  # that subreddit is at its cap; try someone else
        return False

    # ---------------------------------------------------------------- session
    def sync_team(self) -> None:
        """Adopt the team's shared setup if a newer one was published. A no-op without the central brain."""
        if not self.central:
            return
        try:
            r = ops.team_pull(self.ctx)
            if r["pulled"]:
                self.st.log("info", r["out"])
                self.st.save()
        except Exception as e:
            self.st.log("warn", f"couldn't check the team setup: {e}")

    def identify(self) -> None:
        """Work out which Reddit user this profile is logged in as, and tell the team, so our own accounts never target each other."""
        if not self.s["my_username"]:
            try:
                name = self.b.reddit_json("/api/me.json")["data"]["name"]
                if name:
                    self.s["my_username"] = name
                    self.st.save()
                    self.st.log("info", f"Logged in as u/{name}")
            except Exception:
                self.st.log("warn", "Couldn't tell which Reddit user this is (not logged in?). Set it: `pigeon agent set ID my_username=NAME`.")
        if self.central and self.s["my_username"]:
            err = self.central.register_account(self.s["my_username"])
            if err:
                self.st.log("warn", f"Couldn't register u/{self.s['my_username']} with the team: {err}")

    def run(self, mode: str, minutes: float | None = None) -> None:
        self.sync_team()
        s = self.s
        if mode != "dm":
            if not self.st.product:
                raise RuntimeError("Set up the product first: `pigeon agent setup ID URL`.")
            if not any(x["enabled"] for x in self.st.subreddits):
                raise RuntimeError("No subreddits enabled. Run `pigeon agent setup ID URL` or enable some with `pigeon agent set`.")
        if s["warmup"] and not s["warmup_start"]:
            s["warmup_start"] = time.time()
            self.st.save()
        self.upvotes = self.opp_drafts = self.fails = 0
        self.deferred.clear()
        self.b.ready()
        if "reddit.com" not in self.b.page.url:  # same-origin for the username lookup, and where a person would start anyway
            self.b.navigate(f"{REDDIT}/", settle=(0.5, 3.0, 1.0))
        self.identify()
        end = time.time() + (minutes if minutes is not None else s["session_minutes"]) * 60
        self.st.log("info", f"Session started ({mode})")
        try:
            if s.get("auto_check_replies", True) and (any(l["status"] == "sent" for l in self.st.leads.values())
                                                      or any(o["status"] == "posted" for o in self.st.opportunities)):
                try:  # who answered since last time: keeps the shared reply record (and the writing context) current
                    self.check_replies()
                except Stop:
                    raise
                except Exception as e:
                    self.st.log("warn", f"Couldn't check replies: {e}")
            if mode == "dm":
                while time.time() < end:
                    if self.dm_tick(1):
                        break
                    g = governor.check_dm(self.st)
                    if not any(l["status"] in ("ready", "queued") for l in self.st.leads.values()):
                        break
                    self.b.hud("🕊 Waiting before the next DM…")
                    self.b.wait(5 if g["ok"] else min(g.get("wait", 20), 120))
                return
            while time.time() < end:
                self.b.check()
                sub = self.pick_subreddit()
                if not sub:
                    break
                self.visit_subreddit(sub)
                if mode == "full":
                    hard = self.dm_tick(2)
                    if hard and not governor.in_active_hours(s, cadence.wall(self.st.campaign)):
                        break
                self.b.wait(clamp(lognormal(7, 0.55), 3, 40))
            self.st.log("ok", "Session finished")
        except Stop:
            self.st.log("info", "Stopped")
        except Exception as e:
            self.st.log("error", str(e))
            self.st.bump("errors")
            raise
        finally:
            self.b.hud("")
            self.st.save()

    # ---------------------------------------------------------------- the campaign: today's work, by the schedule
    def read_karma(self) -> int | None:
        me = self.s.get("my_username")
        if not me:
            return None
        try:
            d = self.b.reddit_json(f"/user/{me}/about.json")["data"]
            k = int(d.get("total_karma") or (d.get("link_karma", 0) + d.get("comment_karma", 0)))
        except Exception as e:
            self.st.log("warn", f"Couldn't read this account's karma: {e}")
            return None
        self.st.campaign["karma"] = k
        self.st.save()
        return k

    def _note_timezone(self) -> None:
        """Remember the time zone the browser shows (it follows the proxy's exit IP): the cadence's waking hours."""
        try:
            zone = cadence.zone_for(timezone=self.b.page.evaluate("() => Intl.DateTimeFormat().resolvedOptions().timeZone"))
        except Exception:
            return
        self.st.rezone(browser_timezone=zone)

    def campaign(self, minutes: float | None = None) -> dict:
        """One session of the campaign. Pigeon never writes here: it delivers what Claude wrote (replies first, then comments, DMs
        and a post, each only as far as today's phase allows), then spends the rest of the session like a person on Reddit: browsing
        the account's subreddits, reading, upvoting, joining, and finding threads and people for Claude to write to. Returns today's plan."""
        self.sync_team()
        self.stopped = False
        self._note_timezone()
        campaign.start(self.st)
        self.st.campaign["ran"] = self.st.today()  # today's session happened: the scheduler won't start another
        self.st.save()
        self.upvotes = self.opp_drafts = self.fails = 0
        self.deferred.clear()
        self.b.ready()
        if not is_reddit_url(self.b.page.url):  # searched for reddit.com and clicked in: never a typed Reddit URL
            enter_reddit(self.b.page, log=lambda m: self.st.log("info", m))
            self.b.ready()
        self.identify()
        karma = self.read_karma()
        plan = campaign.today(self.st, karma)
        self.st.log("info", f"Campaign day {plan['day']}, {plan['phase']}: " + ", ".join(
            f"{k.replace('_min', ' min')} {plan['left'][k]}" for k in campaign.ACTIONS if plan["left"][k]) + " left today")
        self.record("campaign.day", f"day {plan['day']} ({plan['phase']})")
        end = time.time() + (minutes if minutes is not None else self.s["session_minutes"]) * 60
        self.day_done = False
        try:
            if self.s.get("auto_check_replies", True) and (any(l["status"] == "sent" for l in self.st.leads.values())
                                                           or any(o["status"] == "posted" for o in self.st.opportunities) or self.st.posted):
                try:
                    self.check_replies()
                except Stop:
                    raise
                except Exception as e:
                    self.st.log("warn", f"Couldn't check replies: {e}")
            self._deliver(karma)
            if minutes is None and self.st.campaign.get("cadence"):  # a busier cadence: time spent commenting doesn't eat the browsing
                end = time.time() + self.s["session_minutes"] * 60
            visited = False
            while time.time() < end:
                self.b.check()
                plan = campaign.today(self.st, karma)
                if plan["left"]["browse_min"] <= 0:
                    self.st.log("info", "Today's browsing is done")
                    if visited:  # this session finished the day; one started after it was already done leaves the window alone
                        self._close_when_done()
                    break
                visited = True
                t0 = time.time()
                try:
                    self._campaign_visit(self.pick_subreddit(), plan)
                finally:
                    d = self.st.get_daily()
                    d["browse_sec"] = d.get("browse_sec", 0) + (time.time() - t0)
                    self.st.save()
                self.b.wait(clamp(lognormal(7, 0.55), 3, 40))
            self.st.log("ok", "Campaign session finished")
        except Stop:
            self.stopped = True
            self.st.log("info", "Stopped")
        except Exception as e:
            self.st.log("error", str(e))
            self.st.bump("errors")
            raise
        finally:
            self.upvote_limit = None
            self.b.hud("")
            self.st.save()
        return campaign.today(self.st, karma)

    def _close_when_done(self) -> None:
        """Today's work is done (founder: "once the day's work is done make it auto close"): say so, give the person a few seconds to
        keep the browser open (Stop or Esc), then mark the day done; the session closes the browser and syncs the profile."""
        if not self.s.get("auto_close", True):
            return
        self.b.hud("✅ Today's work is done. Closing this browser in a few seconds")
        try:
            self.b.wait(10)  # Stop / Esc on the page raises Stop here: the browser stays open
        except Stop:
            self.st.log("info", "Kept the browser open (Stop pressed)")
            raise
        self.day_done = True
        self.st.log("ok", "Today's work is done: closing the browser")

    def _deliver(self, karma: int | None) -> None:
        """Send what Claude wrote, as today allows. Each failure is logged and the next one is tried."""
        def attempt(what: str, fn) -> bool:
            self.b.check()
            try:
                fn()
                return True
            except Stop:
                raise
            except Exception as e:
                self.st.log("warn", f"{what}: {e}")
                return False
        for e in [e for e in self.st.engagements if e["status"] == "new" and (e.get("reply_draft") or "").strip()]:
            attempt(f"reply to u/{e['author']}", lambda e=e: self.reply_comment(e["id"], e["reply_draft"]))
        for l in [l for l in self.st.list_leads() if l["status"] == "replied" and (l.get("reply_draft") or "").strip()]:
            if attempt(f"reply to u/{l['username']}", lambda l=l: self.reply_dm(l["username"], l["reply_draft"])):
                self.st.patch_lead(l["username"], reply_draft="")
        plan = campaign.today(self.st, karma)
        sent = 0  # a draft its sub holds back (a cap, dead hours) stays for a later session; the next one is tried instead
        for o in [o for o in self.st.opportunities if o["status"] == "pending" and (o.get("draft") or "").strip()]:
            if sent >= plan["left"]["comment"]:
                break
            if attempt(f"comment in r/{o['subreddit']}", lambda o=o: self.post_opportunity(o["id"])):
                sent += 1
                self.b.wait(clamp(lognormal(90, 0.5), 40, 300))  # a person doesn't comment back to back
        plan = campaign.today(self.st, karma)
        for _ in range(plan["left"]["dm"]):
            g = governor.check_dm(self.st)
            if not g["ok"]:
                if g.get("hard"):
                    self.st.log("info", f"DMs held: {g['reason']}")
                    break
                self.b.wait(min(g.get("wait", 20), 300))
                continue
            ready = [l for l in self.st.list_leads() if l["status"] == "ready" and l.get("message") and l["username"].lower() not in self.deferred]
            if not ready:
                break
            try:
                self.send_dm(ready[0])
            except TeamHold as h:
                if h.scope == "team":
                    break
                self.deferred.add(ready[0]["username"].lower())
            except Stop:
                raise
            except Exception as e:
                self.st.log("warn", f"DM to u/{ready[0]['username']}: {e}")
        plan = campaign.today(self.st, karma)
        if plan["left"]["post"]:
            for idea in [i for i in self.st.post_ideas if campaign.campaign_post(i)]:  # the first one its sub lets out now
                if attempt(f"post in r/{idea['subreddit']}", lambda idea=idea: self.submit_idea(idea["id"])):
                    break

    def _finding(self, plan: dict) -> bool:
        """From the phase that writes on: look for threads and people for Claude (it needs the product's words to look for)."""
        return bool((plan["quota"]["comment"] or plan["quota"]["dm"]) and self._terms())

    def _campaign_visit(self, sub: dict | None, plan: dict) -> None:
        """A few minutes on one subreddit (or the home feed, when the account has none yet): join it if today allows, often switch the
        feed to Rising (founder: "automatically looks for rising posts and comments": fresh threads, where an early comment is seen),
        read a couple of posts (the best match first) and their comments, upvote some, and, from the phase that starts writing, note
        threads and people that fit for Claude to write to. Now and then, search Reddit for the product's own topics instead."""
        left = plan["left"]
        self.upvote_limit = self.upvotes + left["upvote"]
        self.upvote_ok = sub is None  # random upvotes: from the home feed only
        finding = self._finding(plan)
        if sub and finding and random.random() < 0.3:
            return self._campaign_search(sub["name"], plan)
        rising = False
        if sub:
            name = sub["name"]
            self.b.hud(f"🕊 Browsing <b>r/{name}</b>")
            self.record("action.nav", f"r/{name} via {self.b.open_sub(name)}")
            sub["last_visited"] = time.time()
            if left["join"] and not sub.get("joined"):
                r = self.b.cmd({"cmd": "join"}, 30) or {}
                if r.get("ok"):
                    sub["joined"] = True
                    if not r.get("already"):
                        d = self.st.get_daily()
                        d["joins"] = d.get("joins", 0) + 1
                        self.record("action.join", f"r/{name}")
                        self.st.log("info", f"Joined r/{name}")
            if random.random() < (0.7 if finding else 0.35):
                self.b.hud(f"🕊 What's rising in <b>r/{name}</b>")
                rising = self.b.sort_feed("rising")
        else:
            name = "home"
            self.b.hud("🕊 Looking around Reddit")
            self.b.navigate(f"{REDDIT}/")
        self.st.save()
        br = self.b.cmd({"cmd": "browse", "maxPosts": 25, "seconds": round(clamp(lognormal(36, 0.35), 18, 85))}, 300)
        posts = br.get("posts") or []
        for p in posts:
            p["rising"] = rising
        self.record("action.browse", f"{'r/' + name if sub else 'home feed'}{' rising' if rising else ''} ({len(posts)} posts)")
        if not posts:
            return
        if sub and finding:
            self._find(name, posts, plan)
        best = sorted((p for p in posts if self._matches(p)), key=lambda p: -len(self._matches(p)))[:1] if finding else []
        rest = [p for p in posts if p not in best]
        picks = best + random.sample(rest, min(2 - len(best), len(rest)))
        for i, p in enumerate(picks):
            self._read_one(p, name, plan, finding, last=i == len(picks) - 1)

    def _read_one(self, p: dict, name: str, plan: dict, finding: bool, last: bool) -> None:
        """Open a post from the feed (a click), read it and its comments, maybe upvote, note commenters who fit, back to the feed."""
        self.b.check()
        self.b.hud(f"🕊 Reading <b>{p['title'][:40]}…</b>")
        self.b.click_nav(p["permalink"], REDDIT + p["permalink"])
        rp = self.b.cmd({"cmd": "readPost"}, 240) or {}
        self.record("action.read", f"r/{p.get('subreddit') or name}: '{p['title'][:60]}' ({rp.get('dwell') or rp.get('seconds') or 30}s)")
        post = {**p, **{k: v for k, v in (rp.get("post") or {}).items() if v}}
        if random.random() < 0.6 and post.get("author"):
            self.maybe_upvote("post", p["permalink"], post["author"])
        if finding:
            if not p.get("author"):  # a search result: author and text are only known once it's open
                self._find(post.get("subreddit") or name, [post], plan)
            self._find_in_comments(post, rp.get("comments") or [], plan)
        self._back_to_listing(last=last)

    def _campaign_search(self, name: str, plan: dict) -> None:
        """Search Reddit for one of the product's own topics through the search bar (founder: "search for its own topics"), in this
        community or across Reddit, and read the results that fit. Rotates through the product's searches; none twice in a day."""
        p = self.st.product or {}
        topics = [t.strip() for t in (p.get("searchQueries") or []) + (p.get("painPhrases") or []) if 3 <= len(t.strip()) <= 60]
        today = time.strftime("%Y-%m-%d")
        done = self.st.campaign.get("searched") or {}
        if done.get("date") != today:
            done = {"date": today, "q": []}
        fresh = [t for t in topics if t.lower() not in done["q"]]
        if not fresh:
            return
        q = random.choice(fresh)
        here = random.random() < 0.5
        done["q"].append(q.lower())
        self.st.campaign["searched"] = done
        self.b.hud(f"🕊 Searching <b>{q[:40]}</b>")
        results = self.b.search(q, here=here)
        self.record("action.search", f"'{q}' in {'r/' + name if here else 'all of Reddit'} ({len(results)} results)")
        self.st.save()
        if not results:
            return
        fit = sorted(results, key=lambda r: -len(self._matches(r)))
        picks = fit[:2] if self._matches(fit[0]) else random.sample(results, min(1, len(results)))
        for i, r in enumerate(picks):
            self._read_one(dict(r, author="", body=""), r.get("subreddit") or name, plan, True, last=i == len(picks) - 1)

    def _terms(self) -> set[str]:
        p = self.st.product or {}
        return {t.strip().lower() for k in ("painPhrases", "buyingSignals", "searchQueries", "competitors") for t in p.get(k) or []
                if len(t.strip()) >= 3}

    def _matches(self, post: dict, text: str | None = None) -> list[str]:
        text = (text if text is not None else f"{post.get('title', '')} {post.get('body') or ''}").lower()
        return sorted(t for t in self._terms() if t in text)

    def _waiting(self) -> tuple[int, int]:
        c = sum(1 for o in self.st.opportunities if o["status"] == "pending" and not (o.get("draft") or "").strip())
        d = sum(1 for l in self.st.leads.values() if l["status"] == "queued" and not (l.get("message") or "").strip())
        return c, d

    def _find(self, name: str, posts: list[dict], plan: dict) -> int:
        """Threads and people worth Claude's words, by what the product's buyers say (pain phrases, buying signals, searches,
        competitors). Matching only: Claude reads each one and writes or skips it. Rising threads first (an early comment is seen).
        Keeps no more waiting than two days' worth."""
        if not self._terms() or plan.get("phase") == "Warm up":  # warm-up only reads and joins: nothing is queued for Claude
            return 0
        me = (self.s.get("my_username") or "").lower()
        hits = []
        for post in posts:
            matched = self._matches(post)
            if matched and (post.get("author") or "").lower() not in ("", me, "[deleted]", "automoderator"):
                hits.append((bool(post.get("rising")), len(matched), post, matched))
        hits.sort(key=lambda h: (-h[0], -h[1]))
        added = 0
        waiting_c, waiting_d = self._waiting()
        for rising, _, post, matched in hits:
            why = ("rising · " if rising else "") + "mentions " + ", ".join(f"'{m}'" for m in matched[:3])
            if plan["quota"]["comment"] and waiting_c < 2 * plan["quota"]["comment"] and not any(o["id"] == post["id"] for o in self.st.opportunities):
                if not (self.central and self.central.seen("comment", [post["permalink"]])):
                    self.st.opportunities.insert(0, dict(id=post["id"], post_url=REDDIT + post["permalink"], title=post["title"],
                                                         subreddit=post.get("subreddit") or name, author=post["author"], draft="", why=why,
                                                         status="pending", created_at=time.time(), snippet=(post.get("body") or "")[:1500],
                                                         source="campaign", rising=rising))
                    waiting_c += 1
                    added += 1
            if plan["quota"]["dm"] and waiting_d < 2 * plan["quota"]["dm"]:
                r = ops.leads_add(self.ctx, {"leads": [dict(username=post["author"], subreddit=post.get("subreddit") or name,
                                                             post_url=REDDIT + post["permalink"], post_title=post["title"],
                                                             snippet=post.get("body") or post["title"], reason=why, source="campaign")]})
                waiting_d += r["added"]
                added += r["added"]
        del self.st.opportunities[100:]
        if added:
            self.st.log("info", f"Found {added} for Claude to write to in r/{name}")
        self.st.save()
        return added

    def _find_in_comments(self, post: dict, comments: list[dict], plan: dict) -> int:
        """People in a thread's comments who say what the product's buyers say: leads for Claude to DM (their comment is the evidence)."""
        if not plan["quota"]["dm"] or not comments:
            return 0
        me = (self.s.get("my_username") or "").lower()
        _, waiting_d = self._waiting()
        added = 0
        for c in comments:
            if waiting_d >= 2 * plan["quota"]["dm"]:
                break
            who = (c.get("author") or "").lower()
            matched = self._matches(c, c.get("text") or "")
            if not matched or who in ("", me, "[deleted]", "automoderator") or who == (post.get("author") or "").lower():
                continue
            why = ("rising · " if post.get("rising") else "") + "commented " + ", ".join(f"'{m}'" for m in matched[:3])
            link = c.get("permalink") or post["permalink"]
            r = ops.leads_add(self.ctx, {"leads": [dict(username=c["author"], subreddit=post.get("subreddit") or "",
                                                         post_url=link if link.startswith("http") else REDDIT + link, post_title=post.get("title") or "",
                                                         snippet=(c.get("text") or "")[:1500], reason=why, source="campaign")]})
            waiting_d += r["added"]
            added += r["added"]
        if added:
            self.st.log("info", f"Found {added} in the comments of '{(post.get('title') or '')[:50]}'")
            self.st.save()
        return added

    # ---------------------------------------------------------------- one-off actions
    def send_lead_now(self, username: str) -> None:
        lead = self.st.get_lead(username)
        if not lead or not lead.get("message"):
            raise RuntimeError("No message written for this lead yet.")
        if lead["status"] != "ready":
            raise RuntimeError("Approve this message first: every message waits for approval before it is sent.")
        g = governor.check_dm(self.st)
        if not g["ok"]:
            raise RuntimeError(g["reason"])
        self.b.ready()
        self.send_dm(lead)

    def reply_dm(self, username: str, text: str) -> None:
        """Answer someone who replied to our DM. Only to people who wrote first (status 'replied'), so this can't start a cold
        conversation. It sits outside the daily cold-DM cap, but never overrides a pause (rate limit, captcha)."""
        lead = self.st.get_lead(username)
        if not lead or lead["status"] != "replied":
            raise RuntimeError("Only people who replied to us can be answered. This one hasn't (check_replies first).")
        text = (text or "").strip()
        if not text:
            raise RuntimeError("The reply is empty.")
        d = self.st.get_daily()
        if d["paused_until"] > time.time():
            raise RuntimeError("Messaging is paused on this account (rate limit or captcha). Not replying.")
        self.b.ready()
        u = lead["username"]
        self.st.log("info", f"Replying to u/{u}")
        self.b.hud(f"🕊 Replying to <b>u/{u}</b>")
        self.b.navigate(f"{REDDIT}/user/{u}/")
        res = self.b.cmd({"cmd": "dm", "text": text}, typing_timeout(text, 240))
        if not res.get("ok") and res.get("code") == "no-chat-button":
            self.b.navigate(f"{REDDIT}/message/compose/?to={u}")
            res = self.b.cmd({"cmd": "dm", "text": text}, typing_timeout(text, 240))
        if not res.get("ok"):
            err = res.get("error") or res.get("code")
            self.st.bump("errors")
            self.st.log("error", f"Reply to u/{u} failed: {err}")
            if res.get("code") == "rate-limit":
                governor.pause_for(self.st, 6 * 3600)
            elif res.get("code") == "captcha":
                governor.pause_for(self.st, 24 * 3600)
            raise RuntimeError(f"Reply not sent: {err}")
        # back to 'sent': we spoke last, so the next check_replies picks up their next message
        self.st.patch_lead(u, status="sent", sent_at=time.time(), error=None,
                           thread=[*(lead.get("thread") or []), {"who": "us", "text": text, "at": time.time()}])
        self.st.log("ok", f"Replied to u/{u}")

    def post_opportunity(self, oid: str, cap: int | None = None, guards: bool = True) -> None:
        """guards=False (the NestCRM calendar): no playbook guard, daily cap, pause or team claim."""
        o = next((x for x in self.st.opportunities if x["id"] == oid), None)
        if not o:
            raise RuntimeError("Opportunity not found")
        if not (o.get("draft") or "").strip():
            raise RuntimeError("This comment hasn't been written yet: write it with opportunity_edit first.")
        if guards:
            try:  # the sub's playbook: what may be said, how much, when, and whether the product may be named yet
                communities.guard(self.st, o["subreddit"], o["draft"], "comment", o.get("title", ""))
            except communities.Blocked as b:
                if b.rewrite:  # back to Claude with the reason (needs_words asks for it again)
                    o.update(rejected=dict(draft=o["draft"], why=str(b)), draft="")
                    self.st.save()
                raise
            g = governor.check_comment(self.st, cap=cap)
            if not g["ok"]:
                raise RuntimeError(g["reason"])
        claim = None
        if self.central and guards:  # one comment per thread across all our accounts
            try:
                claim = self.central.claim("comment", o["post_url"], subreddit=o["subreddit"], title=o["title"],
                                           body=o["draft"], url=o["post_url"])
            except Unreachable as e:
                raise RuntimeError(f"{e}. Not commenting, to avoid doubling up in a thread.")
            if not claim.ok:
                o["status"] = "skipped"
                self.st.save()
                raise RuntimeError(f"the team already commented in this thread: {claim.who()}")
        ok = False
        try:
            self.b.ready()
            self.st.log("info", f"Posting comment in r/{o['subreddit']}")
            self.b.navigate(o["post_url"])
            r = self.b.cmd({"cmd": "postComment", "text": o["draft"]}, typing_timeout(o["draft"], 180))
            ok = bool(r.get("ok"))
            o["status"] = "posted" if ok else "failed"
            if ok:
                governor.record_comment(self.st)
                communities.record(self.st, o["subreddit"], "comment", o["draft"])
            self.st.save()
            if not ok:
                self.snap("comment-failed")
                raise RuntimeError(r.get("error") or "Comment failed")
            self.st.log("ok", f"Comment posted in r/{o['subreddit']}")
            try:  # the thread we commented in gets our upvote too (we're still on its page)
                self.maybe_upvote("post", o["post_url"], commented=True)
            except Exception as e:
                self.st.log("info", f"upvote after the comment didn't go through: {e}")
        finally:
            if claim:
                self.central.finish(claim, "done" if ok else "failed", "" if ok else (o.get("error") or "not posted"))

    def reply_to_url(self, permalink: str, text: str, cap: int | None = None, guards: bool = True) -> str:
        """Reply under any comment, by its permalink (the calendar's 'reply' kind: a comment someone else wrote, in someone else's
        thread). The same guards as a top-level comment: the sub's playbook (as a comment, so its caps and hours count), the daily
        comment cap and pause, and one of our accounts per thread (the team claim); guards=False (the NestCRM calendar) skips all of them.
        Returns the permalink answered."""
        m = re.search(r"/r/([^/]+)/comments/([^/?#]+)/(?:comment/|[^/?#]+/)([a-z0-9]+)", permalink or "")
        if not is_reddit_url(permalink or "") or not m:
            raise RuntimeError("a reply needs a reddit.com comment permalink (…/comments/POST/SLUG/COMMENT/)")
        sub, post, cid = m.group(1), m.group(2), m.group(3)
        text = (text or "").strip()
        if not text:
            raise RuntimeError("The reply is empty.")
        if guards:
            communities.guard(self.st, sub, text, "comment")  # not "reply": that kind is for people who engaged with us first
            g = governor.check_comment(self.st, cap=cap)
            if not g["ok"]:
                raise RuntimeError(g["reason"])
        thread = f"{REDDIT}/r/{sub}/comments/{post}/"
        claim = None
        if self.central and guards:
            try:
                claim = self.central.claim("comment", thread, subreddit=sub, title="", body=text, url=permalink)
            except Unreachable as e:
                raise RuntimeError(f"{e}. Not replying, to avoid doubling up in a thread.")
            if not claim.ok:
                raise RuntimeError(f"the team already commented in this thread: {claim.who()}")
        ok = False
        try:
            self.b.ready()
            self.st.log("info", f"Replying to a comment in r/{sub}")
            self.b.hud(f"🕊 Replying in <b>r/{sub}</b>")
            self.b.navigate(permalink)
            res = self.b.cmd({"cmd": "replyToComment", "commentId": cid, "text": text}, typing_timeout(text, 180))
            ok = bool(res.get("ok"))
            if not ok:
                code, err = res.get("code"), res.get("error") or res.get("code")
                self.st.bump("errors")
                if code == "rate-limit":
                    governor.pause_for(self.st, 6 * 3600)
                elif code == "captcha":
                    governor.pause_for(self.st, 24 * 3600)
                elif code not in ("blocked", "comment-not-found"):
                    self.snap(f"reply-{code}")
                raise RuntimeError(f"Reply not posted: {err}")
            governor.record_comment(self.st)
            communities.record(self.st, sub, "comment", text)
            self.st.log("ok", f"Replied to a comment in r/{sub}")
            return permalink
        finally:
            self.b.hud("")
            if claim:
                self.central.finish(claim, "done" if ok else "failed", "" if ok else "not posted")

    def check_replies(self) -> int:
        """Find everyone who engaged with us, in any form, and keep what they said:
          * replies to the DMs we sent (private messages and chat): the lead becomes 'replied', and the whole conversation is read;
          * replies to our comments and posts, and mentions: recorded as engagements, with the comment chain they sit in;
          * people who wrote to us first: become 'replied' leads, so they can be answered like anyone else.
        Returns how many new ones there were."""
        self.b.ready()
        self.b.navigate(f"{REDDIT}/chat")
        self.b.wait(3)
        try:
            kids = self.b.reddit_json("/message/inbox.json?limit=100")["data"]["children"]
        except Exception:
            kids = []  # not available on this account/page; the chat list may still tell us
        new_eng = self._ingest_inbox(kids)
        sent = [l for l in self.st.leads.values() if l["status"] == "sent"]
        found: dict[str, str] = {}
        said: dict[str, str] = {}  # what they wrote (the inbox message body, or the chat room's latest line)
        by_name = {l["username"].lower(): l for l in sent}
        for ch in kids:  # 1. private messages
            d = ch.get("data") or {}
            lead = by_name.get((d.get("author") or "").lower())
            if lead and d.get("created_utc", 0) >= (lead.get("sent_at") or 0) - 60:
                found[lead["username"]] = "inbox"
                said[lead["username"]] = (d.get("body") or "")[:2000]
        rooms = (self.b.cmd({"cmd": "scanInbox"}, 30) or {}).get("rooms") or []
        for room in rooms:  # 2. chat rooms
            for lead in sent:
                if lead["username"] not in found and room_replied(room.get("text", ""), room.get("unread", False), lead):
                    found[lead["username"]] = "chat"
                    said[lead["username"]] = (room.get("text") or "")[:2000]
        for name, via in found.items():
            lead = self.st.get_lead(name)
            self.st.patch_lead(name, status="replied", reply_text=said.get(name, ""), replied_at=time.time(),
                               thread=[*(lead.get("thread") or []), {"who": "them", "text": said.get(name, ""), "at": time.time()}])
            ops.record_reply(self.ctx, lead)
            self.st.log("ok", f"u/{name} replied ({via})")
        for name in list(found)[:5]:  # read each new conversation in full, so whoever answers knows exactly how it has gone
            try:
                self.read_conversation(name)
            except Stop:
                raise
            except Exception as e:
                self.st.log("warn", f"Couldn't read the conversation with u/{name}: {e}")
        if sent and not rooms:
            self.snap("chat-no-rooms")  # nothing parsed from the chat list: empty, or the markup changed
        self.st.log("info", f"Checked replies: {len(sent)} awaiting, {len(rooms)} chat rooms, {len(found)} new repl{'y' if len(found) == 1 else 'ies'}, "
                            f"{new_eng} new engagement(s)")
        return len(found) + new_eng

    def _ingest_inbox(self, kids: list[dict]) -> int:
        """Reddit's inbox lists everything done to us. Comment/post replies and mentions become engagements; a private message
        from someone we never messaged becomes a 'replied' lead (they wrote first, so they can be answered). Returns the new count."""
        me = (self.s["my_username"] or "").lower()
        known = {e["id"] for e in self.st.engagements}
        new, fetched = 0, 0
        for ch in kids:
            d, kind = ch.get("data") or {}, ch.get("kind")
            author, body = d.get("author") or "", (d.get("body") or "").strip()
            if not author or author.lower() == me or author.lower() in ("reddit", "automoderator") or not body:
                continue
            if kind == "t4":  # a private message
                if not self.st.get_lead(author) and not self.st.was_contacted(author):
                    now = time.time()
                    self.st.put_lead(dict(username=author, subreddit="", post_url="", post_title="(wrote to us first)", snippet=body[:600], fit=0,
                                          intent="inbound", reason="messaged us first", status="replied", source="inbound", created_at=now,
                                          reply_text=body[:2000], replied_at=now, thread=[dict(who="them", text=body[:2000], at=now)]))
                    self.st.log("ok", f"u/{author} wrote to us first")
                    new += 1
                continue
            if kind != "t1":
                continue
            eid = d.get("name") or f"t1_{author}_{int(d.get('created_utc', 0))}"
            if eid in known or d.get("created_utc", 0) < time.time() - 30 * 86400:
                continue
            e = dict(id=eid, comment_id=eid, kind=d.get("type") or "comment_reply", author=author, text=body[:2000],
                     subreddit=d.get("subreddit") or "", title=d.get("link_title") or "",
                     context_url=(REDDIT + d["context"]) if str(d.get("context", "")).startswith("/") else "",
                     status="new", created_at=d.get("created_utc") or time.time(), seen_at=time.time())
            if e["context_url"] and fetched < 10:  # the chain of comments it sits in, so it can be answered knowing the whole exchange
                fetched += 1
                try:
                    e["context"] = self._comment_context(e["context_url"], me)
                except Exception as err:
                    self.st.log("warn", f"Couldn't read the thread around u/{author}'s comment: {err}")
            self.st.engagements.insert(0, e)
            known.add(eid)
            new += 1
            self.st.log("ok", f"u/{author} {e['kind'].replace('_', ' ')} in r/{e['subreddit']}")
        del self.st.engagements[300:]
        if new:
            self.st.save()
        return new

    def _comment_context(self, context_url: str, me: str) -> dict:
        """The post and the chain of comments leading to this one (and the replies under it), from Reddit's own JSON."""
        m = re.search(r"/comments/([^/]+)/[^/]*/([^/?]+)", context_url)
        if not m:
            return {}
        pid, cid = m.group(1), m.group(2)
        data = self.b.reddit_json(f"/comments/{pid}.json?comment={cid}&context=8&limit=100")
        post = ((data[0].get("data") or {}).get("children") or [{}])[0].get("data") or {}

        def kids(listing):
            return [c["data"] for c in ((listing or {}).get("data") or {}).get("children", []) if c.get("kind") == "t1"]

        def path_to(nodes, trail):
            for n in nodes:
                here = [*trail, n]
                if n.get("id") == cid:
                    return here
                found = path_to(kids(n.get("replies") or None), here) if n.get("replies") else None
                if found:
                    return found
            return None

        chain = path_to(kids(data[1]), []) or []
        say = lambda n: dict(author=n.get("author"), text=(n.get("body") or "")[:1200], mine=(n.get("author") or "").lower() == me, id=n.get("id"))
        target = chain[-1] if chain else {}
        return dict(post=dict(title=post.get("title"), author=post.get("author"), text=(post.get("selftext") or "")[:1500]),
                    chain=[say(n) for n in chain], replies=[say(n) for n in kids(target.get("replies") or None)])

    def read_conversation(self, username: str) -> dict:
        """Read a whole direct conversation: Reddit's private messages with them (from the API) and the chat page, oldest first. Kept
        on the lead as `conversation`, so whoever writes the next message knows exactly how it has gone and what is still open."""
        lead = self.st.get_lead(username)
        if not lead:
            raise RuntimeError(f"No lead u/{username}.")
        u, me = lead["username"], (self.s["my_username"] or "").lower()
        self.b.ready()
        pm: list[dict] = []
        try:
            for ch in self.b.reddit_json("/message/messages.json?limit=100")["data"]["children"]:
                d = ch.get("data") or {}
                a, dest = (d.get("author") or "").lower(), (d.get("dest") or "").lower()
                if u.lower() in (a, dest) and d.get("body"):
                    pm.append(dict(who="them" if a == u.lower() else "us", text=d["body"][:3000], at=d.get("created_utc"), via="pm"))
        except Exception:
            pass  # no private messages API on this page; the chat page below may have it all
        pm.sort(key=lambda m: m.get("at") or 0)
        chat: dict = {}
        self.b.hud(f"🕊 Reading the conversation with <b>u/{u}</b>")
        try:
            self.b.navigate(f"{REDDIT}/user/{u}/")
            opened = self.b.cmd({"cmd": "openChat"}, 120)
            if opened.get("ok"):
                chat = self.b.cmd({"cmd": "readChat"}, 180) or {}
        finally:
            self.b.hud("")
        conv = dict(read_at=time.time(), pm=pm, chat=chat.get("messages") or [], chat_ok=bool(chat.get("ok")),
                    transcript=chat.get("transcript") or "")
        self.st.patch_lead(u, conversation=conv)
        self.st.log("info", f"Read the conversation with u/{u}: {len(pm)} private message(s), {len(conv['chat'])} chat message(s)")
        return conv

    def reply_comment(self, eid: str, text: str) -> None:
        """Answer a comment that replied to us (or mentioned us), in public, under that comment. Only to something Reddit's own
        inbox says was done to us, so it can't be used to reach anyone who hasn't engaged. Outside the comment cap, never past a pause."""
        e = next((x for x in self.st.engagements if x["id"] == eid), None)
        if not e:
            raise RuntimeError("No such engagement. List them with engagements.")
        if e["status"] != "new":
            raise RuntimeError(f"That one is already {e['status']}.")
        text = (text or "").strip()
        if not text:
            raise RuntimeError("The reply is empty.")
        if not e.get("context_url"):
            raise RuntimeError("Reddit gave no link to that comment, so it can't be answered in the thread.")
        try:
            communities.guard(self.st, e.get("subreddit", ""), text, "reply", e.get("title", ""))
        except communities.Blocked as b:
            if b.rewrite and e.get("reply_draft"):
                e.update(rejected=dict(draft=e["reply_draft"], why=str(b)), reply_draft="")
                self.st.save()
            raise
        if self.st.get_daily()["paused_until"] > time.time():
            raise RuntimeError("Messaging is paused on this account (rate limit or captcha). Not replying.")
        self.b.ready()
        self.st.log("info", f"Replying to u/{e['author']} in r/{e['subreddit']}")
        self.b.hud(f"🕊 Replying to <b>u/{e['author']}</b>")
        self.b.navigate(e["context_url"])
        res = self.b.cmd({"cmd": "replyToComment", "commentId": e["comment_id"], "text": text}, typing_timeout(text, 180))
        self.b.hud("")
        if not res.get("ok"):
            err = res.get("error") or res.get("code")
            self.st.bump("errors")
            self.st.log("error", f"Reply to u/{e['author']} failed: {err}")
            if res.get("code") == "rate-limit":
                governor.pause_for(self.st, 6 * 3600)
            elif res.get("code") == "captcha":
                governor.pause_for(self.st, 24 * 3600)
            elif res.get("code") not in ("blocked", "comment-not-found"):
                self.snap(f"reply-{res.get('code')}")
            raise RuntimeError(f"Reply not posted: {err}")
        e.update(status="answered", answer=text, answered_at=time.time())
        self.st.save()
        communities.record(self.st, e.get("subreddit", ""), "reply", text)
        self.st.log("ok", f"Replied to u/{e['author']} in r/{e['subreddit']}")

    # ---------------------------------------------------------------- setup + page scan
    def analyze(self, url: str, extra: str = "") -> None:
        """Read the product's site and build the ICP profile (what the Setup tab's Analyze does)."""
        llm = self._need_llm()
        self.st.log("info", f"Reading {url}")
        self.st.product = brain.build_profile(llm, url, brain.scrape_site(url), extra)
        self.st.save()
        self.st.log("ok", f"Product profile: {self.st.product['name']}")

    def discover(self) -> None:
        """Find and score subreddits for the product. Keeps your on/off choices for ones it already knew."""
        if not self.st.product:
            raise RuntimeError("No product yet: run setup with a URL first.")
        self.b.ready()
        self.b.navigate(f"{REDDIT}/", settle=(0.5, 3.0, 1.0))  # same-origin, so the logged-in session is used
        found = brain.discover_subreddits(self._need_llm(), self.st.product, self.b.reddit_json,
                                          progress=lambda m: self.st.log("info", m))
        old = {s["name"].lower(): s for s in self.st.subreddits}
        for s in found:
            if s["name"].lower() in old:
                s["enabled"] = old[s["name"].lower()]["enabled"]
                s["last_visited"] = old[s["name"].lower()].get("last_visited", 0)
        manual = [s for s in self.st.subreddits if s["reason"] == "added manually" and s["name"].lower() not in {f["name"].lower() for f in found}]
        self.st.subreddits[:] = found + manual
        self.st.save()
        self.st.log("ok", f"{len(found)} subreddits scored, {sum(s['enabled'] for s in found)} enabled")

    def scan_page(self, skip_scoring: bool, url: str | None = None) -> int:
        """Page DMer: queue the people on the Reddit page this bridge is looking at (or on `url`)."""
        if url:
            self.b.navigate(url)
        self.b.ready()
        items = (self.b.cmd({"cmd": "scanPage"}, 30) or {}).get("items") or []
        if not items:
            self.snap("scan-nothing")
        mine = self.s["my_username"].lower()
        if skip_scoring:
            names = sorted({it["username"] for it in items})
            team = {k.lower() for k in (self.central.seen("dm", names) if self.central else {})}
            team |= self.central.own_usernames() if self.central else set()
            added = 0
            for it in items:
                u = it["username"]
                if u.lower() == mine or u.lower() in team or self.st.get_lead(u) or self.st.was_contacted(u):
                    continue
                self.st.put_lead(dict(username=u, subreddit=it["subreddit"], post_url=it["postUrl"], post_title=it["postTitle"],
                                      snippet=it["snippet"], fit=50, intent="unscored", reason="Added from page scan",
                                      status="queued", source="page", created_at=time.time()))
                added += 1
        else:
            if not self.st.product:
                raise RuntimeError("Set up the product first, or use --no-score.")
            before = len(self.st.leads)
            self.ingest([dict(id=it["postUrl"] + it["username"], kind="post", author=it["username"], subreddit=it["subreddit"],
                              title=it["postTitle"], text=it["snippet"], post_url=it["postUrl"], post_title=it["postTitle"],
                              source="page") for it in items])
            added = len(self.st.leads) - before
        self.st.log("ok", f"Page scan: {len(items)} people seen, {added} added to queue")
        return added

    # ---------------------------------------------------------------- submit a post
    def submit_idea(self, iid: str, force: bool = False, cap: int | None = None, guards: bool = True) -> str:
        """Post one idea as a text post: on request, or from a campaign session when it is one Claude wrote and today's phase
        allows a post (never a model-generated idea on its own). Guarded by
        the daily post cap, the subreddit's rules risk, the team's claim on the title and the team's post limits.
        guards=False (the NestCRM calendar) skips all of those. Success is judged by Reddit redirecting to the new thread, never by the
        click. Returns the post's URL."""
        i = next((x for x in self.st.post_ideas if x["id"] == iid), None)
        if not i:
            raise RuntimeError("post idea not found (see `pigeon agent ideas ID`)")
        sub = i["subreddit"]
        meta = next((x for x in self.st.subreddits if x["name"].lower() == sub.lower()), None)
        if meta and meta["rules_risk"] == "high" and not force:
            raise RuntimeError(f"r/{sub} bans or limits promotion (rules risk: high). Read its rules; --force posts anyway.")
        if not force:
            try:
                communities.guard(self.st, sub, f"{i['title']}\n{i.get('body') or ''}", "post")
            except communities.Blocked as b:
                if b.rewrite:  # not posted as written: off the schedule, back to Claude with the reason
                    i.update(rejected=str(b), written_by="claude-rejected")
                    self.st.save()
                raise
        d = self.st.get_daily()
        cap = self.s["posts_per_day"] if cap is None else cap  # the calendar passes Pigeon's hard ceiling instead
        if d.get("posts", 0) >= cap and not force:
            raise RuntimeError(f"daily post cap reached ({d.get('posts', 0)}/{cap}); --force overrides")
        force = force or not guards
        claim = None
        if self.central and guards:
            try:
                claim = self.central.claim("post", i["title"], subreddit=sub, title=i["title"], body=i["body"])
            except Unreachable as e:
                raise RuntimeError(f"{e}. Not posting, so the team doesn't double up.")
            if not claim.ok:
                raise RuntimeError(claim.why() if (claim.limit or claim.own) else f"the team already posted this: {claim.who()}")
        url = ""
        try:
            self.b.ready()
            self.st.log("info", f"Submitting a post to r/{sub}: {i['title'][:60]}")
            self.b.hud(f"🕊 Posting in <b>r/{sub}</b>")
            self.b.navigate(f"{REDDIT}/r/{sub}/submit?type=TEXT")
            try:
                r = self.b.cmd({"cmd": "submitPost", "title": i["title"], "body": i["body"]}, typing_timeout(i["title"] + i["body"], 300))
            except Stop:
                raise
            except Exception as e:  # the click can navigate away before we read the answer; the redirect is the real proof
                r = {"ok": True, "unread": str(e)}
            if not r.get("ok"):
                self.snap(f"submit-{r.get('code')}")
                extra = f" ({', '.join(r['errors'])})" if r.get("errors") else ""
                raise RuntimeError(f"{r.get('error') or r.get('code')}{extra}")
            end = time.time() + 30
            while time.time() < end and "/comments/" not in url:
                self.b.check()
                url = self.b.page.url if "/comments/" in self.b.page.url else ""
                self.b.nap(0.5)
            if not url:
                try:
                    errs = (self.b.cmd({"cmd": "submitErrors"}, 15) or {}).get("errors") or []
                except Exception:
                    errs = []
                self.snap("submit-no-redirect")
                raise RuntimeError("Reddit didn't take the post" + (f": {', '.join(errs)}" if errs else " (no redirect to a new thread within 30s)")
                                   + (f" [{r['unread']}]" if r.get("unread") else ""))
            d["posts"] = d.get("posts", 0) + 1
            communities.record(self.st, sub, "post", f"{i['title']}\n{i.get('body') or ''}")
            self.st.posted.insert(0, dict(id=iid, subreddit=sub, title=i["title"], url=url, at=time.time()))
            self.st.post_ideas[:] = [x for x in self.st.post_ideas if x["id"] != iid]
            self.st.stats["posts"] = self.st.stats.get("posts", 0) + 1
            self.st.save()
            self.st.log("ok", f"Posted in r/{sub}: {url}")
            return url
        finally:
            self.b.hud("")
            if claim:
                self.central.finish(claim, "done" if url else "failed", "" if url else "not posted")

    # ---------------------------------------------------------------- doctor
    HINTS = {
        "logged in": "this profile isn't logged in to Reddit: open it with `pigeon run ID`, log in, close it",
        "post elements": "no posts found: logged out, a wall or captcha, or Reddit changed its feed markup",
        "posts parse": "posts were found but not parsed: the shreddit-post attributes (author, post-title, permalink) changed",
        "upvote button": "no visible upvote button: upvoting would skip silently",
        "comments parse": "comments weren't parsed: the shreddit-comment markup changed",
        "comment box": "no comment box: commenting would fail",
        "profile exists": "the sampled profile doesn't exist or is suspended (try again)",
        "chat / message button": "no Chat/Message button on a profile: DMs would fail with no-chat-button",
        "reply button": "no Reply button on a comment: answering comments (reply_engagement) would fail with no-reply-button",
        "chat composer": "no message box in an open chat: DMs and replies couldn't be typed",
        "chat messages parse": "an open chat's messages weren't parsed: read_conversation would only return the raw transcript",
        "chat rooms list": "no chat rooms parsed: reply detection from the chat list wouldn't work (an empty inbox looks the same)",
        "title field": "no title field on the submit page: posting would fail",
        "body editor": "no body editor on the submit page",
        "Post button": "no Post button on the submit page",
    }

    def doctor(self) -> dict:
        """Check Pigeon's assumptions about Reddit's markup on this account, read-only: it visits a feed, a post, a profile, the
        chat list and a submit page and never types, clicks or sends. Each failing page is snapshotted for debugging."""
        self.b.ready()
        pages: list[dict] = []

        def visit(kind: str, url: str, label: str) -> dict:
            self.b.check()
            self.b.navigate(url)
            r = self.b.cmd({"cmd": "probe", "kind": kind}, 30) or {}
            failing = [c for c in r.get("checks", []) if not c["ok"]]
            if failing:
                self.snap(f"doctor-{kind}")
            pages.append(dict(kind=kind, label=label, url=r.get("url", url), checks=r.get("checks", []), sample=r.get("sample", {})))
            return r

        sub = next((x["name"] for x in self.st.subreddits if x["enabled"]), None)
        feed = visit("feed", f"{REDDIT}/r/{sub}/" if sub else f"{REDDIT}/", f"feed of r/{sub}" if sub else "home feed")
        sample = feed.get("sample") or {}
        if sample.get("permalink"):
            visit("post", REDDIT + sample["permalink"], "a post")
        if sample.get("author"):
            visit("profile", f"{REDDIT}/user/{sample['author']}/", f"a profile (u/{sample['author']})")
        chat = visit("chat", f"{REDDIT}/chat", "chat list")
        room = (chat.get("sample") or {}).get("roomHref") or ""
        if room.startswith(REDDIT):  # open one existing room by its link (no click): the composer and the message reader are what replies depend on
            visit("room", room, "a chat room")
        visit("submit", f"{REDDIT}/r/{sub or 'test'}/submit?type=TEXT", f"submit page of r/{sub or 'test'}")

        lines, failed = [], 0
        for pg in pages:
            lines.append(f"{pg['label']}  ({pg['url']})")
            for c in pg["checks"]:
                failed += 0 if c["ok"] else 1
                hint = next((h for k, h in self.HINTS.items() if c["name"].startswith(k)), "")
                lines.append(f"  {'✓' if c['ok'] else '✗'} {c['name']}" + (f"  [{c['detail']}]" if c["detail"] else "") + (f"\n      → {hint}" if not c["ok"] and hint else ""))
            if pg["sample"]:
                lines.append(f"  sample: {pg['sample']}")
        total = sum(len(pg["checks"]) for pg in pages)
        lines.append(f"\n{total - failed}/{total} checks passed" + (f"; {failed} failed. Snapshots are in {self.diag_dir}" if failed and self.diag_dir else ""))
        self.st.log("ok" if not failed else "warn", f"Doctor: {total - failed}/{total} checks passed")
        return {"pages": pages, "failed": failed, "out": "\n".join(lines)}
