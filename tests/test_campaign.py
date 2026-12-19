"""The campaign brain: which day and phase, what today allows, what Claude must write, and a session that writes nothing itself."""
import time

import pytest

from pigeon.agent import campaign, ops
from pigeon.agent.agent import Agent
from pigeon.agent.state import State

DAY = campaign.DAY


class FakeBridge:
    def __init__(self, posts=None, karma=10, join=None):
        self.cmds, self.nav = [], []
        self.posts = posts if posts is not None else [
            dict(id="p1", title="How do I find my first customers?", body="cold email isn't working", author="ann", permalink="/r/saas/comments/p1/x/", subreddit="saas"),
            dict(id="p2", title="Show off your cat", body="", author="bob", permalink="/r/saas/comments/p2/y/", subreddit="saas"),
        ]
        self.karma, self.join = karma, join or {"ok": True}
        self.page = type("P", (), {"url": "https://www.reddit.com/"})()

    ready = hud = wait = check = lambda self, *a, **k: None
    snapshot = lambda self, *a, **k: None

    def navigate(self, url, **k):
        self.nav.append(url)

    def click_nav(self, href, url):
        self.nav.append(url)
        return True

    def open_sub(self, name):
        self.nav.append(f"https://www.reddit.com/r/{name}/")
        return "search"

    def back(self):
        self.nav.append("back")
        return "arrow"

    def sort_feed(self, sort="rising"):
        self.nav.append(f"sort:{sort}")
        return True

    def search(self, q, here=False):
        self.nav.append(f"search:{q}")
        return list(getattr(self, "results", []))

    def cmd(self, c, timeout=0):
        self.cmds.append(c)
        if c["cmd"] == "browse":
            return {"ok": True, "posts": self.posts}
        if c["cmd"] == "readPost":
            return {"ok": True, "dwell": 30}
        if c["cmd"] == "join":
            return self.join
        if c["cmd"] == "scanInbox":
            return {"rooms": []}
        return {"ok": True}

    def reddit_json(self, path):
        if path == "/api/me.json":
            return {"data": {"name": "me_acct"}}
        if path.startswith("/user/"):
            return {"data": {"total_karma": self.karma}}
        return {"data": {"children": []}}

    def sent(self, kind):
        return [c for c in self.cmds if c["cmd"] == kind]


@pytest.fixture
def st(tmp_path):
    s = State(tmp_path / "pigeon.json")
    s.settings.update(writer="claude", my_username="me_acct", active_start=0, active_end=24, min_gap_sec=5, max_gap_sec=5)
    s.product = {"name": "Acme", "icp": "founders", "painPhrases": ["first customers"], "buyingSignals": [], "searchQueries": [], "competitors": []}
    s.subreddits = [dict(name="saas", subscribers=0, posts_per_day=0, icp_density=0, rules_risk="low", score=50, reason="", enabled=True, last_visited=0)]
    return s


def L(**kw):  # a lead as the agent stores it
    return {"fit": 80, "created_at": 1.0, "subreddit": "saas", **kw}


def on_day(st, n):
    st.campaign["start"] = time.time() - (n - 1) * DAY - 60


# ---- which day, which phase, what today allows
def test_before_the_first_session_it_is_day_one_of_warm_up(st):
    p = campaign.today(st)
    assert (p["day"], p["phase"], p["started"]) == (1, "Warm up", False)
    assert p["quota"]["dm"] == p["quota"]["post"] == 0 and 3 <= p["quota"]["upvote"] <= 9


@pytest.mark.parametrize("day,phase", [(1, "Warm up"), (7, "Warm up"), (8, "Join the conversation"), (14, "Join the conversation"), (15, "Outreach"), (90, "Outreach")])
def test_the_phase_follows_the_campaign_day(st, day, phase):
    on_day(st, day)
    assert campaign.today(st)["day"] == day and campaign.today(st)["phase"] == phase


def day_where(st, key, lo, hi, least=1):
    """The first campaign day in lo..hi on which the six-week plan has at least `least` of `key` for this account."""
    return next(d for d in range(lo, hi + 1) if campaign.plan_for(st.campaign or {}, d)[key] >= least)


