"""Product analytics (docs/ANALYTICS.md): off without a key, honours opt-out, scrubs every forbidden property, batches to PostHog over a
direct connection (never a proxy, even one set in the environment), and can never break a request."""
import http.server
import json
import threading

import pytest
from fastapi.testclient import TestClient

import pigeon.client as lc
from pigeon import analytics as an
from tests.test_network_boundary import RecordingProxy, env_proxy  # noqa: F401


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    """Every test starts with analytics state cleared, no key, no opt-out, and a throwaway home and config."""
    for k in ("POSTHOG_KEY", "POSTHOG_HOST", "PIGEON_TELEMETRY", "PIGEON_TELEMETRY_TEST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("POSTHOG_KEY", "")  # an empty key is off; unset would fall back to the built-in project key
    monkeypatch.setattr(lc, "HOME", tmp_path / "home")
    monkeypatch.setattr(lc, "CONFIG", tmp_path / "home" / "config.json")
    an._reset_for_tests()
    yield
    an._reset_for_tests()


def on(monkeypatch, host=None):
    monkeypatch.setenv("POSTHOG_KEY", "phc_test")
    if host:
        monkeypatch.setenv("POSTHOG_HOST", host)


def events(name=None):
    return [e for e in an.captured if name is None or e["event"] == name]


class FakePostHog:
    """A local stand-in for PostHog's /batch/ endpoint that keeps every body it receives."""

    def __init__(self):
        outer = self
        self.bodies: list[dict] = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.bodies.append({"path": self.path, "json": json.loads(self.rfile.read(n) or b"{}")})
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


# ---------------------------------------------------------------- switches
def test_off_without_a_key_makes_no_network_call(monkeypatch):
    calls = []
    monkeypatch.setattr("pigeon.netguard.direct_client", lambda **kw: calls.append(kw))
    an.use_network()
    assert an.enabled() is False
    an.track("profile_created", tag_count=2)
    with an.timed("x"):
        pass
    an.capture_exception(ValueError("boom"))
    an.identify(1, "https://srv.example", {"email": "a@x.io"})
    an.flush(1.0)
    assert calls == [] and len(an._queue) == 0
    assert an.config_for_client()["enabled"] is False and an.config_for_client()["key"] is None


def test_opt_out_by_env_and_by_config(monkeypatch):
    on(monkeypatch)
    assert an.enabled()
    monkeypatch.setenv("PIGEON_TELEMETRY", "0")
    assert not an.enabled()
    monkeypatch.delenv("PIGEON_TELEMETRY")
    an.opt(False)
    assert json.loads(lc.CONFIG.read_text())["telemetry"] is False
    assert not an.enabled()
    an.track("anything")
    assert events() == []
    an.opt(True)
    assert an.enabled()
    an.track("anything")
    assert [e["event"] for e in events()] == ["anything"]


# ---------------------------------------------------------------- scrubber
def test_scrubber_drops_every_forbidden_key_family():
    forbidden = ["password", "passphrase", "client_secret", "token", "access_token", "cookie", "cookies", "proxy_url", "proxy",
                 "api_key", "apikey", "team_key", "auth", "authorization", "fingerprint", "invite", "invite_code", "text", "comment_text",
                 "body", "content", "message", "dm_message", "prompt", "system_prompt", "draft", "html", "username", "email_body"]
    allowed = {"message_len": 12, "prompt_token_count": 30, "has_proxy": True, "is_dm": False, "duration_ms": 5, "tag_count": 3,
               "proxy_scheme": "socks5", "subreddit_count": 4, "op": "lead_approve"}
    out = an.scrub({**{k: "x" for k in forbidden}, **allowed})
    assert out == allowed
    nested = an.scrub({"$set": {"email": "a@x.io", "password": "pw", "name": "A"}, "values": {"daily_dm_cap": 5, "token": "t"}})
    assert nested == {"$set": {"email": "a@x.io", "name": "A"}, "values": {"daily_dm_cap": 5}}


def test_scrubber_strips_url_userinfo_and_query_and_truncates():
    out = an.scrub({"url": "https://user:pw@reddit.com:8443/r/x?token=abc#frag", "where": "see http://u:p@h.io/a?b=1 now",
                    "long": "y" * 500, "list": ["https://a:b@c.io/p?q=1"], "n": 3, "none": None})
    assert out["url"] == "https://reddit.com:8443/r/x"
    assert out["where"] == "see http://h.io/a now"
    assert out["long"] == "y" * 200
    assert out["list"] == ["https://c.io/p"] and out["n"] == 3 and out["none"] is None
    err = an.scrub({"error_message": "login failed for bob@corp.io at https://x:y@srv.io/a?k=1"})
    assert err["error_message"] == "login failed for <email> at https://srv.io/a"


def test_hash_id_is_salted_and_stable():
    import hashlib
    a, b = an.hash_id("SomeUser"), an.hash_id("u/someuser")
    assert a == b and len(a) == 16
    assert a != hashlib.sha256(b"someuser").hexdigest()[:16]
    assert an.hash_id("other") != a


# ---------------------------------------------------------------- capture API
def test_track_stamps_super_properties_and_identity(monkeypatch):
    on(monkeypatch)
    an.set_surface("cli")
    an.track("cli_command", command="ls", password="nope")
    e = events("cli_command")[0]
    p = e["properties"]
    assert p["surface"] == "cli" and p["command"] == "ls" and "password" not in p
    assert p["install_id"] == an.install_id() == e["distinct_id"]
    for k in ("app_version", "os", "os_version", "python_version", "env"):
        assert k in p
    an.identify(7, "https://pigeon.example.com", {"email": "a@x.io", "name": "A", "token": "secret"})
    ident = events("$identify")[0]
    assert ident["distinct_id"] == f"u:7@{an.host_hash('https://pigeon.example.com')}"
    assert ident["properties"]["$anon_distinct_id"] == an.install_id()
    assert ident["properties"]["$set"]["email"] == "a@x.io" and "token" not in ident["properties"]["$set"]
    an.group(3, "https://pigeon.example.com", {"name": "T", "member_count": 2})
    an.track("after")
    after = events("after")[0]
    assert after["distinct_id"].startswith("u:7@")
    assert after["properties"]["$groups"] == {"team": f"team:3@{an.host_hash('https://pigeon.example.com')}"}
    assert after["properties"]["team_id"] == 3
    an.reset()
    an.track("signed_out")
    assert events("signed_out")[0]["distinct_id"] == an.install_id()


def test_timed_context_manager_and_decorator(monkeypatch):
    on(monkeypatch)
    with an.timed("job_done", kind="scan") as t:
        t.set(added_count=4)
    with pytest.raises(KeyError):
        with an.timed("job_done", kind="send"):
            raise KeyError("x")

    @an.timed("decorated")
    def f(x):
        return x * 2
    assert f(2) == 4
    ok, bad = events("job_done")
    assert ok["properties"]["ok"] is True and ok["properties"]["added_count"] == 4 and ok["properties"]["duration_ms"] >= 0
    assert bad["properties"]["ok"] is False and bad["properties"]["error_kind"] == "KeyError"
    assert events("decorated")[0]["properties"]["ok"] is True


def test_capture_exception_sends_class_and_cleaned_message_only(monkeypatch):
    on(monkeypatch)
    try:
        raise RuntimeError("could not reach https://u:p@proxy.example:8080/x?y=1 for me@x.io")
    except RuntimeError as e:
        an.capture_exception(e, phase="launch")
    p = events("$exception")[0]["properties"]
    assert p["error_kind"] == "RuntimeError" and p["phase"] == "launch"
    assert p["error_message"] == "could not reach https://proxy.example:8080/x for <email>"
    assert p["$exception_list"][0]["stacktrace"]["frames"][0]["filename"] == "test_analytics.py"


def test_track_never_raises(monkeypatch):
    on(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("analytics bug")
    monkeypatch.setattr(an, "_enqueue", boom)
    an.track("x", a=1)
    an.capture_exception(ValueError("v"))
    an.identify(1, "h", {})
    an.group(1, "h", {})
    with an.timed("y"):
        pass
    monkeypatch.setattr(an, "scrub", boom)
    an.track("x")
    an.set_super(a=1)


# ---------------------------------------------------------------- transport
def test_batches_go_straight_to_posthog_even_with_a_proxy_in_the_environment(monkeypatch, env_proxy):  # noqa: F811
    ph = FakePostHog()
    on(monkeypatch, ph.url)
    an.use_network()
    for i in range(120):
        an.track("evt", i=i, password="never")
    an.flush(10.0)
    assert env_proxy.hits == [], f"analytics reached the proxy: {env_proxy.hits}"
    assert [b["path"] for b in ph.bodies] == ["/batch/"] * 3  # 50 + 50 + 20
    sent = [e for b in ph.bodies for e in b["json"]["batch"]]
    assert all(b["json"]["api_key"] == "phc_test" for b in ph.bodies)
    assert len(sent) == 120 and sorted(e["properties"]["i"] for e in sent) == list(range(120))
    assert all("password" not in e["properties"] and e["distinct_id"] for e in sent)


def test_queue_is_bounded(monkeypatch):
    on(monkeypatch, "http://127.0.0.1:9")
    an.use_network()
    monkeypatch.setattr(an, "_ensure_worker", lambda: None)  # nothing drains it here
    monkeypatch.setattr(an, "MAX_QUEUE", 25)
    for i in range(40):
        an.track("evt")
    assert len(an._queue) == 25


# ---------------------------------------------------------------- desktop endpoints + middleware
@pytest.fixture
def desk(monkeypatch):
    from pigeon.desktop import make_app
    t = TestClient(make_app(), base_url="http://127.0.0.1")
    t.headers["X-Pigeon"] = "1"
    return t


def test_telemetry_config_endpoint(monkeypatch, desk):
    cfg = desk.get("/api/telemetry/config").json()
    assert cfg["enabled"] is False and cfg["key"] is None
    on(monkeypatch, "https://eu.i.posthog.com")
    cfg = desk.get("/api/telemetry/config").json()
    assert cfg["enabled"] is True and cfg["key"] == "phc_test" and cfg["host"] == "https://eu.i.posthog.com"
    assert cfg["distinct_id"] == cfg["install_id"] == an.install_id()
    assert cfg["notice_seen"] is False and cfg["replay"] is False  # no session replay before the first-run notice
    assert cfg["super"]["surface"] == "desktop_api" and cfg["groups"] == {}
    assert TestClient(desk.app, base_url="http://127.0.0.1").get("/api/telemetry/config").status_code == 403  # X-Pigeon still required


def test_telemetry_ingest_rescrubs_and_stamps_identity(monkeypatch, desk):
    on(monkeypatch)
    body = {"events": [
        {"event": "panel_opened", "properties": {"surface": "extension_panel", "tab": "leads", "draft": "hello there", "cookie": "c",
                                                  "distinct_id": "someone-else", "page_url": "https://a:b@x.io/p?q=1"},
         "timestamp": "2026-12-12T10:00:00Z"},
        {"event": "bad ts", "properties": {}, "timestamp": "not a time"},
        {"properties": {"no": "event name"}},
        "junk",
    ]}
    r = desk.post("/api/telemetry", json=body)
    assert r.json() == {"ok": True, "accepted": 2}
    got = {e["event"]: e for e in events() if e["event"] in ("panel_opened", "bad ts")}
    p = got["panel_opened"]["properties"]
    assert p["surface"] == "extension_panel" and p["tab"] == "leads" and p["page_url"] == "https://x.io/p"
    assert "draft" not in p and "cookie" not in p
    assert got["panel_opened"]["distinct_id"] == an.install_id() and got["panel_opened"]["timestamp"] == "2026-12-12T10:00:00Z"
    assert got["bad ts"]["timestamp"] != "not a time"
    assert desk.post("/api/telemetry", json={"events": [{"event": "e"}] * 201}).status_code == 413
    assert desk.post("/api/telemetry", json={"events": "nope"}).status_code == 400


def test_telemetry_ingest_is_a_no_op_when_off(desk):
    assert desk.post("/api/telemetry", json={"events": [{"event": "e"}]}).json() == {"ok": True, "accepted": 0}
    assert events() == []


def test_telemetry_opt_endpoint(monkeypatch, desk):
    on(monkeypatch)
    assert desk.post("/api/telemetry/opt", json={"enabled": False}).json() == {"ok": True, "enabled": False}
    assert json.loads(lc.CONFIG.read_text())["telemetry"] is False
    assert desk.get("/api/telemetry/config").json()["enabled"] is False
    assert desk.post("/api/telemetry/opt", json={"enabled": True}).json() == {"ok": True, "enabled": True}
    assert [e["event"] for e in events() if e["event"].startswith("telemetry_")] == ["telemetry_opted_out", "telemetry_opted_in"]


def test_api_request_middleware_sends_the_route_template(monkeypatch, desk):
    on(monkeypatch)
    assert desk.get("/api/profiles/12345/shares").status_code == 401  # not signed in
    desk.get("/api/telemetry/config")  # the telemetry endpoints themselves are not counted
    reqs = events("api_request")
    assert len(reqs) == 1
    p = reqs[0]["properties"]
    assert p["route"] == "/api/profiles/{pid}/shares" and "12345" not in json.dumps(p)
    assert p["method"] == "GET" and p["status"] == 401 and p["ok"] is False and p["api"] == "ui" and p["duration_ms"] >= 0


def test_polled_routes_are_folded(monkeypatch, desk):
    on(monkeypatch)
    for _ in range(5):
        desk.get("/api/state")
    reqs = [e for e in events("api_request") if e["properties"]["route"] == "/api/state"]
    assert len(reqs) == 1 and reqs[0]["properties"]["poll_count"] == 1


def test_a_broken_analytics_never_breaks_a_request(monkeypatch, desk):
    on(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("analytics bug")
    monkeypatch.setattr(an, "_enqueue", boom)
    monkeypatch.setattr(an, "scrub", boom)
    assert desk.get("/api/state").status_code == 200
    assert desk.get("/api/profiles/1/shares").status_code == 401
    assert desk.post("/api/telemetry", json={"events": [{"event": "e"}]}).status_code == 200


# ---------------------------------------------------------------- other surfaces
def test_cli_command_event_has_flag_names_never_values(monkeypatch, capsys):
    on(monkeypatch)
    from pigeon import cli
    monkeypatch.setattr("sys.argv", ["pigeon", "extension", "status", "--secret-ish=hunter2"])
    monkeypatch.setattr(cli, "main", lambda argv=None: cli._CLI.update(command="extension", subcommand="status"))
    cli.entry()
    p = events("cli_command")[0]["properties"]
    assert p["command"] == "extension" and p["subcommand"] == "status" and p["flags"] == ["--secret-ish"]
    assert p["ok"] is True and p["exit_code"] == 0 and "hunter2" not in json.dumps(p)


def test_mcp_tool_calls_are_counted(monkeypatch):
    on(monkeypatch)
    from pigeon.mcp import tracked_tool

    @tracked_tool
    def profiles_start(ids: list[int], headless: bool = False) -> dict:
        return {"ok": True}

    @tracked_tool
    def send_reddit_dm(recipient: str, message: str, dry_run: bool = True) -> dict:
        return {"ok": False, "code": "no_send"}

    profiles_start(ids=[1, 2, 3])
    send_reddit_dm(recipient="someone", message="hi there", dry_run=True)
    a, b = events("mcp_tool_called")
    assert a["properties"]["tool"] == "profiles_start" and a["properties"]["profile_count"] == 3 and a["properties"]["ok"] is True
    assert b["properties"]["ok"] is False and b["properties"]["error_kind"] == "no_send" and b["properties"]["dry_run"] is True
    assert "someone" not in json.dumps(b) and "hi there" not in json.dumps(b)
    assert b["properties"]["arg_names"] == ["dry_run", "message", "recipient"]


def test_viewer_telemetry_config_has_replay_off(monkeypatch):
    on(monkeypatch)
    from pigeon.runner import create_runner
    app = create_runner("k")
    t = TestClient(app)
    assert t.get("/v/nope/telemetry", params={"t": "x"}).status_code == 404  # needs the session's view token

    class S:
        view_token, pid, analytics = "tok", 4, {"distinct_id": "u:1@abc", "$groups": {"team": "team:2@abc"}}
    app.state.sessions["sid"] = S()
    cfg = t.get("/v/sid/telemetry", params={"t": "tok"}).json()
    assert cfg["enabled"] is True and cfg["replay"] is False and cfg["distinct_id"] == "u:1@abc"
    assert cfg["groups"] == {"team": "team:2@abc"} and cfg["super"]["surface"] == "viewer"


def test_pages_load_posthog_only_from_the_telemetry_config():
    from pathlib import Path
    import pigeon
    root = Path(pigeon.__file__).parent
    ui, viewer = (root / "ui.html").read_text(encoding="utf-8"), (root / "viewer.html").read_text(encoding="utf-8")
    assert "/api/telemetry/config" in ui and "maskAllInputs: true" in ui and 'surface: "legacy_ui"' in ui
    assert "/telemetry?t=" in viewer and "disable_session_recording: true" in viewer and 'surface: "viewer"' in viewer
    assert "-assets.i.posthog.com" in ui and "-assets.i.posthog.com" in viewer


def test_the_built_in_project_key_is_used_when_posthog_key_is_unset(monkeypatch):
    monkeypatch.delenv("POSTHOG_KEY", raising=False)
    assert an._key() == an.DEFAULT_KEY and an.DEFAULT_KEY.startswith("phc_")
    monkeypatch.setenv("POSTHOG_KEY", "  ")
    assert an._key() is None


def test_ingest_proxy_forwards_to_posthog_only_when_on(monkeypatch, desk):
    # Off: nothing leaves the machine.
    r = TestClient(desk.app, base_url="http://127.0.0.1").post("/ingest/e/", content=b"{}")
    assert r.status_code == 204
    # On: posthog-js calls go to the configured host, with the body and query intact, and need no X-Pigeon header.
    fake = FakePostHog()
    on(monkeypatch, fake.url)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # an env proxy must not be used
    r = TestClient(desk.app, base_url="http://127.0.0.1").post("/ingest/e/?ver=1", json={"event": "$pageview"})
    assert r.status_code == 200
    assert fake.bodies == [{"path": "/e/?ver=1", "json": {"event": "$pageview"}}]


def test_session_replay_starts_only_after_the_first_run_notice(monkeypatch, desk):
    on(monkeypatch)
    assert desk.get("/api/telemetry/config").json()["replay"] is False
    assert desk.post("/api/telemetry/notice").json() == {"ok": True}
    assert json.loads(lc.CONFIG.read_text())["telemetry_notice"] is True
    cfg = desk.get("/api/telemetry/config").json()
    assert cfg["notice_seen"] is True and cfg["replay"] is True
    assert "telemetry_notice_acknowledged" in [e["event"] for e in events()]
