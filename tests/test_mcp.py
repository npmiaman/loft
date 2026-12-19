"""The MCP server: its Backend against a real control channel (control.py) and a fake desktop API, and the tool list."""
import asyncio
import json

import httpx
import pytest

from pigeon import control
from pigeon.mcp import Backend, build_server

LEADS = [
    {"username": "ann", "subreddit": "saas", "fit": 90, "status": "draft", "reason": "r", "message": "hi ann"},
    {"username": "bob", "subreddit": "saas", "fit": 80, "status": "ready", "reason": "r", "message": "hi bob"},
]
OPPS = [{"id": "o1", "status": "pending", "subreddit": "saas", "title": "t", "draft": "d"},
        {"id": "o2", "status": "posted", "subreddit": "saas", "title": "t", "draft": "d"}]


ENGAGEMENTS = [{"id": "t1_c9", "kind": "comment_reply", "author": "bob", "text": "Which tool?", "status": "new",
                "context": {"chain": [{"author": "me", "mine": True, "text": "try X"}, {"author": "bob", "mine": False, "text": "Which tool?"}]}},
               {"id": "t1_c1", "kind": "comment_reply", "author": "dan", "text": "thx", "status": "answered"}]


@pytest.fixture
def session(tmp_path):
    """A live 'session': the same HTTP control channel the agent serves, with canned answers, plus a log of what Claude asked."""
    ctl = control.SessionControl(7, home=tmp_path)
    seen: list[tuple[str, dict]] = []
    state = {"state": "idle"}

    def op(b):
        seen.append(("op:" + b["op"], b["args"]))
        if b["op"] == "leads_list":
            return 200, {"leads": [l for l in LEADS if not b["args"].get("status") or l["status"] == b["args"]["status"]]}
        if b["op"] == "opps_list":
            return 200, {"opportunities": OPPS}
        if b["op"] == "engagements_list":
            return 200, {"engagements": [e for e in ENGAGEMENTS if not b["args"].get("status") or e["status"] == b["args"]["status"]]}
        return 200, {"out": "ok"}

    def job(b):
        seen.append(("job:" + b["kind"], b["args"]))
        if state["state"] != "idle":
            return 409, {"detail": "The agent is already running (run) in this session"}
        return 200, {"ok": True, "job": b["kind"]}

    ctl.route("GET", "/pigeon/status", lambda b: (200, dict(state, daily={"count": 3}, cap=8, leads={"draft": 1})))
    ctl.route("POST", "/pigeon/op", op)
    ctl.route("POST", "/pigeon/job", job)
    ctl.route("POST", "/pigeon/stop", lambda b: (200, {"ok": True, "state": "idle"}))
    ctl.start()
    yield ctl, seen, state, tmp_path
    ctl.close()


def backend(home, send=True, handler=None, governor=False):
    transport = httpx.MockTransport(handler or (lambda r: httpx.Response(200, json=[{"id": 7, "name": "acct", "os": "mac", "running": True, "secret": "x"}])))
    return Backend(base="http://app/v1", key="k", send=send, allow_governor=governor, transport=transport, home=home)


def test_profiles_hides_unlisted_fields_and_marks_live(session):
    _, _, _, home = session
    out = backend(home).profiles()
    assert out == [{"id": 7, "name": "acct", "os": "mac", "running": True, "proxy_host": None, "live": True}]


def test_profiles_show_the_proxy_host_but_never_its_credentials(session):
    _, _, _, home = session
    out = backend(home, handler=_profiles_handler("p.webshare.io:80")).profiles()
    assert out[0]["proxy_host"] == "p.webshare.io" and "proxy" not in out[0]
    assert "SECRET-PASS" not in str(out) and "siawaiso" not in str(out)


def test_api_key_sent_and_app_down_is_explained(session):
    _, _, _, home = session
    keys = []
    def h(r):
        keys.append(r.headers["x-api-key"])
        raise httpx.ConnectError("refused")
    with pytest.raises(RuntimeError, match="pigeon app --no-window"):
        backend(home, handler=h).profiles()
    assert keys == ["k"]


def test_bad_key_is_explained(session):
    _, _, _, home = session
    with pytest.raises(RuntimeError, match="pigeon apikey"):
        backend(home, handler=lambda r: httpx.Response(401, json={"detail": "bad"})).profile_stop(7)


def test_not_running_profile_says_how_to_start(session):
    _, _, _, home = session
    with pytest.raises(RuntimeError, match="not running"):
        backend(home).status(99)