def test_the_plan_adds_up_to_200_comments_200_dms_and_5_posts_and_varies(st):
    for seed in ("3", "5", "6", "8", "x"):
        rows = [campaign.plan_for({"seed": seed}, d) for d in range(1, campaign.PLAN_DAYS + 1)]
        assert [sum(r[k] for r in rows) for k in ("comment", "dm", "post")] == [200, 200, 5]
        assert all(abs(r["dm"] - t) <= 1 for r, t in zip(rows, campaign.PLAN_DM))  # each day within one of the table
        assert all(3 <= r["upvote"] <= 9 for r in rows) and len({r["upvote"] for r in rows}) > 3
        assert max(r["comment"] for r in rows) <= campaign.CEILING["comment"] and max(r["dm"] for r in rows) <= campaign.CEILING["dm"]
    weeks = {tuple(campaign.plan_for({"seed": s}, d)["comment"] for d in range(8, 15)) for s in ("3", "5", "6")}
    assert len(weeks) == 3  # no two accounts alike


def test_dms_only_start_on_day_seventeen_and_stay_under_the_cap(st):
    on_day(st, 16)
    assert campaign.today(st)["quota"]["dm"] == 0
    d = day_where(st, "dm", 17, 21)
    on_day(st, d)
    assert campaign.today(st)["quota"]["dm"] == campaign.plan_for(st.campaign, d)["dm"]
    st.settings["daily_dm_cap"] = 0
    assert campaign.today(st)["quota"]["dm"] == 0


def test_posting_waits_for_the_karma(st):
    on_day(st, day_where(st, "post", 15, 42))
    p = campaign.today(st, karma=12)
    assert p["quota"]["post"] == 0 and "50 karma" in p["notes"][0]
    assert campaign.today(st, karma=50)["quota"]["post"] == 1


def test_what_was_done_today_comes_off_the_quota(st):
    on_day(st, 9)
    d = st.get_daily()
    d.update(comments=2, upvotes=4, browse_sec=600)
    p = campaign.today(st)
    assert (p["left"]["comment"], p["left"]["upvote"], p["left"]["browse_min"]) == (
        max(0, p["quota"]["comment"] - 2), max(0, p["quota"]["upvote"] - 4), 10)


# ---- what Claude has to write
def test_claude_is_asked_for_replies_first_then_only_what_today_allows(st):
    on_day(st, day_where(st, "comment", 8, 14, least=3))  # a few comments that day, no DMs yet
    n = campaign.today(st)["quota"]["comment"]
    st.engagements.append(dict(id="e1", status="new", author="zed", subreddit="saas", text="thanks! how?", kind="comment_reply"))
    for i in range(5):
        st.opportunities.append(dict(id=f"o{i}", status="pending", draft="", title="t", subreddit="saas", post_url="u", snippet="s"))
    st.put_lead(L(username="ann", status="queued", message=""))
    words = campaign.needs_words(st, campaign.today(st))
    assert [w["kind"] for w in words] == ["reply"] + ["comment"] * min(n, 5)  # no DM before outreach


def test_a_written_comment_counts_toward_today(st):
    on_day(st, day_where(st, "comment", 8, 14, least=3))
    n = campaign.today(st)["quota"]["comment"]
    st.opportunities += [dict(id="w", status="pending", draft="done", title="t", subreddit="saas", post_url="u"),
                         dict(id="a", status="pending", draft=""), dict(id="b", status="pending", draft=""), dict(id="c", status="pending", draft="")]
    assert [w["id"] for w in campaign.needs_words(st, campaign.today(st)) if w["kind"] == "comment"] == ["a", "b", "c"][:n - 1]


def test_a_post_is_asked_for_only_when_today_allows_one_and_none_is_written(st):
    on_day(st, day_where(st, "post", 15, 42))
    st.campaign["karma"] = 80
    assert any(w["kind"] == "post" for w in campaign.needs_words(st, campaign.today(st)))
    ops.idea_add(ops.Ctx(st, None, None), {"subreddit": "saas", "title": "What I learned", "body": "..."})
    assert not any(w["kind"] == "post" for w in campaign.needs_words(st, campaign.today(st)))


