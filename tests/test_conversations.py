"""Claude has to know how a conversation has gone before it writes the next line. These cover reading a whole chat, recording replies to
our comments and posts, and answering a specific comment: the page commands in real Camoufox on mock pages, the rest with a fake page."""
import pytest

from pigeon.agent.agent import Agent
from pigeon.agent.bridge import Bridge
from tests.test_claude_writer import FakeBridge, lead, st  # noqa: F401  (fixture)
from tests.test_pigeon import browser, mock_reddit, needs_browser, page, page_global  # noqa: F401  (fixtures)


# ---- the page commands, in a real browser ----
@needs_browser
def test_read_chat_returns_the_whole_conversation_in_order(page):
    b = Bridge(page, pace=2)
    page.goto("https://www.reddit.com/room/!a:reddit.com")
    b.ready()
    r = b.cmd({"cmd": "readChat"})
    assert r["ok"]
    texts = [m["text"] for m in r["messages"]]
    # older history above the fold (the 'filler' lines) was loaded by scrolling to the top, and nothing is read twice
    assert texts[0].startswith("filler 7") and len(texts) == len(set(texts)) == 14
    real = [m for m in r["messages"] if not m["text"].startswith("filler")]
    assert [m["who"] for m in real] == ["them", "us", "them", "us", "them", "them"]
    assert real[0]["text"].startswith("Hi, saw your post") and real[-1]["text"] == "Also, how long does setup take?"
    assert "Does it work for B2B only? What does it cost?" in r["transcript"]  # the plain transcript is always there


@needs_browser
def test_reply_goes_under_the_right_comment_only(page):
    b = Bridge(page, pace=2)
    page.goto("https://www.reddit.com/r/saas/comments/p1/t1/c2/")
    b.ready()
    text = "Glad you asked: mostly communities where people already ask for this."
    r = b.cmd({"cmd": "replyToComment", "commentId": "t1_c2", "text": text})
    assert r["ok"], r
    assert page_global(page, "window.__log.replies") == [{"to": "t1_c2", "text": text}]  # not c1, not a top-level comment


@needs_browser
def test_reply_to_a_missing_comment_fails_cleanly(page):
    b = Bridge(page, pace=2)
    page.goto("https://www.reddit.com/r/saas/comments/p1/t1/c2/")
    b.ready()
    r = b.cmd({"cmd": "replyToComment", "commentId": "t1_zzz", "text": "hi"})
    assert not r["ok"] and r["code"] == "comment-not-found"
    assert page_global(page, "window.__log.replies") == []


# ---- the agent's side, with a fake page ----
def inbox_item(kind, author, body, **d):
    return {"kind": kind, "data": {"author": author, "body": body, "created_utc": 4_000_000_000, **d}}


def comment_json(me="me"):
    """What Reddit returns for /comments/p1.json?comment=c9: the post, then top comment -> our reply -> their answer -> a reply under it."""
    leaf = {"kind": "t1", "data": {"id": "c11", "author": "carol", "body": "And is there a free tier?", "replies": ""}}
    target = {"kind": "t1", "data": {"id": "c9", "author": "bob", "body": "Which tool did you mean?", "replies": {"data": {"children": [leaf]}}}}
    ours = {"kind": "t1", "data": {"id": "c5", "author": me, "body": "I'd try a community-first approach.", "replies": {"data": {"children": [target]}}}}
    top = {"kind": "t1", "data": {"id": "c1", "author": "alice", "body": "How do I find customers?", "replies": {"data": {"children": [ours]}}}}
    post = {"data": {"children": [{"data": {"title": "Finding first customers", "author": "alice", "selftext": "Nobody knows my product."}}]}}
    return [post, {"data": {"children": [top]}}]


class ConvBridge(FakeBridge):
    def __init__(self, inbox=None, pms=None, chat=None, **kw):
        super().__init__(**kw)
        self.inbox_kids, self.pms, self.chat = inbox or [], pms or [], chat or {"ok": False}

    def reddit_json(self, path):
        if path.startswith("/message/inbox"):
            return {"data": {"children": self.inbox_kids}}
        if path.startswith("/message/messages"):
            return {"data": {"children": self.pms}}
        if path.startswith("/comments/"):
            return comment_json()
        raise AssertionError(path)

    def cmd(self, c, timeout=0):
        self.cmds.append(c)
        if c["cmd"] == "openChat":
            return {"ok": True}
        if c["cmd"] == "readChat":
            return self.chat
        return super().cmd(c, timeout)


def test_replies_to_our_comments_are_recorded_with_the_whole_exchange(st):
    st.settings["my_username"] = "me"
    b = ConvBridge(inbox=[inbox_item("t1", "bob", "Which tool did you mean?", name="t1_c9", type="comment_reply", subreddit="saas",
                                     link_title="Finding first customers", context="/r/saas/comments/p1/finding/c9/?context=3"),
                          inbox_item("t1", "me", "talking to myself", name="t1_c10"),
                          inbox_item("t1", "AutoModerator", "rules", name="t1_c12")])
    assert Agent(b, st, llm=None).check_replies() == 1
    (e,) = st.engagements
    assert (e["author"], e["kind"], e["status"], e["subreddit"]) == ("bob", "comment_reply", "new", "saas")
    ctx = e["context"]
    assert ctx["post"]["title"] == "Finding first customers"
    assert [(c["author"], c["mine"]) for c in ctx["chain"]] == [("alice", False), ("me", True), ("bob", False)]  # who said what, in order
    assert [r["author"] for r in ctx["replies"]] == ["carol"]
    Agent(b, st, llm=None).check_replies()
    assert len(st.engagements) == 1  # seen once, never recorded twice