def test_send_requires_an_approved_lead(session):
    _, seen, _, home = session
    b = backend(home)
    with pytest.raises(RuntimeError, match="lead_approve"):
        b.send_lead(7, "ann")  # still a draft
    with pytest.raises(RuntimeError, match="No lead"):
        b.send_lead(7, "zed")
    assert not [s for s in seen if s[0] == "job:send"]
    b.send_lead(7, "BOB")  # case-insensitive, approved
    assert ("job:send", {"username": "bob"}) in seen


def test_post_comment_only_pending(session):
    _, seen, _, home = session
    b = backend(home)
    with pytest.raises(RuntimeError, match="already posted"):
        b.post_comment(7, "o2")
    b.post_comment(7, "o1")
    assert ("job:post", {"id": "o1"}) in seen


def test_no_send_blocks_every_contacting_path(session):
    _, seen, _, home = session
    b = backend(home, send=False)
    for call in (lambda: b.send_lead(7, "bob"), lambda: b.post_comment(7, "o1"), lambda: b.run(7, "dm"), lambda: b.run(7, "full")):
        with pytest.raises(RuntimeError, match="no-send"):
            call()
    b.run(7, "find", minutes=5)
    assert seen == [("op:settings_set", {"pairs": {"writer": "claude"}}), ("job:run", {"mode": "find", "minutes": 5})]


def test_busy_agent_error_reaches_claude(session):
    _, _, state, home = session
    state["state"] = "running"
    with pytest.raises(RuntimeError, match="already running"):
        backend(home).run(7, "find")


def test_wait_returns_when_idle_and_times_out_otherwise(session, monkeypatch):
    _, _, state, home = session
    monkeypatch.setattr("pigeon.mcp.time.sleep", lambda s: None)
    b = backend(home)
    assert b.wait(7, 5)["state"] == "idle"
    state["state"] = "running"
    assert b.wait(7, 1)["state"] == "running"  # gave up, did not hang


def test_leads_filter_and_bad_mode(session):
    _, _, _, home = session
    b = backend(home)
    assert [l["username"] for l in b.leads(7, "draft")] == ["ann"]
    with pytest.raises(RuntimeError, match="mode must be"):
        b.run(7, "spam")


def test_tool_list(session):
    _, _, _, home = session
    names = lambda send: {t.name for t in asyncio.run(build_server(backend(home, send=send)).list_tools())}
    full, safe = names(True), names(False)
    assert {"profile_start", "agent_run", "agent_wait", "leads", "lead_approve", "send_lead", "post_comment"} <= full
    assert full - safe == {"send_lead", "post_comment", "reply_dm", "reply_engagement", "submit_post", "campaign_start"}


def test_tools_take_their_real_arguments(session):
    """Through the server, not just the Backend: the tool schemas must carry id/username/etc, not a generic *args."""
    _, seen, _, home = session
    srv = build_server(backend(home))
    tools = {t.name: t for t in asyncio.run(srv.list_tools())}
    assert set(tools["lead_approve"].input_schema["properties"]) == {"id", "username", "message"}
    assert tools["leads"].input_schema["required"] == ["id"]
    res = asyncio.run(srv.call_tool("leads", {"id": 7, "status": "draft"}))
    assert "ann" in str(res) and "bob" not in str(res)
    asyncio.run(srv.call_tool("lead_approve", {"id": 7, "username": "ann"}))
    assert ("op:lead_approve", {"username": "ann"}) in seen


# ---- the orchestrator: any op/job, many accounts, the extension gate ----
def test_any_state_op_runs_but_the_governor_is_off_limits(session):
    _, seen, _, home = session
    b = backend(home)
    assert "settings_set" in b.ops() and "team_publish" in b.ops()
    b.agent_op(7, "product_set", {"fields": {"name": "X"}})
    b.agent_op(7, "settings_set", {"pairs": {"min_fit": 80}})  # not a limit
    for pairs in ({"daily_dm_cap": 500}, {"active_start": 0}, {"min_gap_sec": 1}, {"warmup": False}):
        with pytest.raises(RuntimeError, match="allow-governor"):
            b.agent_op(7, "settings_set", {"pairs": pairs})
    with pytest.raises(RuntimeError, match="allow-governor"):
        b.agent_op(7, "settings_set", {"restart_warmup": True})
    with pytest.raises(RuntimeError, match="unknown op"):
        b.agent_op(7, "rm_rf")
    assert [n for n, _ in seen] == ["op:product_set", "op:settings_set"]
    backend(home, governor=True).agent_op(7, "settings_set", {"pairs": {"daily_dm_cap": 20}})  # opt-in


