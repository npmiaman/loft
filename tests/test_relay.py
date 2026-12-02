"""Tests for Option B outbound WebSocket relay (`pigeon.relay`) and strict unique residential IP enforcement."""
import hashlib
import json
import threading

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from pigeon import control, desktop, engine, mcp as pm, mcp_http as mh
from pigeon.agent.attach import PigeonHost
from pigeon.relay import RelayHub, _forward_local, _to_ws_url
from pigeon.session import interactive

TOKEN = "r" * 43


def test_to_ws_url_normalizes_https_and_mcp_suffix():
    assert _to_ws_url("https://mcp.trypigeon.in") == "wss://mcp.trypigeon.in/ws/node"
    assert _to_ws_url("https://mcp.trypigeon.in/mcp") == "wss://mcp.trypigeon.in/ws/node"
    assert _to_ws_url("http://127.0.0.1:4430/") == "ws://127.0.0.1:4430/ws/node"
    assert _to_ws_url("wss://mcp.trypigeon.in/ws/node") == "wss://mcp.trypigeon.in/ws/node"


def test_websocket_auth_and_host_allowlist():
    hub = RelayHub()
    srv = pm.build_server(pm.Backend(base="http://127.0.0.1:4410/v1", key="k"))
    app = mh.build_app(TOKEN, public_hosts=["mcp.example.com"], server=srv, relay=hub)
    with TestClient(app, base_url="https://mcp.example.com") as c:
        assert c.get("/node").status_code == 401
        assert c.get("/node", headers={"Authorization": f"Bearer {TOKEN}"}).json() == {"connected": False}

        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/node", headers={"Host": "mcp.example.com"}):
                pass

        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/node", headers={"Authorization": "Bearer wrong", "Host": "mcp.example.com"}):
                pass

        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/node", headers={"Authorization": f"Bearer {TOKEN}", "Host": "evil.example"}):
                pass

        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/other", headers={"Authorization": f"Bearer {TOKEN}", "Host": "mcp.example.com"}):
                pass


def test_relay_roundtrip_drives_backend_through_websocket():
    hub = RelayHub()
    srv = pm.build_server(pm.Backend(base="http://127.0.0.1:4410/v1", key="k", relay=hub))
    app = mh.build_app(TOKEN, public_hosts=["mcp.example.com"], server=srv, relay=hub)

    seen_local = []

    def local_handler(r: httpx.Request):
        body = json.loads(r.content.decode()) if r.content else None
        seen_local.append((r.method, r.url.path, r.headers.get("x-api-key"), body))
        if r.url.path == "/v1/profiles":
            return httpx.Response(200, json=[{"id": 12, "name": "laptop-acct", "os": "windows", "running": True, "live": True, "proxy_host": "gw.resi:8000"}])
        if r.url.path == "/v1/profiles/12/ctl":
            return httpx.Response(200, json={"state": "idle", "network": {"proxied": True, "proxy_name": "us-1", "proxy_id": "abcd1234", "exit_ip_id": "iphash12"}})
        if r.url.path == "/v1/shared/usage":
            return httpx.Response(200, json={"shared": True, "dm": {"used": 1, "cap": 40, "left": 39}})
        return httpx.Response(404, json={"detail": r.url.path})

    local_http = httpx.Client(base_url="http://127.0.0.1:4410/v1", headers={"X-API-Key": "local-secret"}, transport=httpx.MockTransport(local_handler))

    with TestClient(app, base_url="https://mcp.example.com") as c:
        with c.websocket_connect("/ws/node", headers={"Authorization": f"Bearer {TOKEN}", "Host": "mcp.example.com", "X-Pigeon-Node": "laptop-win"}) as ws:
            assert c.get("/node", headers={"Authorization": f"Bearer {TOKEN}"}).json() == {"connected": True, "node": "laptop-win"}

            def pump_node():
                while True:
                    try:
                        raw = ws.receive_text()
                    except Exception:
                        break
                    msg = json.loads(raw)
                    resp = _forward_local(local_http, msg)
                    ws.send_text(json.dumps(resp))

            t = threading.Thread(target=pump_node, daemon=True)
            t.start()

            b = pm.Backend(base="http://127.0.0.1:4410/v1", key="unused", relay=hub, require_proxy=True)
            profs = b.profiles()
            assert len(profs) == 1 and profs[0]["live"] is True and profs[0]["name"] == "laptop-acct"
            st = b.status(12)
            assert st["network"]["proxy_name"] == "us-1"
            lim = b.shared_limits()
            assert lim["dm"]["left"] == 39
            px_open = b.proxy_open_loft(12)
            assert px_open["relayed"] is True and "127.0.0.1:4410" in px_open["note"]
            ws.close()
            t.join(timeout=2)

    assert all(key == "local-secret" for _, _, key, _ in seen_local)
    assert ("POST", "/v1/profiles/12/ctl") in [(m, p) for m, p, _, _ in seen_local]


def test_relay_required_fails_clearly_without_node():
    hub = RelayHub()
    b = pm.Backend(base="http://127.0.0.1:4410/v1", key="k", relay=hub, relay_required=True)
    with pytest.raises(RuntimeError, match="pigeon bridge"):
        b.profiles()


