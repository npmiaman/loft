"""The Session in the extension, fed by Claude through Loft: cards are what Claude wrote and approved for this profile; Send hands the card
to the profile's own agent (the same job Claude's send_lead / post_comment start: cursor and typing, caps, shared limits), Skip skips it."""
import json

import pytest
from fastapi.testclient import TestClient

import pigeon.client as lc
import pigeon.control as ctl
import pigeon.engine as le
from pigeon import control
from pigeon.desktop import make_app
from tests.conftest import FP

ORIGIN = "moz-extension://1234-abcd"


@pytest.fixture
def app(tmp_path, monkeypatch, server):
    home = tmp_path / "home"
    monkeypatch.setattr(lc, "HOME", home)
    monkeypatch.setattr(lc, "CONFIG", home / "config.json")
    monkeypatch.setattr(le, "PROFILES", home / "profiles")
    monkeypatch.setattr(ctl, "PROFILES", home / "profiles")
    monkeypatch.setattr(le, "new_fingerprint", lambda os_name="windows": dict(FP, os=os_name))
    ext = tmp_path / "built"
    ext.mkdir()
    (ext / "manifest.json").write_text(json.dumps({"name": "Pigeon", "version": "9.9.9"}))
    monkeypatch.setenv("PIGEON_EXTENSION_SRC", str(ext))
    monkeypatch.setenv("PIGEON_EXTENSION_HOME", str(tmp_path / "installed"))
    t = TestClient(make_app(), base_url="http://127.0.0.1:4410")
    t.headers["X-Pigeon"] = "1"
    t.post("/api/login", json={"server": server, "email": "a@x.io", "password": "password1", "signup": True})
    t.post("/api/teams", json={"name": "T"})
    t.post("/api/extension/install")
    token = json.loads((tmp_path / "installed" / "loft.json").read_text())["token"]
    pid = t.post("/api/profiles", json={"name": "acct"}).json()["id"]

    seen = []
    sess = control.SessionControl(pid, home=home / "profiles")
    leads = [{"username": "ann", "subreddit": "saas", "post_title": "No users yet", "post_url": "https://www.reddit.com/r/saas/comments/1/x/",
              "snippet": "I launched and nobody came", "message": "Hey Ann, saw your post...", "status": "ready"},
             {"username": "bob", "subreddit": "saas", "message": "", "status": "ready"}]  # approved but empty: never a card
    opps = [{"id": "c1", "subreddit": "startups", "title": "How to get first customers", "post_url": "https://www.reddit.com/r/startups/comments/2/y/",
             "draft": "What worked for us was...", "status": "pending", "why": "asks for advice"},
            {"id": "c2", "subreddit": "startups", "draft": "", "status": "pending"}, {"id": "c3", "draft": "done", "status": "posted"}]

    def op(b):
        seen.append(("op", b["op"], b.get("args")))
        if b["op"] == "leads_list":
            return 200, {"leads": [l for l in leads if l["status"] == b["args"].get("status")]}
        if b["op"] == "opps_list":
            return 200, {"opportunities": opps}
        if b["op"] == "campaign_show":
            return 200, {"campaign": {"day": 3, "phase": "Warm up", "left": {"upvote": 5}}, "out": "...",
                         "to_write": [{"kind": "reply", "id": "e1", "to": "zed", "subreddit": "saas", "theirs": "long text", "how": "..."}]}
        return 200, {"out": "ok"}

    def job(b):
        seen.append(("job", b["kind"], b.get("args")))
        return 200, {"ok": True, "job": b["kind"]}
    sess.route("POST", "/pigeon/op", op)
    sess.route("POST", "/pigeon/job", job)
    sess.route("POST", "/pigeon/stop", lambda b: (seen.append(("stop",)), (200, {"ok": True, "state": "stopping"}))[1])
    sess.route("GET", "/pigeon/status", lambda b: (200, {"state": "idle", "daily": {"count": 2}, "cap": 8, "username": "me_acct"}))
    sess.start()
    yield t, token, pid, seen
    sess.close()


def ext(t, token, method, path):
    return t.request(method, path, headers={"Origin": ORIGIN, "X-Pigeon-Ext": token})


