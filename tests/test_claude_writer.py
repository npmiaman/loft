"""Claude is the writer: with writer=claude the agent only FINDS. It never writes a DM, comment or post, it keeps what people
write back so Claude can read it, and it answers only people who wrote first. No browser: a fake bridge stands in for the page."""
import pytest

from pigeon.agent import ops
from pigeon.agent.agent import Agent
from pigeon.agent.state import State


class FakeBridge:
    def __init__(self, replies=None, rooms=None, dm_result=None):
        self.cmds, self.nav, self.inbox, self.rooms = [], [], replies or [], rooms or []
        self.dm_result = dm_result or {"ok": True}
        self.page = type("P", (), {"url": "https://www.reddit.com/"})()

    ready = hud = wait = check = lambda self, *a, **k: None
    snapshot = lambda self, *a, **k: None

    def navigate(self, url, **k):
        self.nav.append(url)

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
        if c["cmd"] == "scanInbox":
            return {"rooms": self.rooms}
        return self.dm_result if c["cmd"] == "dm" else {"ok": True}

    def reddit_json(self, path):
        return {"data": {"children": [{"data": d} for d in self.inbox]}}


@pytest.fixture
def st(tmp_path):
    s = State(tmp_path / "pigeon.json")
    s.settings["writer"] = "claude"
    s.product = {"name": "Acme", "icp": "founders"}
    return s


def lead(username, status, **kw):
    return dict(username=username, subreddit="saas", post_url="/r/saas/comments/1/x/", post_title="Need help", snippet="I can't find customers",
                fit=88, intent="asks", reason="asks for help", status=status, source="browse", created_at=1.0, **kw)


def ctx(st):
    return ops.Ctx(st, None, None)


# ---- the agent does not write ----
def test_the_agent_leaves_queued_leads_for_claude(st):
    st.put_lead(lead("ann", "queued"))
    a = Agent(FakeBridge(), st, llm=None)  # no model key at all: nothing here may need one
    a.prepare_queued(3)
    assert st.get_lead("ann")["status"] == "queued" and not st.get_lead("ann").get("message")


def test_lead_write_and_ideas_generate_are_refused_in_claude_mode(st):
    st.put_lead(lead("ann", "queued"))
    with pytest.raises(RuntimeError, match="Claude writes"):
        ops.run_state_op(ctx(st), "lead_write", {"all": True})
    with pytest.raises(RuntimeError, match="Claude writes"):
        ops.run_state_op(ctx(st), "ideas_generate", {})
    st.settings["writer"] = "ai"  # the old behaviour is untouched when the setting is off
    with pytest.raises(RuntimeError, match="No DeepSeek key"):
        ops.run_state_op(ctx(st), "ideas_generate", {})


def test_a_thread_is_queued_with_an_empty_draft_and_the_post_text(st):
    a = Agent(FakeBridge(), st, llm=None)
    post = {"id": "p1", "permalink": "/r/saas/comments/p1/t/", "title": "How do I get users?", "subreddit": "saas", "author": "bob", "body": "Launched last week, nobody came."}
    a.maybe_draft_opportunity(post, {"comment_fit": True, "reason": "asking for growth advice"})
    o = st.opportunities[0]
    assert o["draft"] == "" and o["snippet"].startswith("Launched last week") and o["why"] == "asking for growth advice" and o["status"] == "pending"
    with pytest.raises(RuntimeError, match="hasn't been written"):
        a.post_opportunity("p1")  # an empty comment can never be posted


def test_writer_setting_only_accepts_ai_or_claude(st):
    ops.run_state_op(ctx(st), "settings_set", {"pairs": {"writer": "ai"}})
    with pytest.raises(RuntimeError, match="writer must be"):
        ops.run_state_op(ctx(st), "settings_set", {"pairs": {"writer": "robot"}})


# ---- Claude writes ----
def test_claude_writes_a_dm_then_approves_it(st):
    st.put_lead(lead("ann", "queued"))
    ops.run_state_op(ctx(st), "lead_edit", {"username": "ann", "message": "Hey Ann, saw you can't find customers..."})
    assert st.get_lead("ann")["status"] == "draft"
    ops.run_state_op(ctx(st), "lead_approve", {"username": "ann"})
    assert st.get_lead("ann")["status"] == "ready"