# ---- changing the schedule
def test_an_edited_schedule_is_clamped_and_made_contiguous(st):
    out = ops.campaign_set(ops.Ctx(st, None, None), {"schedule": [
        dict(name="Later", from_day=10, quota=dict(comment=99, dm=5)), dict(name="First", from_day=3, to_day=4, quota=dict(upvote=5))]})
    s = out["schedule"]
    assert [(p["name"], p["from_day"], p["to_day"]) for p in s] == [("First", 1, 9), ("Later", 10, None)]
    assert s[1]["quota"]["comment"] == campaign.CEILING["comment"]
    with pytest.raises(ValueError):
        campaign.clean_schedule([dict(quota=dict(tweet=3))])
    ops.campaign_set(ops.Ctx(st, None, None), {"reset_schedule": True})
    assert campaign.schedule_of(st) == campaign.DEFAULT_SCHEDULE


def test_an_already_warm_account_can_be_put_on_a_later_day(st):
    out = ops.campaign_set(ops.Ctx(st, None, None), {"day": 15})
    assert out["campaign"]["day"] == 15 and out["campaign"]["phase"] == "Outreach"
    assert ops.campaign_set(ops.Ctx(st, None, None), {"restart": True})["campaign"]["day"] == 1


def test_forget_today_starts_todays_browsing_over_but_never_the_sending_limits(st):
    d = st.get_daily()
    d.update(browse_sec=1229, upvotes=8, joins=2, count=3, comments=1, posts=1)
    assert campaign.today(st)["left"]["browse_min"] == 0
    out = ops.campaign_set(ops.Ctx(st, None, None), {"forget_today": True})
    left = out["campaign"]["left"]
    assert left["browse_min"] == 20 and left["upvote"] == campaign.today(st)["quota"]["upvote"] and left["join"] == 2
    assert (st.get_daily()["count"], st.get_daily()["comments"], st.get_daily()["posts"]) == (3, 1, 1)


def test_reply_later_only_for_people_who_answered(st):
    c = ops.Ctx(st, None, None)
    st.put_lead(L(username="ann", status="sent", message="hi"))
    with pytest.raises(RuntimeError):
        ops.reply_later(c, {"kind": "dm", "id": "ann", "text": "thanks"})
    st.patch_lead("ann", status="replied")
    ops.reply_later(c, {"kind": "dm", "id": "ann", "text": "thanks"})
    assert st.get_lead("ann")["reply_draft"] == "thanks"


# ---- a session
def test_a_warm_up_session_browses_joins_and_upvotes_but_writes_finds_and_sends_nothing(st):
    b = FakeBridge()
    st.put_lead(L(username="ann", status="ready", message="hi ann", subreddit="saas"))  # written, but day 1 allows no DMs
    st.opportunities.append(dict(id="o", status="pending", draft="nice", title="t", subreddit="saas", post_url="https://www.reddit.com/r/saas/comments/o/"))
    plan = Agent(b, st, None).campaign(minutes=0.02)
    assert st.campaign["start"] and plan["day"] == 1 and st.campaign["karma"] == 10
    assert b.sent("join") and b.sent("readPost") and b.sent("upvote")
    assert not b.sent("dm") and not b.sent("submitPost")  # warm-up comments from the plan, but no DMs or posts
    assert len(st.opportunities) == 1 and len(st.leads) == 1  # warm-up browsing finds nothing for Claude to write to
    assert st.subreddits[0]["joined"] and st.get_daily()["joins"] == 1


def test_a_session_that_finishes_the_days_work_closes_the_browser(st):
    st.get_daily()["browse_sec"] = 1200 - 1e-6  # one last visit to go
    a = Agent(FakeBridge(), st, None)
    a.campaign(minutes=0.05)
    assert a.day_done
    a = Agent(FakeBridge(), st, None)  # started again after the day was done: leaves the window the person just opened alone
    a.campaign(minutes=0.05)
    assert not a.day_done


