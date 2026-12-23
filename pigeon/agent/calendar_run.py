"""Deliver one account's calendar items (published in NestCRM) in one browser session: the `calendar` browser job.

The calendar overrides the warm-up campaign's daily plan (the person chose what goes out and on which day), but never Pigeon's hard
ceilings (campaign.CEILING; a reply counts as a comment), a sub's playbook (communities.guard), a pause after a rate limit or captcha,
or the team claim that keeps two of our accounts out of the same thread. Each item comes back as one result:
  done    it went out (url: where)
  failed  it can't go out as written, or the team already did it: retrying wouldn't help (error says why)
  retry   not now (a cap, a pause, dead hours, a network wobble): the desktop side tries it again the next evening
An item that went out is remembered in calendar-done.json beside the account's state, so a session cut off before its result reached
the desktop never posts it twice. Pure orchestration over the Agent's own delivery methods; tested with a fake agent."""
from __future__ import annotations

import json
import time
from pathlib import Path

from .. import communities
from . import campaign
from .bridge import Stop, clamp, lognormal

KINDS = ("comment", "reply", "post", "dm")
PERMANENT = ("team already", "needs a reddit.com", "is empty", "must be a reddit.com", "already messaged", "not found",
             "Only people who replied")


def _done_path(st) -> Path:
    return Path(st.path).parent / "calendar-done.json"


def _done(st) -> dict:
    try:
        return json.loads(_done_path(st).read_text())
    except (OSError, ValueError):
        return {}


def _remember(st, iid: str, url: str) -> None:
    d = _done(st)
    d[iid] = dict(url=url, at=time.time())
    p = _done_path(st)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1))
    tmp.replace(p)


def _classify(e: Exception) -> str:
    if isinstance(e, communities.Blocked):
        return "failed" if e.rewrite else "retry"
    msg = str(e)
    return "failed" if any(p in msg for p in PERMANENT) else "retry"


def _comment(agent, it: dict) -> str:
    import re
    url = (it.get("target_url") or "").strip()
    m = re.search(r"/r/([^/]+)/comments/", url)
    if "/comments/" not in url or not m:
        raise RuntimeError("a comment needs a reddit.com thread url (…/comments/…)")
    oid = f"cal{it['id']}"
    agent.st.opportunities[:] = [o for o in agent.st.opportunities if o["id"] != oid]
    agent.st.opportunities.insert(0, dict(id=oid, post_url=url, title=it.get("title") or "", subreddit=m.group(1), author="",
                                          draft=(it.get("body") or "").strip(), why="NestCRM calendar", status="pending",
                                          created_at=time.time(), snippet=""))
    agent.st.save()
    agent.post_opportunity(oid, cap=campaign.CEILING["comment"])
    return url


def _post(agent, it: dict) -> str:
    import re
    sub = re.sub(r"^/?r/", "", (it.get("sub") or "").strip(), flags=re.I)
    if not sub or not (it.get("title") or "").strip():
        raise RuntimeError("a post needs a subreddit and a title: not found in the item")
    iid = f"cal{it['id']}"
    agent.st.post_ideas[:] = [i for i in agent.st.post_ideas if i["id"] != iid]
    agent.st.post_ideas.insert(0, dict(id=iid, subreddit=sub, title=it["title"].strip(), body=(it.get("body") or "").strip(),
                                       angle="NestCRM calendar", written_by="claude"))
    agent.st.save()
    return agent.submit_idea(iid, cap=campaign.CEILING["post"])


def _dm(agent, it: dict) -> str:
    u = (it.get("username") or "").strip().removeprefix("u/")
    text = (it.get("body") or "").strip()
    if not u or not text:
        raise RuntimeError("a DM needs a username and a message: one is empty")
    st, d = agent.st, agent.st.get_daily()
    if d["paused_until"] > time.time():
        raise RuntimeError("DMs are paused on this account (rate limit or captcha)")
    if d["count"] >= campaign.CEILING["dm"]:
        raise RuntimeError(f"daily DM ceiling reached ({d['count']}/{campaign.CEILING['dm']})")
    if d["next_dm_at"] > time.time():
        agent.b.wait(min(d["next_dm_at"] - time.time(), 300))
    lead = st.get_lead(u) or dict(username=u, subreddit=(it.get("sub") or "")[:40], post_url=it.get("target_url") or "",
                                  post_title=it.get("title") or "", snippet="", fit=0, intent="", reason="NestCRM calendar",
                                  source="calendar", created_at=time.time())
    lead.update(message=text, status="ready", error=None)
    st.put_lead(lead)
    agent.send_dm(lead)
    after = st.get_lead(u) or {}
    if after.get("status") != "sent":
        raise RuntimeError(after.get("error") or f"DM to u/{u} not sent ({after.get('status')})")
    return f"https://www.reddit.com/user/{u}/"


DELIVER = {"comment": _comment, "reply": lambda a, it: a.reply_to_url(it.get("target_url") or "", it.get("body") or "",
                                                                       cap=campaign.CEILING["comment"]),
           "post": _post, "dm": _dm}


WANDER = ("comment", "reply")


def deliver(agent, items: list[dict], gap=lambda: clamp(lognormal(90, 0.5), 40, 300)) -> list[dict]:
    """Send each item in turn, a person's pause between them. Never raises for one item; a Stop (the person pressed Stop, or a rate
    limit/captcha ended the session) leaves the rest for a later evening."""
    out: list[dict] = []
    done = _done(agent.st)
    sent_any = False
    for n, it in enumerate(items):
        iid = str(it.get("id"))
        if iid in done:  # it went out in a session whose result never reached the desktop
            out.append(dict(id=it.get("id"), status="done", url=done[iid].get("url", "")))
            continue
        if it.get("kind") not in KINDS:
            out.append(dict(id=it.get("id"), status="failed", error=f"unknown kind {it.get('kind')!r}"))
            continue
        try:
            agent.b.check()
            if it["kind"] in WANDER and hasattr(agent, "wander"):
                agent.wander("before commenting")  # 5-15 min of scrolling before each comment, in place of the short gap
            elif sent_any:
                agent.b.wait(gap())
            url = DELIVER[it["kind"]](agent, it) or ""
            _remember(agent.st, iid, url)
            out.append(dict(id=it.get("id"), status="done", url=url))
            sent_any = True
        except Stop as e:
            # a person's Stop leaves the browser to them; a rate limit or captcha (a Stop subclass) just ends the session
            human = type(e) is Stop
            out += [dict(id=x.get("id"), status="retry", error="session stopped" if human else str(e) or "rate limit or captcha")
                    for x in items[n:]]
            agent.stopped = getattr(agent, "stopped", False) or human
            return out  # stopped: no scrolling after
        except Exception as e:
            st = _classify(e)
            agent.st.log("warn" if st == "retry" else "error", f"calendar {it['kind']} #{iid}: {e}")
            out.append(dict(id=it.get("id"), status=st, error=str(e)))
    if any(o["status"] == "done" and k in WANDER for o, k in zip(out, [x.get("kind") for x in items])) and hasattr(agent, "wander"):
        try:
            agent.wander("after commenting")
        except Exception:
            pass  # the comments are out; a Stop now changes nothing
    return out