def test_any_job_runs_but_reddit_only_and_no_send_hold(session):
    _, seen, _, home = session
    b = backend(home)
    b.agent_job(7, "doctor")
    b.agent_job(7, "scan", {"url": "https://www.reddit.com/r/saas/comments/abc"})
    with pytest.raises(RuntimeError, match="only opens Reddit"):
        b.agent_job(7, "scan", {"url": "https://example.com/page"})
    with pytest.raises(RuntimeError, match="unknown job"):
        b.agent_job(7, "browse")
    safe = backend(home, send=False)
    for kind, args in (("send", {"username": "bob"}), ("post", {"id": "o1"}), ("submit", {"id": "i"}), ("run", {"mode": "dm"})):
        with pytest.raises(RuntimeError, match="no-send"):
            safe.agent_job(7, kind, args)
    safe.agent_job(7, "replies")
    assert [n for n, _ in seen if n.startswith("job:")] == ["job:doctor", "job:scan", "job:replies"]


def test_fleet_review_queue_and_fleet_run(session):
    _, seen, state, home = session
    b = backend(home)
    f = b.fleet()
    assert f[0]["id"] == 7 and f[0]["dms_today"] == 3 and f[0]["cap"] == 8 and f[0]["leads"] == {"draft": 1}
    q = b.review_queue()
    assert [l["username"] for l in q["draft_dms"]] == ["ann"] and q["draft_dms"][0]["profile"] == 7
    assert [o["id"] for o in q["pending_comments"]] == ["o1"]
    assert [e["id"] for e in q["unanswered_engagement"]] == ["t1_c9"]  # the answered one is not waiting
    assert q["totals"] == {"draft_dms": 1, "pending_comments": 1, "people_waiting_for_an_answer": 0, "unanswered_engagement": 1}
    res = b.fleet_run([7, 99], "find", 10)  # 99 isn't running: reported, doesn't stop 7
    assert res[0]["ok"] is True and "not running" in res[1]["error"]
    state["state"] = "running"
    assert "already running" in b.fleet_run([7])[0]["error"]


def test_extension_gate_reaches_claude(session):
    _, _, _, home = session
    calls = []
    def h(r):
        calls.append((r.method, r.url.path))
        if r.url.path.endswith("/profiles") and r.method == "POST":
            return httpx.Response(412, json={"detail": "Install the Pigeon extension first: `pigeon extension install`"})
        return httpx.Response(200, json={"installed": True, "version": "1"})
    b = backend(home, handler=h)
    with pytest.raises(RuntimeError, match="412.*Install the Pigeon extension first"):
        b.profile_create("acct")
    assert b.extension_install()["installed"] and b.extension_status()["installed"]
    assert ("POST", "/v1/extension/install") in calls and ("GET", "/v1/extension") in calls


def test_orchestrator_tools_are_exposed(session):
    _, _, _, home = session
    names = {t.name for t in asyncio.run(build_server(backend(home)).list_tools())}
    assert {"fleet", "review_queue", "fleet_run", "agent_op", "agent_ops", "agent_job", "profile_create",
            "extension_status", "extension_install"} <= names


# ---- Claude is the writer ----
def test_every_session_is_switched_to_writer_claude_once(session):
    _, seen, _, home = session
    b = backend(home)
    b.run(7, "find")
    b.agent_job(7, "doctor")
    b.agent_job(7, "scan", {"url": "https://www.reddit.com/r/x/comments/1/"})
    assert [a for n, a in seen if n == "op:settings_set"] == [{"pairs": {"writer": "claude"}}]  # once, not per job