def test_stop_during_the_closing_countdown_or_auto_close_off_keeps_the_browser_open(st):
    from pigeon.agent.bridge import Stop
    st.get_daily()["browse_sec"] = 1200 - 1e-6
    b = FakeBridge()
    def wait(s):
        if s == 10:
            raise Stop()
    b.wait = wait
    a = Agent(b, st, None)
    a.campaign(minutes=0.05)
    assert not a.day_done
    st.get_daily()["browse_sec"] = 1200 - 1e-6
    st.settings["auto_close"] = False
    a = Agent(FakeBridge(), st, None)
    a.campaign(minutes=0.05)
    assert not a.day_done


def test_reading_a_post_goes_back_to_the_feed_before_the_next_one(st):
    b = FakeBridge()
    Agent(b, st, None).campaign(minutes=0.02)
    reads = [i for i, c in enumerate(b.cmds) if c["cmd"] == "readPost"]
    assert len(reads) >= 2 and "back" in b.nav
    first_post = b.nav.index(next(u for u in b.nav if "/comments/" in u))
    assert b.nav[first_post + 1] == "back"  # never straight from one post to the next


def test_an_outreach_session_delivers_what_claude_wrote_and_finds_more(st, monkeypatch):
    on_day(st, day_where(st, "dm", 17, 42, least=2))
    b = FakeBridge()
    st.put_lead(L(username="ann_old", status="ready", message="hi there", subreddit="saas", post_url="/r/saas/comments/9/"))
    st.opportunities.append(dict(id="o", status="pending", draft="Here's what worked for me", title="t", subreddit="saas",
                                 post_url="https://www.reddit.com/r/saas/comments/o/"))
    st.put_lead(L(username="zoe", status="replied", message="hi", reply_draft="glad it helped", thread=[]))
    monkeypatch.setattr(Agent, "check_replies", lambda self: 0)
    Agent(b, st, None).campaign(minutes=0.02)
    assert [c["text"] for c in b.sent("postComment")] == ["Here's what worked for me"]
    assert {c["text"] for c in b.sent("dm")} == {"hi there", "glad it helped"}
    assert st.get_lead("zoe")["status"] == "sent" and not st.get_lead("zoe")["reply_draft"]
    found = st.get_lead("ann")
    assert found and found["status"] == "queued" and not found.get("message") and "first customers" in found["reason"]  # found, left for Claude
    assert any(o["id"] == "p1" and o["draft"] == "" for o in st.opportunities)
    assert not st.get_lead("bob")  # nothing in that post fits


# ---- rising posts, their comments, and the product's own topics (founder: "automatically looks for rising posts and comments",
#      "search for its own topics")
class ThreadBridge(FakeBridge):
    def __init__(self, comments=None, **k):
        super().__init__(**k)
        self.comments = comments or []

    def cmd(self, c, timeout=0):
        if c["cmd"] == "readPost":
            self.cmds.append(c)
            return {"ok": True, "dwell": 30, "comments": self.comments}
        return super().cmd(c, timeout)


def test_a_finding_visit_switches_to_rising_and_puts_rising_threads_first(st, monkeypatch):
    on_day(st, 15)
    monkeypatch.setattr(Agent, "check_replies", lambda self: 0)
    monkeypatch.setattr("random.random", lambda: 0.5)  # no topic search this time; rising, yes
    b = ThreadBridge()
    Agent(b, st, None).campaign(minutes=0.02)
    assert "sort:rising" in b.nav
    o = next(o for o in st.opportunities if o["id"] == "p1")
    assert o["rising"] and o["why"].startswith("rising · ")
    reads = [b.nav.index(u) for u in b.nav if "/comments/p1/" in u]
    assert reads and reads[0] < min(b.nav.index(u) for u in b.nav if "/comments/p2/" in u or u == "back")  # the best match is read first