def test_claude_adds_its_own_comment_and_post(st):
    ops.run_state_op(ctx(st), "opp_add", {"url": "https://www.reddit.com/r/saas/comments/abc/x/", "draft": "Try X", "title": "T"})
    o = st.opportunities[0]
    assert (o["id"], o["subreddit"], o["draft"], o["status"]) == ("abc", "saas", "Try X", "pending")
    with pytest.raises(RuntimeError, match="already"):
        ops.run_state_op(ctx(st), "opp_add", {"url": "https://www.reddit.com/r/saas/comments/abc/x/", "draft": "again"})
    for bad in ({"url": "https://example.com/comments/x", "draft": "hi"}, {"url": "https://www.reddit.com/r/saas/", "draft": "hi"},
                {"url": "https://www.reddit.com/r/saas/comments/z/x/", "draft": " "}):
        with pytest.raises(RuntimeError):
            ops.run_state_op(ctx(st), "opp_add", bad)
    out = ops.run_state_op(ctx(st), "idea_add", {"subreddit": "r/saas", "title": "What worked for us", "body": "..."})
    i = st.post_ideas[0]
    assert (i["id"], i["subreddit"], i["title"]) == (out["id"], "saas", "What worked for us")
    with pytest.raises(RuntimeError):
        ops.run_state_op(ctx(st), "idea_add", {"subreddit": "bad name!", "title": "x"})


# ---- reading and answering replies ----
def test_what_they_wrote_is_kept_for_claude_to_read(st):
    st.put_lead(lead("ann", "sent", sent_at=100.0, message="Hey Ann"))
    st.put_lead(lead("bob", "sent", sent_at=100.0, message="Hey Bob"))
    b = FakeBridge(replies=[{"author": "ann", "created_utc": 200, "body": "Sure, what do you do?"}],
                   rooms=[{"text": "bob\nNot interested, thanks", "unread": True}])
    n = Agent(b, st, llm=None).check_replies()
    assert n == 2
    ann, bob = st.get_lead("ann"), st.get_lead("bob")
    assert ann["status"] == "replied" and ann["reply_text"] == "Sure, what do you do?"
    assert ann["thread"][-1]["who"] == "them" and ann["thread"][-1]["text"] == "Sure, what do you do?"
    assert bob["status"] == "replied" and "Not interested" in bob["reply_text"]


def test_reply_only_to_people_who_wrote_first(st):
    for u, status in (("ann", "replied"), ("bob", "sent"), ("cat", "draft"), ("dan", "queued")):
        st.put_lead(lead(u, status))
    b = FakeBridge()
    a = Agent(b, st, llm=None)
    for u in ("bob", "cat", "dan", "nobody"):
        with pytest.raises(RuntimeError, match="replied to us"):
            a.reply_dm(u, "hello")  # no cold DM through the reply door
    with pytest.raises(RuntimeError, match="empty"):
        a.reply_dm("ann", "  ")
    assert not b.cmds
    a.reply_dm("ann", "Thanks Ann. We help with X.")
    assert b.cmds[-1] == {"cmd": "dm", "text": "Thanks Ann. We help with X."} and b.nav[-1].endswith("/user/ann/")
    ann = st.get_lead("ann")
    assert ann["status"] == "sent" and ann["thread"][-1] == {**ann["thread"][-1], "who": "us", "text": "Thanks Ann. We help with X."}


def test_reply_is_outside_the_dm_cap_but_not_outside_a_pause(st):
    st.put_lead(lead("ann", "replied"))
    d = st.get_daily()
    d["count"] = st.settings["daily_dm_cap"] + 5  # cap blown for cold DMs
    b = FakeBridge()
    Agent(b, st, llm=None).reply_dm("ann", "Still answering people who wrote to us")
    assert st.get_daily()["count"] == st.settings["daily_dm_cap"] + 5  # a reply doesn't use the cold-DM budget
    st.put_lead(lead("bea", "replied"))
    from pigeon.agent import governor
    governor.pause_for(st, 3600)
    with pytest.raises(RuntimeError, match="paused"):
        Agent(b, st, llm=None).reply_dm("bea", "should not go")


def test_a_failed_reply_stays_unanswered_and_a_rate_limit_pauses(st):
    st.put_lead(lead("ann", "replied"))
    a = Agent(FakeBridge(dm_result={"ok": False, "code": "rate-limit", "error": "slow down"}), st, llm=None)
    with pytest.raises(RuntimeError, match="Reply not sent"):
        a.reply_dm("ann", "hi")
    assert st.get_lead("ann")["status"] == "replied"  # still waiting for an answer, nothing recorded as sent
    assert st.get_daily()["paused_until"] > 0


