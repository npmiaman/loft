"""The local proxy gateway, the kept browser cache, and rotations that stop instead of relaunching into a dead proxy.
No browser is launched: the gateway is driven with raw sockets against a fake upstream proxy (like Webshare's)."""
import base64
import io
import socket
import threading
import time
import zipfile

import pytest

from pigeon.client import PigeonError
from pigeon.gateway import gateway
from pigeon.reddit_only import allowed_host


# ---------------------------------------------------------------- a fake upstream residential proxy
class FakeUpstream:
    """Answers CONNECT like a residential proxy: checks the login, then echoes the tunnel. `status` forces a refusal."""

    def __init__(self, user="siawaiso-US-1", password="pw", status=200):
        self.user, self.password, self.status = user, password, status
        self.seen: list[str] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        with c:
            head = b""
            while b"\r\n\r\n" not in head:
                b = c.recv(4096)
                if not b:
                    return
                head += b
            text = head.decode("latin-1")
            self.seen.append(text)
            want = "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            if self.status != 200:
                c.sendall(f"HTTP/1.1 {self.status} Refused\r\nContent-Length: 0\r\n\r\n".encode())
                return
            if f"Proxy-Authorization: {want}" not in text:
                c.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
                return
            if text.startswith("CONNECT"):
                c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                rest = head.split(b"\r\n\r\n", 1)[1]
                if rest:
                    c.sendall(rest)
                while True:
                    b = c.recv(65536)
                    if not b:
                        return
                    c.sendall(b.upper())  # "the site" answers in capitals
            else:
                body = b"plain-ok"
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)

    @property
    def proxy(self):
        return {"server": f"http://127.0.0.1:{self.port}", "username": self.user, "password": self.password}


def _auth(route):
    return "Proxy-Authorization: Basic " + base64.b64encode(f"{route.token}:pigeon".encode()).decode() + "\r\n"


def _connect(route, host, port=443, auth=True, payload=b"hello reddit"):
    """Open a CONNECT tunnel through the gateway like Firefox does; return (status line, echoed payload)."""
    s = socket.create_connection(("127.0.0.1", gateway().port), timeout=5)
    with s:
        s.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n{_auth(route) if auth else ''}\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            b = s.recv(4096)
            if not b:
                break
            head += b
        status = head.split(b"\r\n", 1)[0].decode()
        echoed = b""
        if " 200 " in status + " ":
            s.sendall(payload)
            deadline = time.time() + 3
            while len(echoed) < len(payload) and time.time() < deadline:
                b = s.recv(4096)
                if not b:
                    break
                echoed += b
        return status, echoed


def _register(up=None, allow=allowed_host, direct=()):
    return gateway().register(up.proxy if isinstance(up, FakeUpstream) else up, allow, direct_hosts=direct)


# ---------------------------------------------------------------- gateway behaviour
def test_reddit_goes_through_the_profiles_own_proxy_with_its_login():
    up = FakeUpstream()
    r = _register(up)
    status, echoed = _connect(r, "www.reddit.com")
    assert status.startswith("HTTP/1.1 200")
    assert echoed == b"HELLO REDDIT"  # the tunnel reached "the site" through the upstream
    assert up.seen and up.seen[-1].startswith("CONNECT www.reddit.com:443")  # the browser's login never goes upstream
    assert r.token not in up.seen[-1]
    assert r.total > len(b"hello reddit") * 2 and not r.refused


def test_trackers_and_other_sites_are_refused_locally_and_never_reach_the_proxy():
    up = FakeUpstream()
    r = _register(up)
    for host in ("www.googletagmanager.com", "securepubads.g.doubleclick.net", "example.com", "v.redd.it"):
        status, _ = _connect(r, host)
        assert status.startswith("HTTP/1.1 403"), host
    assert up.seen == []  # not a single proxied byte
    assert {"www.googletagmanager.com", "securepubads.g.doubleclick.net", "example.com", "v.redd.it"} <= r.blocked
    assert r.total == 0


def test_requests_without_a_session_login_get_407():
    up = FakeUpstream()
    r = _register(up)
    status, _ = _connect(r, "www.reddit.com", auth=False)
    assert status.startswith("HTTP/1.1 407")
    assert up.seen == []