def test_cards_are_what_claude_wrote_and_approved(app):
    t, token, pid, _ = app
    r = ext(t, token, "GET", f"/ext/profiles/{pid}/cards").json()
    assert [(c["id"], c["kind"], c["to"]) for c in r["cards"]] == [("dm:ann", "dm", "ann"), ("comment:c1", "comment", "")]
    dm = r["cards"][0]
    assert dm["theirs"] == "I launched and nobody came" and dm["text"].startswith("Hey Ann") and dm["sub"] == "saas"
    assert r["agent"] == {"state": "idle", "job": None, "last": None, "error": None, "dms_today": 2, "cap": 8, "username": "me_acct"}


def test_send_hands_the_card_to_the_agent_and_skip_skips_it(app):
    t, token, pid, seen = app
    assert ext(t, token, "POST", f"/ext/profiles/{pid}/cards/dm:ann/send").json()["ok"]
    assert ext(t, token, "POST", f"/ext/profiles/{pid}/cards/comment:c1/send").status_code == 200
    ext(t, token, "POST", f"/ext/profiles/{pid}/cards/dm:ann/skip")
    ext(t, token, "POST", f"/ext/profiles/{pid}/cards/comment:c1/skip")
    acts = [s for s in seen if s[0] in ("job",) or s[1] in ("lead_skip", "opp_skip")]
    assert acts == [("job", "send", {"username": "ann"}), ("job", "post", {"id": "c1"}),
                    ("op", "lead_skip", {"username": "ann"}), ("op", "opp_skip", {"id": "c1"})]


def test_a_closed_profile_unknown_cards_and_no_key_are_refused(app):
    t, token, pid, seen = app
    assert ext(t, token, "GET", f"/ext/profiles/{pid + 99}/cards").status_code == 409
    assert ext(t, token, "POST", f"/ext/profiles/{pid}/cards/like:x/send").status_code == 400
    assert t.get(f"/ext/profiles/{pid}/cards", headers={"Origin": ORIGIN}).status_code == 401
    assert ext(t, token, "GET", f"/ext/profiles/{pid}/agent").json()["cap"] == 8


def test_the_card_id_arrives_the_way_the_extension_encodes_it(app):
    t, token, pid, seen = app
    assert ext(t, token, "POST", f"/ext/profiles/{pid}/cards/dm%3Aann/send").status_code == 200
    assert ("job", "send", {"username": "ann"}) in seen


def test_signed_in_comes_from_the_profiles_own_cookie_store(app):
    import sqlite3, time
    t, token, pid, _ = app
    assert ext(t, token, "GET", f"/ext/profiles/{pid}/cards").json()["reddit"] == {"signed_in": None}  # no browser data here yet
    d = le.PROFILES / str(pid) / "data"
    d.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(d / "cookies.sqlite")
    con.execute("create table moz_cookies (host text, name text, value text, expiry integer, originAttributes text)")
    con.execute("insert into moz_cookies values ('.reddit.com', 'reddit_session', 'x', ?, '')", (int(time.time()) + 86400,))
    con.commit(); con.close()
    assert ext(t, token, "GET", f"/ext/profiles/{pid}/cards").json()["reddit"] == {"signed_in": True}


def test_start_session_runs_the_campaign_with_claude_as_the_writer_and_stop_stops_it(app):
    t, token, pid, seen = app
    r = ext(t, token, "GET", f"/ext/profiles/{pid}/campaign").json()
    assert r["campaign"]["phase"] == "Warm up" and r["to_write"] == [{"kind": "reply", "id": "e1", "to": "zed", "sub": "saas"}]
    assert r["agent"]["cap"] == 8
    assert ext(t, token, "POST", f"/ext/profiles/{pid}/campaign/start").json()["job"] == "campaign"
    i = seen.index(("job", "campaign", {}))
    assert seen[i - 1] == ("op", "settings_set", {"pairs": {"writer": "claude"}})  # the writer is Claude before the session starts
    assert ext(t, token, "POST", f"/ext/profiles/{pid}/campaign/stop").json()["state"] == "stopping" and ("stop",) in seen
    assert ext(t, token, "POST", f"/ext/profiles/{pid + 99}/campaign/start").status_code == 409