def test_someone_who_engaged_publicly_can_be_dmd_through_the_normal_path(st):
    engagement(st, id="t1_c9", author="bob", text="Which tool did you mean?", kind="comment_reply")
    out = ops.run_state_op(ctx(st), "engagement_to_lead", {"id": "t1_c9", "message": "Hey Bob, you asked which tool: it's..."})
    l = st.get_lead("bob")
    assert l["status"] == "draft" and l["source"] == "engaged" and l["from_engagement"] == "t1_c9"
    assert l["snippet"].startswith("Which tool") and "comment reply" in l["reason"] and "approve" in out["out"]
    assert l["status"] != "ready"  # still has to be approved, then sent through the daily cap like any DM
    ops.run_state_op(ctx(st), "lead_approve", {"username": "bob"})
    assert st.get_lead("bob")["status"] == "ready"


def test_dm_an_engager_refuses_what_it_should(st):
    engagement(st, id="t1_c9", author="bob")
    with pytest.raises(RuntimeError, match="no such engagement"):
        ops.run_state_op(ctx(st), "engagement_to_lead", {"id": "nope", "message": "hi"})
    with pytest.raises(RuntimeError, match="empty"):
        ops.run_state_op(ctx(st), "engagement_to_lead", {"id": "t1_c9", "message": " "})
    ops.run_state_op(ctx(st), "engagement_to_lead", {"id": "t1_c9", "message": "hi"})
    with pytest.raises(RuntimeError, match="already a lead"):
        ops.run_state_op(ctx(st), "engagement_to_lead", {"id": "t1_c9", "message": "again"})  # never two DMs to one person
    engagement(st, id="t1_c8", author="carl")
    st.contacted["carl"] = 1.0
    with pytest.raises(RuntimeError, match="already messaged"):
        ops.run_state_op(ctx(st), "engagement_to_lead", {"id": "t1_c8", "message": "hi"})


def engagement(st, **kw):  # same shape the agent records
    e = dict(id="t1_c9", comment_id="t1_c9", kind="comment_reply", author="bob", text="Which tool?", subreddit="saas", title="T",
             context_url="https://www.reddit.com/r/saas/comments/p1/finding/c9/", status="new", created_at=1.0)
    st.engagements.insert(0, {**e, **kw})


# ---- Claude finds too: the agent needs no model of its own ----
def host(tmp_path, writer):
    from pigeon.agent.attach import PigeonHost
    h = PigeonHost(7, tmp_path, None, llm_factory=lambda st: None)  # no model key anywhere
    h.st.settings["writer"] = writer
    h.st.product = {"name": "Acme", "icp": "x"}
    return h


def test_find_runs_and_unscored_scans_need_no_model_key_when_claude_is_the_finder(tmp_path):
    h = host(tmp_path, "claude")
    code, out = h.h_job({"kind": "run", "args": {"mode": "find"}})
    assert code == 200, out
    h.state = "idle"
    assert h.h_job({"kind": "scan", "args": {"url": "https://www.reddit.com/r/x/comments/1/"}})[0] == 200


def test_without_claude_as_finder_the_model_key_is_still_required(tmp_path):
    h = host(tmp_path, "ai")
    code, out = h.h_job({"kind": "run", "args": {"mode": "find"}})
    assert code == 400 and "DeepSeek" in out["detail"]


def test_setup_and_discover_still_need_a_model_key(tmp_path):
    assert host(tmp_path, "claude").h_job({"kind": "setup", "args": {"url": "https://x.io"}})[0] == 400


def test_claude_can_write_the_product_and_subreddits_itself(st):
    st.product = None
    with pytest.raises(RuntimeError, match="at least"):
        ops.run_state_op(ctx(st), "product_set", {"fields": {"icp": "founders"}})
    st.product = None
    ops.run_state_op(ctx(st), "product_set", {"fields": {"name": "Acme", "icp": "founders", "painPhrases": "a|b"}})
    assert st.product["name"] == "Acme" and st.product["painPhrases"] == ["a", "b"] and st.product["competitors"] == []
    ops.run_state_op(ctx(st), "subs_edit", {"add": ["r/saas"]})
    assert [s["name"] for s in st.subreddits if s["enabled"]] == ["saas"]


def test_a_browse_session_reads_like_a_person_but_queues_and_grades_nothing(st):
    st.settings["writer"] = "claude"
    b = FakeBridge()
    b.cmd = lambda c, timeout=0: ({"posts": [dict(id="p1", author="ann", title="Need customers", permalink="/r/saas/comments/p1/x/", body="help")]}
                                  if c["cmd"] == "browse" else {"ok": True})
    b.click_nav = lambda *a, **k: None
    a = Agent(b, st, llm=None)
    a.visit_subreddit(dict(name="saas", last_visited=0, enabled=True))
    assert not st.list_leads() and not st.opportunities