def test_a_message_from_someone_we_never_contacted_becomes_a_lead_we_can_answer(st):
    st.settings["my_username"] = "me"
    b = ConvBridge(inbox=[inbox_item("t4", "newperson", "Hi! Saw your comment, what does your product do?", name="t4_x")])
    assert Agent(b, st, llm=None).check_replies() == 1
    l = st.get_lead("newperson")
    assert l["status"] == "replied" and l["source"] == "inbound" and l["reply_text"].startswith("Hi! Saw your comment")
    Agent(b, st, llm=None).reply_dm("newperson", "Thanks for writing. It finds people with the problem.")  # they wrote first: allowed


def test_the_whole_dm_conversation_is_read_not_just_the_last_line(st):
    st.settings["my_username"] = "me"
    st.put_lead(lead("ann", "sent", sent_at=100.0, message="Hey Ann"))
    pms = [{"data": {"author": "ann", "dest": "me", "body": "Sure, what do you do?", "created_utc": 300}},
           {"data": {"author": "me", "dest": "ann", "body": "Hey Ann, saw your post.", "created_utc": 200}},
           {"data": {"author": "zed", "dest": "me", "body": "someone else's", "created_utc": 250}}]
    chat = {"ok": True, "messages": [{"who": "us", "text": "Hey Ann"}, {"who": "them", "text": "Sure, what do you do?"}], "transcript": "Hey Ann\nSure, what do you do?"}
    b = ConvBridge(inbox=[inbox_item("t4", "ann", "Sure, what do you do?", created_utc=500)], pms=pms, chat=chat)
    Agent(b, st, llm=None).check_replies()  # finds the reply, then reads the conversation by itself
    conv = st.get_lead("ann")["conversation"]
    assert [(m["who"], m["text"]) for m in conv["pm"]] == [("us", "Hey Ann, saw your post."), ("them", "Sure, what do you do?")]  # oldest first, only Ann
    assert conv["chat_ok"] and [m["who"] for m in conv["chat"]] == ["us", "them"] and "what do you do" in conv["transcript"]
    assert {"cmd": "openChat"} in b.cmds and {"cmd": "readChat"} in b.cmds


def test_a_conversation_that_cant_be_read_still_returns_what_it_has(st):
    st.settings["my_username"] = "me"
    st.put_lead(lead("ann", "replied"))
    conv = Agent(ConvBridge(chat={"ok": False}), st, llm=None).read_conversation("ann")
    assert conv["chat"] == [] and conv["chat_ok"] is False
    with pytest.raises(RuntimeError, match="No lead"):
        Agent(ConvBridge(), st, llm=None).read_conversation("nobody")


def engagement(st, **kw):
    e = dict(id="t1_c9", comment_id="t1_c9", kind="comment_reply", author="bob", text="Which tool?", subreddit="saas", title="T",
             context_url="https://www.reddit.com/r/saas/comments/p1/finding/c9/", status="new", created_at=1.0)
    st.engagements.insert(0, {**e, **kw})


def test_reply_comment_answers_only_something_that_was_done_to_us(st):
    engagement(st)
    b = ConvBridge()
    a = Agent(b, st, llm=None)
    with pytest.raises(RuntimeError, match="No such engagement"):
        a.reply_comment("t1_nope", "hi")
    with pytest.raises(RuntimeError, match="empty"):
        a.reply_comment("t1_c9", " ")
    a.reply_comment("t1_c9", "It's a tool that finds people with the problem.")
    assert b.cmds[-1] == {"cmd": "replyToComment", "commentId": "t1_c9", "text": "It's a tool that finds people with the problem."}
    assert b.nav[-1].endswith("/comments/p1/finding/c9/")
    e = st.engagements[0]
    assert e["status"] == "answered" and e["answer"].startswith("It's a tool")
    with pytest.raises(RuntimeError, match="already answered"):
        a.reply_comment("t1_c9", "again")  # never answers the same person twice


def test_reply_comment_respects_a_pause_and_reports_failures(st):
    engagement(st)
    from pigeon.agent import governor
    governor.pause_for(st, 3600)
    with pytest.raises(RuntimeError, match="paused"):
        Agent(ConvBridge(), st, llm=None).reply_comment("t1_c9", "x")
    st.get_daily()["paused_until"] = 0
    bad = ConvBridge(dm_result={"ok": True})
    bad.cmd = lambda c, timeout=0: {"ok": False, "code": "rate-limit", "error": "slow down"}
    with pytest.raises(RuntimeError, match="Reply not posted"):
        Agent(bad, st, llm=None).reply_comment("t1_c9", "x")
    assert st.engagements[0]["status"] == "new" and st.get_daily()["paused_until"] > 0


def test_open_only_opens_reddit_or_extension_pages():
    from pigeon.agent.attach import PigeonHost
    import tempfile, pathlib
    h = PigeonHost(1, pathlib.Path(tempfile.mkdtemp()), None, llm_factory=lambda st: None)
    assert h.h_open({"url": "https://example.com"})[0] == 400
    assert h.h_open({"url": "file:///etc/passwd"})[0] == 400
    assert h.h_open({"url": "https://www.reddit.com/r/saas/"})[0] == 409  # allowed, but no browser yet
    assert h.h_open({"url": "moz-extension://abc/sidepanel.html"})[0] == 409