def test_session_records_hashed_exit_ip_without_leaking_address(tmp_path):
    seen = {}

    class Ctx:
        pages = []
        def on(self, *a): pass
        def new_page(self): return type("P", (), {"goto": lambda s, u: None})()
        def wait_for_event(self, *a, **k): raise Exception("done")

    class Host(PigeonHost):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            seen["host"] = self

    interactive(
        Ctx(), 3,
        {"proxy": {"server": "http://gw.resi:8080", "username": "user-session-{pid}", "name": "resi-pool"}},
        home=tmp_path, log=lambda *_: None, host_factory=Host, exit_ip="198.51.100.77",
    )
    net = seen["host"].network
    assert net["proxied"] is True
    assert net["exit_ip_id"] == hashlib.sha256(b"198.51.100.77").hexdigest()[:12]
    assert "198.51.100.77" not in json.dumps(net)
    assert net["proxy_id"] == engine.proxy_session_key({"server": "http://gw.resi:8080", "username": "user-session-3"})


def test_fleet_warnings_detect_colliding_exit_ip_id(tmp_path):
    rows = [
        {"id": 1, "proxied": True, "proxy_id": "aaaa1111", "exit_ip_id": "sameip123456"},
        {"id": 2, "proxied": True, "proxy_id": "bbbb2222", "exit_ip_id": "sameip123456"},
    ]
    warns = pm.Backend._fleet_warnings(rows)
    assert "shares an exit IP" in warns[1] and "shares an exit IP" in warns[2]


def test_v1_start_unique_ip_refuses_duplicate_proxy_and_duplicate_exit_ip(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "PROFILES", tmp_path)
    fake_profiles = {
        1: {"id": 1, "name": "acct1", "os": "windows", "running": None, "version": 1,
            "proxy": {"server": "http://gw.resi:8080", "username": "user-session-{pid}", "name": "us-1"}},
        2: {"id": 2, "name": "acct2", "os": "windows", "running": None, "version": 1,
            "proxy": {"server": "http://gw.resi:8080", "username": "user-session-1", "name": "dup-user"}},
        3: {"id": 3, "name": "acct3", "os": "windows", "running": None, "version": 1,
            "proxy": {"server": "http://gw.resi:8080", "username": "user-session-{pid}", "name": "us-3"}},
        4: {"id": 4, "name": "acct4", "os": "windows", "running": None, "version": 1, "proxy": None},
    }

    class FakeClient:
        token = "tok"
        def me(self): return {"teams": [{"id": 1, "name": "T", "role": "owner"}]}
        def profiles(self, tid): return list(fake_profiles.values())
        def profile(self, pid): return fake_profiles[pid]

    ctl1 = control.SessionControl(1, home=tmp_path)
    ctl1.route("GET", "/pigeon/status", lambda b: (200, {
        "state": "idle",
        "network": {
            "proxied": True,
            "proxy_name": "us-1",
            "proxy_id": engine.proxy_session_key(fake_profiles[1]["proxy"], 1),
            "exit_ip_id": hashlib.sha256(b"203.0.113.10").hexdigest()[:12],
        },
    }))
    ctl1.start()

    monkeypatch.setattr(desktop, "load_config", lambda: {"team": 1, "api_key": "k"})
    monkeypatch.setattr(desktop, "Client", lambda *a, **k: FakeClient())
    monkeypatch.setattr(desktop, "Jobs", lambda: type("J", (), {"alive": lambda s, n: False, "start": lambda *a, **k: None})())

    try:
        app = desktop.make_app()
        with TestClient(app, base_url="http://127.0.0.1:4410") as c:
            h = {"X-API-Key": "k"}
            # 1. Missing proxy refused
            r4 = c.post("/v1/profiles/4/start", json={"unique_ip": True}, headers=h)
            assert r4.status_code == 409 and "no proxy" in r4.text

            # 2. Same expanded (server, username) refused even before exit IP lookup
            r2 = c.post("/v1/profiles/2/start", json={"unique_ip": True}, headers=h)
            assert r2.status_code == 409 and "shares a proxy session" in r2.text

            # 3. Distinct sticky username that resolves to colliding exit IP refused
            monkeypatch.setattr(engine, "check_proxy", lambda *a, **k: {"ok": True, "ip": "203.0.113.10", "ms": 50, "stable": True})
            r3_dup = c.post("/v1/profiles/3/start", json={"unique_ip": True}, headers=h)
            assert r3_dup.status_code == 409 and "same residential exit IP" in r3_dup.text

            # 4. Distinct sticky username with distinct exit IP allowed
            monkeypatch.setattr(engine, "check_proxy", lambda *a, **k: {"ok": True, "ip": "203.0.113.99", "ms": 50, "stable": True})
            r3_ok = c.post("/v1/profiles/3/start", json={"unique_ip": True}, headers=h)
            assert r3_ok.status_code == 200 and r3_ok.json()["ok"] is True

            # 5. /v1/profiles/{pid}/ctl works cleanly
            r_ctl = c.post("/v1/profiles/1/ctl", json={"method": "GET", "path": "/pigeon/status"}, headers=h)
            assert r_ctl.status_code == 200 and r_ctl.json()["network"]["proxied"] is True
    finally:
        ctl1.close()