@pytest.mark.parametrize("code", [402, 407, 403])
def test_a_refusing_proxy_is_noticed_so_the_session_can_stop(code):
    up = FakeUpstream(status=code)
    r = _register(up)
    status, _ = _connect(r, "www.reddit.com")
    assert status.startswith(f"HTTP/1.1 {code}")
    assert r.refused == f"proxy answered {code}"


def test_wrong_upstream_login_counts_as_refused():
    up = FakeUpstream()
    r = gateway().register({**up.proxy, "password": "wrong"}, allowed_host)
    _connect(r, "www.reddit.com")
    assert r.refused == "proxy answered 407"


def test_plain_http_is_forwarded_with_the_upstream_login():
    up = FakeUpstream()
    r = _register(up)
    s = socket.create_connection(("127.0.0.1", gateway().port), timeout=5)
    with s:
        s.sendall(f"GET http://www.reddit.com/robots.txt HTTP/1.1\r\nHost: www.reddit.com\r\n{_auth(r)}Connection: close\r\n\r\n".encode())
        data = b""
        while True:
            b = s.recv(4096)
            if not b:
                break
            data += b
    assert data.startswith(b"HTTP/1.1 200") and data.endswith(b"plain-ok")
    assert up.seen[-1].startswith("GET http://www.reddit.com/robots.txt")
    assert r.token not in up.seen[-1]


def test_profiles_without_a_proxy_connect_directly_and_are_still_filtered():
    site = socket.socket()
    site.bind(("127.0.0.1", 0))
    site.listen(1)
    port = site.getsockname()[1]

    def echo():
        c, _ = site.accept()
        with c:
            c.sendall(c.recv(1024)[::-1])
    threading.Thread(target=echo, daemon=True).start()
    r = _register(None)
    status, echoed = _connect(r, "127.0.0.1", port=port, payload=b"abc")
    assert status.startswith("HTTP/1.1 200") and echoed == b"cba"
    assert _connect(r, "www.googletagmanager.com")[0].startswith("HTTP/1.1 403")


def test_model_api_skips_the_residential_proxy():
    up = FakeUpstream()
    site = socket.socket()
    site.bind(("127.0.0.1", 0))
    site.listen(1)
    port = site.getsockname()[1]
    threading.Thread(target=lambda: site.accept()[0].sendall(b"x"), daemon=True).start()
    r = gateway().register(up.proxy, lambda h: True, direct_hosts=("127.0.0.1",))
    status, _ = _connect(r, "127.0.0.1", port=port, payload=b"")
    assert status.startswith("HTTP/1.1 200")
    assert up.seen == []


def test_released_sessions_can_no_longer_use_the_gateway():
    up = FakeUpstream()
    r = _register(up)
    gateway().release(r)
    assert _connect(r, "www.reddit.com")[0].startswith("HTTP/1.1 407")


# ---------------------------------------------------------------- the browser is pointed at the gateway
def test_use_gateway_replaces_the_profile_proxy_and_keeps_the_model_bypass(monkeypatch):
    from pigeon.engine import use_gateway
    monkeypatch.delenv("PIGEON_GATEWAY", raising=False)
    opts = {"proxy": {"server": "http://p.webshare.io:80", "username": "u", "password": "p"},
            "firefox_user_prefs": {"network.proxy.type": 0}}
    expect = {}
    use_gateway(opts, {"proxy": {"server": "http://p.webshare.io:80", "username": "u", "password": "p"}}, expect)
    route = expect["gateway"]
    assert opts["proxy"]["server"] == f"http://127.0.0.1:{gateway().port}"
    assert opts["proxy"]["username"] == route.token and "p.webshare.io" not in str(opts["proxy"])
    assert ".deepseek.com" in opts["proxy"]["bypass"]
    assert "network.proxy.type" not in opts["firefox_user_prefs"]
    assert route.upstream["server"] == "http://p.webshare.io:80"

    monkeypatch.setenv("PIGEON_GATEWAY", "0")
    opts2 = {"proxy": {"server": "x"}, "firefox_user_prefs": {}}
    use_gateway(opts2, {"proxy": {"server": "x"}}, {})
    assert opts2["proxy"] == {"server": "x"}