def test_claude_can_only_answer_people_who_wrote_first(session):
    _, seen, _, home = session
    LEADS.append({"username": "cat", "subreddit": "saas", "fit": 70, "status": "replied", "reason": "r", "message": "hi",
                  "reply_text": "sure, tell me more", "thread": [{"who": "them", "text": "sure, tell me more", "at": 1}]})
    try:
        b = backend(home)
        for who, why in (("ann", "draft"), ("bob", "ready"), ("zed", "No lead")):
            with pytest.raises(RuntimeError, match=why):
                b.reply(7, who, "hello")  # a cold DM through the reply door is exactly what this must not allow
        with pytest.raises(RuntimeError, match="empty"):
            b.reply(7, "cat", "  ")
        assert not [n for n, _ in seen if n == "job:reply"]
        b.reply(7, "CAT", "Happy to. What are you using today?")
        assert ("job:reply", {"username": "cat", "text": "Happy to. What are you using today?"}) in seen
        got = next(l for l in b.leads(7, "replied") if l["username"] == "cat")
        assert got["reply_text"] == "sure, tell me more" and got["thread"][0]["who"] == "them"  # Claude can read what they said
    finally:
        LEADS.pop()


def test_comments_and_posts_claude_wrote(session):
    _, seen, _, home = session
    b = backend(home)
    b.opportunity_add(7, "https://www.reddit.com/r/saas/comments/abc/x/", "My comment", "saas", "A title")
    b.idea_add(7, "saas", "A post", "Body text")
    b.submit_post(7, "i1")
    assert ("op:opp_add", {"url": "https://www.reddit.com/r/saas/comments/abc/x/", "draft": "My comment", "subreddit": "saas", "title": "A title"}) in seen
    assert ("op:idea_add", {"subreddit": "saas", "title": "A post", "body": "Body text"}) in seen
    assert ("job:submit", {"id": "i1"}) in seen
    with pytest.raises(RuntimeError, match="only opens Reddit"):
        b.opportunity_add(7, "https://example.com/comments/x", "hi")
    safe = backend(home, send=False)
    with pytest.raises(RuntimeError, match="no-send"):
        safe.submit_post(7, "i1")
    with pytest.raises(RuntimeError, match="no-send"):
        safe.reply(7, "cat", "hi")
    safe.idea_add(7, "saas", "Drafting is fine", "b")  # writing is not sending


def test_error_messages_reach_claude_through_the_server(session):
    """The SDK hides ordinary exceptions' text from the client. Claude must see WHY ("approve it first", "app isn't running")."""
    _, _, _, home = session
    srv = build_server(backend(home))
    with pytest.raises(Exception, match="lead_approve"):
        asyncio.run(srv.call_tool("send_lead", {"id": 7, "username": "ann"}))  # a draft, not approved
    with pytest.raises(Exception, match="only opens Reddit"):
        asyncio.run(srv.call_tool("opportunity_add", {"id": 7, "url": "https://example.com/comments/x", "draft": "hi"}))
    def down(r):
        raise httpx.ConnectError("refused")
    with pytest.raises(Exception, match="pigeon app --no-window"):
        asyncio.run(build_server(backend(home, handler=down)).call_tool("profiles", {}))


def test_engagement_can_be_read_and_answered_once(session):
    _, seen, _, home = session
    b = backend(home)
    got = b.engagements(7, "new")
    assert [e["id"] for e in got] == ["t1_c9"] and got[0]["context"]["chain"][0]["mine"] is True  # the exchange, who said what
    with pytest.raises(RuntimeError, match="already answered"):
        b.reply_engagement(7, "t1_c1", "again")
    with pytest.raises(RuntimeError, match="No engagement"):
        b.reply_engagement(7, "t1_nope", "hi")
    with pytest.raises(RuntimeError, match="empty"):
        b.reply_engagement(7, "t1_c9", " ")
    b.reply_engagement(7, "t1_c9", "The one in my first comment.")
    assert ("job:reply_comment", {"id": "t1_c9", "text": "The one in my first comment."}) in seen
    b.agent_job(7, "reply_comment", {"id": "t1_c9", "text": "via agent_job too"})  # the generic door goes through the same checks
    with pytest.raises(RuntimeError, match="no-send"):
        backend(home, send=False).reply_engagement(7, "t1_c9", "hi")


def test_reading_a_conversation_is_allowed_even_in_no_send(session):
    _, seen, _, home = session
    backend(home, send=False).read_conversation(7, "cat")  # reading is not contacting anyone
    assert ("job:read_chat", {"username": "cat"}) in seen


# ---- finding is Claude's job: it queues what it found ----
def test_leads_add_queues_people_claude_found_with_their_evidence(session):
    _, seen, _, home = session
    b = backend(home)
    lead = {"username": "newguy", "post_url": "https://www.reddit.com/r/saas/comments/z/", "snippet": "no first customers after 3 weeks",
            "reason": "asks how to get users", "fit": 85, "specifics": ["3 weeks"]}
    b.leads_add(7, [lead])
    name, args = seen[-1]
    assert name == "op:leads_add" and args["leads"][0]["source"] == "claude" and args["leads"][0]["username"] == "newguy"


