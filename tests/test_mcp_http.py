"""`pigeon mcp --http`: the MCP server over HTTPS for a Loft that runs on a server. The token is what stands between the internet and your Reddit
accounts, so most of this is about what is refused."""
import asyncio
import json

import pytest
from starlette.testclient import TestClient

from pigeon import mcp as pm, mcp_http as mh, mcp_server as ms

TOKEN = "t" * 43
H = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


@pytest.fixture
def client():
    srv = pm.build_server(pm.Backend(base="http://127.0.0.1:4410/v1", key="k"))  # a private server: the global one is shared across tests
    with TestClient(mh.build_app(TOKEN, server=srv), base_url="http://127.0.0.1:4430") as c:
        yield c


def post(c, body, token=TOKEN, **extra):
    h = dict(H, **extra)
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    return c.post("/mcp", content=json.dumps(body), headers=h)


# ---- the token ----
def test_no_token_or_a_wrong_one_gets_nothing(client):
    assert post(client, INIT, token=None).status_code == 401
    assert post(client, INIT, token="x" * 43).status_code == 401
    assert post(client, INIT, token=TOKEN[:-1]).status_code == 401
    assert client.post("/mcp", content=json.dumps(INIT), headers=dict(H, Authorization="Basic " + TOKEN)).status_code == 401
    r = post(client, INIT, token=None)
    assert r.headers["www-authenticate"] == "Bearer" and r.json() == {"error": "unauthorized"} and TOKEN not in r.text


def test_the_right_token_talks_to_the_server_and_sees_every_tool(client):
    r = post(client, INIT)
    assert r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "pigeon"
    r = post(client, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert {"playbooks", "profiles", "proxy_check", "shared_limits", "leads_add", "send_lead"} <= names


def test_a_tool_call_runs_over_http(client):
    r = post(client, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "playbooks", "arguments": {}}})
    assert r.status_code == 200 and "find_leads" in r.text


