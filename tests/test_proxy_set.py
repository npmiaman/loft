"""proxy_set: a proxy pasted in the chat is tested, then saved on the profile; nothing is saved if it fails, and the username and password
are never shown back (not in the answer, not in an error)."""
import json

import httpx
import pytest

from pigeon.cli import BadInput, parse_proxy
from pigeon.mcp import Backend

SECRET = "s3cr3t-pass"


@pytest.fixture
def api(tmp_path):
    seen = {"patch": [], "test": []}
    state = {"test_ok": True, "running": None}

    def handler(r):
        body = json.loads(r.content) if r.content else None
        if r.method == "GET" and r.url.path == "/v1/profiles":
            return httpx.Response(200, json=[{"id": 2, "name": "Pigeon test", "os": "mac", "running": state["running"]}])
        if r.url.path == "/v1/proxy/test":
            seen["test"].append(body)
            return httpx.Response(200, json={"ok": True, "ip": "203.0.113.7", "ms": 240, "stable": True} if state["test_ok"]
                                  else {"ok": False, "error": "The proxy rejected the username or password."})
        if r.method == "PATCH":
            seen["patch"].append(body)
            return httpx.Response(200, json={"id": 2})
        return httpx.Response(404, json={"detail": "?"})
    b = Backend(base="http://127.0.0.1:4410/v1", key="k", transport=httpx.MockTransport(handler), home=tmp_path)
    return b, seen, state


def test_a_working_proxy_is_saved_and_only_its_host_comes_back(api):
    b, seen, _ = api
    out = b.proxy_set(2, f"http://user7:{SECRET}@gw.proxy.example:8000", "resi-1")
    assert out["proxy_host"] == "gw.proxy.example" and out["exit_ip"] == "203.0.113.7"
    assert seen["patch"] == [{"proxy": f"http://user7:{SECRET}@gw.proxy.example:8000", "proxy_name": "resi-1"}]
    assert SECRET not in json.dumps(out) and "user7" not in json.dumps(out)


def test_a_proxy_that_fails_its_test_is_not_saved(api):
    b, seen, state = api
    state["test_ok"] = False
    with pytest.raises(RuntimeError, match="didn't work, so I didn't save it: The proxy rejected the username or password") as e:
        b.proxy_set(2, f"http://user7:{SECRET}@gw.proxy.example:8000")
    assert seen["patch"] == [] and SECRET not in str(e.value)


def test_the_providers_host_port_user_pass_form_works(api):
    b, seen, _ = api
    out = b.proxy_set(2, f"gw.proxy.example:8000:user7:{SECRET}")
    assert out["proxy_host"] == "gw.proxy.example" and len(seen["patch"]) == 1
    assert parse_proxy(f"gw.proxy.example:8000:user7:{SECRET}") == {"server": "http://gw.proxy.example:8000", "username": "user7", "password": SECRET}


def test_a_bad_value_is_refused_without_repeating_it(api):
    b, seen, _ = api
    with pytest.raises(RuntimeError) as e:
        b.proxy_set(2, f"not a proxy {SECRET}")
    assert "isn't in a form I can read" in str(e.value) and SECRET not in str(e.value) and seen["patch"] == [] and seen["test"] == []
    with pytest.raises(BadInput) as e2:
        parse_proxy(f"http://user:{SECRET}@hostwithoutport")
    assert SECRET not in str(e2.value)


def test_removing_and_an_open_profile(api):
    b, seen, state = api
    out = b.proxy_set(2, "")
    assert seen["patch"] == [{"proxy": ""}] and "own IP" in out["note"] and seen["test"] == []
    state["running"] = {"by": "Aman"}
    out = b.proxy_set(2, "socks5://gw.proxy.example:1080")
    assert "is open: restart it (profile_stop(2), then profile_start(2))" in out["note"]


def test_an_unknown_profile(api):
    b, _, _ = api
    with pytest.raises(RuntimeError, match="No profile 9"):
        b.proxy_set(9, "http://h:1")


def test_the_loft_api_tests_proxies_for_claude_too(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import pigeon.client as lc
    import pigeon.engine as le
    from pigeon.desktop import make_app
    monkeypatch.setattr(lc, "HOME", tmp_path / "home")
    monkeypatch.setattr(lc, "CONFIG", tmp_path / "home" / "config.json")
    monkeypatch.setattr(le, "check_proxy", lambda p, timeout=15, samples=3: {"ok": True, "ip": "203.0.113.9", "ms": 99, "stable": True})
    t = TestClient(make_app(), base_url="http://127.0.0.1:4410")
    key = t.get("/api/apikey", headers={"X-Pigeon": "1"}).json()["key"]
    r = t.post("/v1/proxy/test", json={"proxy": f"h.example:8000:u:{SECRET}"}, headers={"X-API-Key": key})
    assert r.json() == {"ok": True, "ip": "203.0.113.9", "ms": 99, "stable": True}
    assert t.post("/v1/proxy/test", json={"proxy": "x"}).status_code == 401