def test_leads_add_refuses_a_bare_username_and_non_reddit_links(session):
    _, seen, _, home = session
    b = backend(home)
    with pytest.raises(RuntimeError, match="isn't evidence"):
        b.leads_add(7, [{"username": "someone"}])
    with pytest.raises(RuntimeError, match="only opens Reddit"):
        b.leads_add(7, [{"username": "someone", "snippet": "x", "post_url": "https://example.com/p"}])
    with pytest.raises(RuntimeError, match="at least one"):
        b.leads_add(7, [])
    with pytest.raises(RuntimeError, match="At most 100"):
        b.leads_add(7, [{"username": f"u{i}x", "snippet": "x"} for i in range(101)])
    assert not [s for s in seen if s[0] == "op:leads_add"]


def test_there_is_no_server_side_finder_any_more():
    import asyncio
    from pigeon import mcp as pm
    names = {t.name for t in asyncio.run(pm.build_server(pm.Backend(base="http://app/v1", key="k")).list_tools())}
    assert "leads_add" in names and not any(n.startswith("scout") for n in names)


def test_leads_add_skips_people_we_already_have_and_ourselves(tmp_path):
    from pigeon.agent import ops
    from pigeon.agent.state import State
    st = State(tmp_path / "p.json")
    st.settings["my_username"] = "me"
    st.put_lead(dict(username="old", subreddit="x", post_url="", post_title="", snippet="", fit=1, intent="", reason="", status="sent", created_at=1.0))
    r = ops.run_state_op(ops.Ctx(st), "leads_add", {"leads": [
        {"username": "newguy", "fit": 90, "specifics": ["a"] * 12}, {"username": "old"}, {"username": "me"}, {"username": "bad name!"}]})
    assert (r["added"], r["skipped"]) == (1, 3)
    l = st.get_lead("newguy")
    assert l["status"] == "queued" and not l.get("message") and len(l["specifics"]) == 8


def _profiles_handler(server):
    """What Loft's /v1/profiles really returns: the proxy itself (with its password), not a host field."""
    px = {"server": f"http://{server}", "username": "siawaiso-715503", "password": "SECRET-PASS", "name": "resi"} if server else None
    return lambda r: httpx.Response(200, json=[{"id": 7, "name": "acct", "os": "mac", "running": True, "proxy": px}])


def test_proxy_check_connected_asks_keep_or_change(session):
    _, _, _, home = session
    out = backend(home, handler=_profiles_handler("gw.example:8000")).proxy_check(7)
    assert out["proxy_configured"] and out["verdict"] == "connected" and out["proxy_host"] == "gw.example" and out["proxy_name"] == "resi"
    assert "SECRET-PASS" not in str(out) and "715503" not in str(out)
    assert "Keep it, or change it" in out["ask_person"]
    assert "password" not in str(out).lower()


def test_proxy_check_missing_proxy_asks_and_points_to_loft(session):
    _, _, _, home = session
    out = backend(home, handler=_profiles_handler(None)).proxy_check(7)
    assert out["verdict"] == "not connected"
    assert "NOT on a proxy" in out["ask_person"] and "proxy_open_loft" in out["ask_person"]


def test_proxy_check_unknown_profile(session):
    _, _, _, home = session
    with pytest.raises(RuntimeError, match="No profile 99"):
        backend(home, handler=_profiles_handler(None)).proxy_check(99)


def test_proxy_open_loft_opens_the_local_app(session, monkeypatch):
    import webbrowser
    _, _, _, home = session
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda u: opened.append(u) or True)
    out = backend(home).proxy_open_loft(7)
    assert opened == ["http://app/#accounts"] and out["opened"] and "Profile 7" in out["note"]


def test_shared_limits_tool_reports_the_pool(session, monkeypatch):
    from pigeon import shared
    _, _, _, home = session

    class T:
        def summary(self, days=1):
            return {"limits": {"team_post_per_day": 3}, "last_24h": {"dm": 1, "comment": 2, "post": 3}}
    monkeypatch.setattr(shared, "brain", lambda *a, **k: T())
    out = backend(home).shared_limits()
    assert out["post"] == {"used": 3, "cap": 3, "left": 0} and out["dm"]["cap"] is None