def test_people_in_a_threads_comments_who_fit_become_leads_for_claude(st, monkeypatch):
    on_day(st, day_where(st, "dm", 17, 42, least=2))
    monkeypatch.setattr(Agent, "check_replies", lambda self: 0)
    monkeypatch.setattr("random.random", lambda: 0.5)
    b = ThreadBridge(comments=[
        dict(id="c1", author="cara", text="Same here, getting my first customers is brutal", permalink="/r/saas/comments/p1/x/c1/"),
        dict(id="c2", author="dan", text="nice cat", permalink="/r/saas/comments/p1/x/c2/"),
        dict(id="c3", author="ann", text="first customers is all I think about", permalink="/r/saas/comments/p1/x/c3/")])  # the poster
    Agent(b, st, None).campaign(minutes=0.02)
    cara = st.get_lead("cara")
    assert cara and cara["status"] == "queued" and not cara.get("message")
    assert "commented 'first customers'" in cara["reason"] and "brutal" in cara["snippet"] and cara["post_url"].endswith("/c1/")
    assert not st.get_lead("dan")


def test_it_searches_reddit_for_the_products_own_topics_and_reads_what_fits(st, monkeypatch):
    on_day(st, 15)
    st.product["searchQueries"] = ["how to get first customers"]
    monkeypatch.setattr(Agent, "check_replies", lambda self: 0)
    monkeypatch.setattr("random.random", lambda: 0.1)  # this visit is a search
    b = ThreadBridge()
    b.results = [dict(id="s1", permalink="/r/startups/comments/s1/", title="Where did your first customers come from?", subreddit="startups"),
                 dict(id="s2", permalink="/r/startups/comments/s2/", title="Weekly memes thread", subreddit="startups")]
    Agent(b, st, None).campaign(minutes=0.02)
    searched = [u for u in b.nav if u.startswith("search:")]
    assert searched and len(searched) == len(set(searched))  # a topic is searched once a day, not over and over
    assert "https://www.reddit.com/r/startups/comments/s1/" in b.nav  # opened the result that fits (by clicking it)


def test_the_campaign_job_needs_no_model_and_no_product(tmp_path):
    from tests.test_claude_writer import host
    h = host(tmp_path, "claude")
    h.st.product = None
    code, out = h.h_job({"kind": "campaign", "args": {}})
    assert code == 200 and out["job"] == "campaign", out


def test_a_subreddits_promotion_risk_can_be_set_and_a_high_one_gets_no_post(st):
    c = ops.Ctx(st, None, None)
    ops.subs_edit(c, {"risk": {"r/SaaS": "high"}})
    assert st.subreddits[0]["rules_risk"] == "high"
    with pytest.raises(RuntimeError):
        ops.subs_edit(c, {"risk": {"saas": "extreme"}})
    with pytest.raises(RuntimeError):
        ops.subs_edit(c, {"risk": {"nosuchsub": "high"}})
    ops.idea_add(c, {"subreddit": "saas", "title": "What I learned", "body": "..."})
    with pytest.raises(RuntimeError, match="rules risk: high"):
        Agent(FakeBridge(), st, None).submit_idea(st.post_ideas[0]["id"])


def test_a_post_is_never_suggested_for_a_high_risk_subreddit(st):
    on_day(st, day_where(st, "post", 15, 42))
    st.campaign["karma"] = 80
    st.subreddits.append(dict(st.subreddits[0], name="indiehackers", rules_risk="medium"))
    ops.subs_edit(ops.Ctx(st, None, None), {"risk": {"saas": "high"}})
    post = next(w for w in campaign.needs_words(st, campaign.today(st)) if w["kind"] == "post")
    assert post["subreddits"] == ["indiehackers"]


def test_the_plan_stops_after_day_48_but_upvotes_go_on(st):
    for seed in ("3", "5"):
        after = [campaign.plan_for({"seed": seed}, d) for d in range(campaign.PLAN_DAYS + 1, campaign.PLAN_DAYS + 10)]
        assert all(r["comment"] == r["dm"] == r["post"] == 0 and 3 <= r["upvote"] <= 9 for r in after)