def test_health_is_open_and_says_nothing_else(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert client.post("/health", content="{}", headers=H).status_code == 401  # only GET is open
    assert client.get("/nope").status_code == 401  # unknown paths don't even reveal they're unknown


def test_other_host_names_are_refused_even_with_the_token(client):
    r = post(client, INIT, **{"Host": "evil.example"})
    assert r.status_code in (400, 421), r.text  # DNS rebinding


def test_the_public_domain_is_accepted_when_configured():
    srv = pm.build_server(pm.Backend(base="http://127.0.0.1:4410/v1", key="k"))
    app = mh.build_app(TOKEN, public_hosts=["mcp.example.com"], server=srv)
    with TestClient(app, base_url="https://mcp.example.com") as c:
        assert post(c, INIT).status_code == 200
        assert post(c, INIT, **{"Host": "other.example.com"}).status_code in (400, 421)


def test_a_browser_page_from_another_site_cannot_call_it(client):
    r = post(client, INIT, Origin="https://evil.example")
    assert r.status_code in (400, 403, 421)


# ---- starting it ----
def test_it_wont_start_without_a_strong_token(monkeypatch):
    monkeypatch.delenv(mh.TOKEN_ENV, raising=False)
    monkeypatch.delenv(mh.TOKEN_FILE_ENV, raising=False)
    with pytest.raises(SystemExit, match="needs a token"):
        mh.serve()
    monkeypatch.setenv(mh.TOKEN_ENV, "short")
    with pytest.raises(SystemExit, match="too short"):
        mh.serve()


def test_the_token_can_come_from_a_file_but_never_the_command_line(tmp_path, monkeypatch):
    f = tmp_path / "tok"
    f.write_text(TOKEN + "\n")
    monkeypatch.delenv(mh.TOKEN_ENV, raising=False)
    monkeypatch.setenv(mh.TOKEN_FILE_ENV, str(f))
    assert mh.load_token() == TOKEN
    monkeypatch.setenv(mh.TOKEN_FILE_ENV, str(tmp_path / "missing"))
    with pytest.raises(SystemExit, match="Can't read"):
        mh.load_token()
    from pigeon.cli import build_parser
    mcp_parser = build_parser()._subparsers._group_actions[0].choices["mcp"]
    flags = [o for act in mcp_parser._actions for o in act.option_strings]
    assert "--http" in flags and not [f for f in flags if "token" in f], flags  # a token on the command line would show in `ps`


def test_it_wont_listen_on_a_public_address_without_tls_in_front(monkeypatch):
    monkeypatch.setenv(mh.TOKEN_ENV, TOKEN)
    with pytest.raises(SystemExit, match="without TLS"):
        mh.serve(host="0.0.0.0")


def test_serving_sets_hosted_mode_and_requires_a_proxy_by_default(monkeypatch):
    import uvicorn
    seen = {}
    monkeypatch.setenv(mh.TOKEN_ENV, TOKEN)
    monkeypatch.delenv("PIGEON_HOSTED", raising=False)
    monkeypatch.setattr(ms, "configure", lambda **k: seen.setdefault("cfg", k))
    monkeypatch.setattr(uvicorn, "run", lambda app, **k: seen.update(app=app, run=k))
    mh.serve(host="127.0.0.1", port=4999)
    assert seen["cfg"] == {"send": True, "allow_governor": False, "require_proxy": True}
    assert isinstance(seen["app"], mh.BearerAuth) and seen["run"]["host"] == "127.0.0.1" and seen["run"]["port"] == 4999
    import os
    assert os.environ["PIGEON_HOSTED"] == "1"
    os.environ.pop("PIGEON_HOSTED", None)


def test_cli_flags_map_to_serve(monkeypatch):
    from pigeon import cli
    calls = []
    monkeypatch.setattr(mh, "serve", lambda *a, **k: calls.append((a, k)))
    cli.main(["mcp", "--http", "--public-host", "mcp.example.com"])
    cli.main(["mcp", "--http", "--allow-direct-ip", "--no-send", "--port", "4431"])
    (a1, k1), (a2, k2) = calls
    assert a1 == ("127.0.0.1", 4430) and k1["require_proxy"] is True and k1["send"] is True and k1["public_hosts"] == ["mcp.example.com"]
    assert a2 == ("127.0.0.1", 4431) and k2["require_proxy"] is False and k2["send"] is False


def test_new_tokens_are_long_and_different():
    a, b = mh.new_token(), mh.new_token()
    assert a != b and len(a) >= mh.MIN_TOKEN


# ---- on a server the direct tools must not use the datacenter IP either ----
@pytest.fixture
def bare_profile(tmp_path):
    root = tmp_path / "prof"
    (root / "browser_data").mkdir(parents=True)
    (root / "profile_meta.json").write_text(json.dumps({"os": "windows", "fingerprint": {"browser": "Firefox"}}))  # no proxy
    return root


def test_direct_tools_refuse_a_profile_without_a_proxy_when_one_is_required(bare_profile, monkeypatch):
    monkeypatch.setattr(ms, "REQUIRE_PROXY", True)
    monkeypatch.setattr(ms, "prepare_launch", lambda *a, **k: pytest.fail("must not launch a browser without a proxy"))
    for tool, args in (("browse_reddit_feed", {"subreddit": "saas", "profile_dir": str(bare_profile)}),
                       ("read_reddit_thread", {"url": "https://www.reddit.com/r/saas/comments/1/x/", "profile_dir": str(bare_profile)})):
        res = json.loads(asyncio.run(ms.server.call_tool(tool, args)).content[0].text)
        assert not res["ok"] and "--require-proxy" in res["error"], (tool, res)
    assert ms._proxy_gate({"proxy": {"server": "http://1.2.3.4:80"}}) is None
    monkeypatch.setattr(ms, "REQUIRE_PROXY", False)
    assert ms._proxy_gate({}) is None


# ---- adding a proxy when Loft is on the server ----
def test_proxy_open_loft_explains_the_ssh_tunnel_on_a_server(monkeypatch):
    import webbrowser
    monkeypatch.setenv("PIGEON_HOSTED", "1")
    monkeypatch.setattr(webbrowser, "open", lambda u: pytest.fail("a browser opened on the server would be seen by nobody"))
    out = pm.Backend(base="http://127.0.0.1:4410/v1", key="k").proxy_open_loft(7)
    assert out["opened"] is False and out["hosted"] is True
    assert "ssh -L 4410:127.0.0.1:4410" in out["note"] and "http://127.0.0.1:4410/#accounts" in out["note"] and "Profile 7" in out["note"]


# ---- a client may make its own session read-only (the VS Code panel's Drafts and Plan modes), never the reverse ----
def call_tool(c, name, args, **extra):
    r = post(c, {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": name, "arguments": args}}, **extra)
    assert r.status_code == 200, r.text
    return r.json()["result"]


def test_a_read_only_session_cannot_send_but_a_normal_one_isnt_affected(client):
    ro = call_tool(client, "agent_run", {"id": 7, "mode": "dm"}, **{"X-Pigeon-No-Send": "1"})
    assert ro["isError"] and "Sending is off here" in json.dumps(ro)
    rw = call_tool(client, "agent_run", {"id": 7, "mode": "dm"})
    assert "Sending is off here" not in json.dumps(rw)  # it got further: past the send check, to "profile 7 isn't running"
    assert call_tool(client, "agent_run", {"id": 7, "mode": "dm"}, **{"X-Pigeon-No-Send": "0"}) is not None
    assert "Sending is off here" not in json.dumps(call_tool(client, "agent_run", {"id": 7, "mode": "dm"}, **{"X-Pigeon-No-Send": "0"}))


def test_read_only_applies_to_the_direct_tools_too_and_only_for_that_request():
    from pigeon.mcp import REQUEST_NO_SEND
    ms.SEND_ENABLED = True
    assert ms._sending() is True
    tok = REQUEST_NO_SEND.set(True)
    try:
        assert ms._sending() is False
    finally:
        REQUEST_NO_SEND.reset(tok)
    assert ms._sending() is True
    with TestClient(mh.build_app(TOKEN, server=ms.server), base_url="http://127.0.0.1:4430") as c:
        r = call_tool(c, "send_reddit_dm", {"recipient": "someone", "message": "hi", "dry_run": False}, **{"X-Pigeon-No-Send": "1"})
        assert "no-send" in json.dumps(r)
    assert ms._sending() is True  # the request's setting didn't leak into the next one


def test_the_header_cannot_turn_sending_on_for_a_server_started_with_no_send(client):
    srv = pm.build_server(pm.Backend(base="http://127.0.0.1:4410/v1", key="k", send=False))
    with TestClient(mh.build_app(TOKEN, server=srv), base_url="http://127.0.0.1:4430") as c:
        for v in ("0", "false", ""):
            r = call_tool(c, "agent_run", {"id": 7, "mode": "dm"}, **{"X-Pigeon-No-Send": v})
            assert "Sending is off here" in json.dumps(r), v