def test_bandwidth_meter_uses_the_gateways_exact_bytes(tmp_path):
    from pigeon.agent.state import State
    from pigeon.session import track_bandwidth
    st = State(tmp_path / "state.json")
    route = type("R", (), {"total": 0})()
    handlers = []
    ctx = type("C", (), {"on": lambda self, ev, fn: handlers.append(fn), "pigeon_gateway": route})()
    track_bandwidth(ctx, st)
    route.total = 3 * 1024 * 1024
    handlers[0](object())
    route.total = 3 * 1024 * 1024  # a cache hit: a response event, no new proxy bytes
    handlers[0](object())
    assert st.mb_used_today() == 3.0


# ---------------------------------------------------------------- the cache survives a profile pull
def test_pulling_a_profile_keeps_the_browser_cache(tmp_path):
    from pigeon.engine import pack, unpack
    src = tmp_path / "src"
    (src / "cache2" / "entries").mkdir(parents=True)
    (src / "prefs.js").write_text("server version")
    dst = tmp_path / "dst"
    (dst / "cache2" / "entries").mkdir(parents=True)
    (dst / "cache2" / "entries" / "redditstatic").write_bytes(b"x" * 1000)
    (dst / "prefs.js").write_text("old local version")
    (dst / "stale.txt").write_text("gone after pull")
    unpack(pack(src), dst)
    assert (dst / "prefs.js").read_text() == "server version"
    assert (dst / "cache2" / "entries" / "redditstatic").read_bytes() == b"x" * 1000
    assert not (dst / "stale.txt").exists()
    assert not list(tmp_path.glob(".keep-*"))


def test_first_pull_without_a_cache_still_works(tmp_path):
    from pigeon.engine import pack, unpack
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("a")
    unpack(pack(src), tmp_path / "new")
    assert (tmp_path / "new" / "a.txt").read_text() == "a"


# ---------------------------------------------------------------- rotations stop instead of relaunching
def _rot(launch, pids=(1, 2, 3, 4, 5), peek=lambda pid: {"product": "x", "subreddits": [{"enabled": True}]}, **kw):
    from pigeon.agent.rotate import _rotate
    logs = []
    res = _rotate(list(pids), mode="browse", peek=peek, launch=launch, sleep=lambda s: None, log=logs.append, **kw)
    return res, logs


def test_rotation_stops_after_two_proxy_failures_in_a_row():
    calls = []

    def launch(pid):
        calls.append(pid)
        raise PigeonError(402, "proxy refused connections (proxy answered 402): the proxy plan may be out of data")
    res, logs = _rot(launch)
    assert calls == [1, 2]
    assert [r["status"] for r in res] == ["failed", "failed"]
    assert any("proxy failed 2 accounts in a row" in l for l in logs)


def test_proxy_not_working_at_launch_also_counts():
    calls = []

    def launch(pid):
        calls.append(pid)
        raise PigeonError(502, "proxy not working: https://api64.ipify.org: HTTP 407")
    _rot(launch)
    assert calls == [1, 2]


def test_rotation_stops_after_three_failures_of_any_kind():
    calls = []

    def launch(pid):
        calls.append(pid)
        raise RuntimeError("browser crashed")
    res, logs = _rot(launch)
    assert calls == [1, 2, 3]
    assert any("3 accounts failed in a row" in l for l in logs)


def test_one_failure_between_successes_does_not_stop_the_rotation():
    def launch(pid):
        if pid == 2:
            raise PigeonError(402, "proxy refused connections")
        return {"posts": 1}
    res, _ = _rot(launch)
    assert [r["status"] for r in res] == ["ran", "failed", "ran", "ran", "ran"]


def test_accounts_at_their_daily_mb_cap_are_skipped_without_launching():
    today = time.strftime("%Y-%m-%d")
    capped = {"product": "x", "subreddits": [{"enabled": True}], "settings": {"daily_mb_cap": 30},
              "daily": {"date": today, "bytes": 31 * 1024 * 1024}}
    fresh = {**capped, "daily": {"date": "2000-01-01", "bytes": 999 * 1024 * 1024}}
    launched = []
    res, _ = _rot(lambda pid: launched.append(pid) or {}, pids=(1, 2), peek=lambda pid: capped if pid == 1 else fresh)
    assert launched == [2]
    assert res[0]["status"] == "skipped" and "daily bandwidth cap reached" in res[0]["detail"]
