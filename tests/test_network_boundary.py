"""The proxy belongs to the Loft browser (and the extension in it), and to nothing else. Claude, the MCP server and the control
channel talk directly, even if the person has routed their shell through a proxy. Everything here uses real local servers: a recording
proxy stands in for the profile's proxy and for an HTTP_PROXY in the environment."""
import http.server
import json
import threading

import httpx
import pytest

from pigeon import control
from pigeon.agent.attach import PigeonHost
from pigeon.mcp import Backend
from pigeon.netguard import is_loopback_host, require_loopback
from pigeon.session import interactive
from tests.test_pigeon import HAVE, needs_browser  # noqa: F401


def serve(handler_cls):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class RecordingProxy:
    """An HTTP proxy that answers everything and counts what reached it."""
    def __init__(self):
        outer = self
        self.hits: list[str] = []

        class H(http.server.BaseHTTPRequestHandler):
            def _any(self):
                outer.hits.append(f"{self.command} {self.path} Host={self.headers.get('Host')}")
                body = b"<html><body>reached-via-proxy</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_GET = do_POST = do_PUT = _any

            def do_CONNECT(self):
                outer.hits.append(f"CONNECT {self.path}")
                self.send_response(502)
                self.end_headers()

            def log_message(self, *a):
                pass
        self.srv = serve(H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


def json_server(routes):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(routes.get(self.path.split("?")[0], {"detail": "nope"})).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    return serve(H)


@pytest.fixture
def env_proxy(monkeypatch):
    """The person has routed their shell through a proxy: every proxy variable points at a recording proxy."""
    p = RecordingProxy()
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(k, p.url)
    for k in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(k, raising=False)
    return p


@pytest.fixture
def live_session(tmp_path):
    """A running profile's control channel, as the agent serves it, claiming to be on a proxy named resi-1."""
    ctl = control.SessionControl(7, home=tmp_path)
    ctl.route("GET", "/pigeon/status", lambda b: (200, {"state": "idle", "network": {"proxied": True, "proxy_name": "resi-1"}, "leads": {}, "daily": {"count": 0}, "cap": 5}))
    ctl.start()
    yield tmp_path
    ctl.close()


def test_the_test_would_notice_a_leak(env_proxy):
    """Negative control: a default client DOES send even a loopback call to the proxy in the environment. That is the leak this prevents."""
    target = json_server({"/x": {"ok": True}})
    r = httpx.get(f"http://127.0.0.1:{target.server_address[1]}/x")
    assert "reached-via-proxy" in r.text and len(env_proxy.hits) == 1


def test_claudes_side_never_touches_a_proxy_in_the_environment(env_proxy, live_session, monkeypatch):
    api = json_server({"/v1/profiles": [{"id": 7, "name": "acct", "os": "mac", "running": True}]})
    monkeypatch.setenv("PIGEON_API_BASE", f"http://127.0.0.1:{api.server_address[1]}/v1")
    monkeypatch.setenv("PIGEON_API_KEY", "k")
    b = Backend(home=live_session)

    assert b.profiles()[0]["name"] == "acct"                      # the Loft app's API
    assert b.status(7)["state"] == "idle"                          # the session's control channel
    assert b.fleet()[0]["proxied"] is True                         # ... through the real HTTP path, not a mock
    assert env_proxy.hits == [], f"Claude-side traffic reached the proxy: {env_proxy.hits}"


def test_the_control_plane_must_be_local(monkeypatch):
    for ok in ("http://127.0.0.1:4410/v1", "http://localhost:4410/v1", "http://[::1]:4410/v1"):
        assert require_loopback(ok, "x") == ok
    for bad in ("http://example.com/v1", "http://10.0.0.5:4410/v1", "https://evil.test/v1"):
        with pytest.raises(RuntimeError, match="127.0.0.1"):
            require_loopback(bad, "PIGEON_API_BASE")
    monkeypatch.setenv("PIGEON_API_BASE", "http://example.com/v1")
    monkeypatch.setenv("PIGEON_API_KEY", "k")
    with pytest.raises(RuntimeError, match="PIGEON_API_BASE must point at this machine"):
        Backend()
    monkeypatch.setenv("PIGEON_ALLOW_REMOTE_API", "1")  # the person's explicit say-so
    assert Backend().base == "http://example.com/v1"
    assert not is_loopback_host("localhost.evil.com") and not is_loopback_host("127.0.0.1.evil.com")


def session_with(home, network, pid=8):
    ctl = control.SessionControl(pid, home=home)
    ctl.route("GET", "/pigeon/status", lambda b: (200, {"state": "idle", **({"network": network} if network is not None else {})}))
    ctl.route("POST", "/pigeon/op", lambda b: (200, {"out": "ok"}))
    ctl.route("POST", "/pigeon/job", lambda b: (200, {"ok": True}))
    return ctl.start()


def test_require_proxy_refuses_unproxied_and_unconfirmed_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("PIGEON_API_KEY", "k")
    b = Backend(base="http://127.0.0.1:4410/v1", key="k", require_proxy=True, home=tmp_path,
                transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
    for pid, network in ((8, {"proxied": False, "proxy_name": ""}), (9, None)):
        c = session_with(tmp_path, network, pid)
        try:
            with pytest.raises(RuntimeError, match="--require-proxy"):
                b.run(pid, "find")
        finally:
            c.close()
    c = session_with(tmp_path, {"proxied": True, "proxy_name": "resi-1"}, 10)
    try:
        assert b.run(10, "find")["ok"] is True
    finally:
        c.close()
    # without the flag, an unproxied profile is the person's call: it runs, and fleet() says so
    c = session_with(tmp_path, {"proxied": False, "proxy_name": ""}, 11)
    try:
        loose = Backend(base="http://127.0.0.1:4410/v1", key="k", home=tmp_path, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
        assert loose.run(11, "find")["ok"] is True
    finally:
        c.close()


def test_a_session_reports_proxied_and_its_label_but_never_the_address(tmp_path):
    h = PigeonHost(5, tmp_path)
    assert h._status()["network"] == {}
    h.network = {"proxied": True, "proxy_name": "resi-1"}
    st = h._status()
    assert st["network"] == {"proxied": True, "proxy_name": "resi-1"}
    assert "user:pass" not in json.dumps(st)


def run_interactive(tmp_path, info):
    seen = {}

    class Ctx:
        pages = []
        def on(self, *a): pass
        def new_page(self): return type("P", (), {"goto": lambda s, u: None})()
        def wait_for_event(self, *a, **k): raise Exception("browser gone")

    class Host(PigeonHost):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            seen["host"] = self
    interactive(Ctx(), 5, info, home=tmp_path, log=lambda *_: None, host_factory=Host)
    return seen["host"].network


def test_the_session_marks_whether_the_profile_is_on_a_proxy(tmp_path):
    a = run_interactive(tmp_path, {"proxy": {"server": "http://px.example:8080", "username": "acct1", "password": "secret", "name": "resi-1"}})
    assert a["proxied"] is True and a["proxy_name"] == "resi-1" and len(a["proxy_id"]) == 8
    assert "px.example" not in json.dumps(a) and "secret" not in json.dumps(a) and "acct1" not in json.dumps(a)  # a hash, never the address or credentials
    assert run_interactive(tmp_path, {"proxy": None}) == {"proxied": False, "proxy_name": "", "proxy_id": ""}
    same = run_interactive(tmp_path, {"proxy": {"server": "http://px.example:8080", "username": "acct1", "password": "other", "name": "x"}})
    sticky = run_interactive(tmp_path, {"proxy": {"server": "http://px.example:8080", "username": "acct2", "password": "secret", "name": "resi-2"}})
    assert same["proxy_id"] == a["proxy_id"]      # same proxy identity, however it is labelled
    assert sticky["proxy_id"] != a["proxy_id"]    # one gateway, a different sticky username: a different identity


# ---- the other side of the line: the browser IS on the proxy ----
@needs_browser
def test_the_loft_browser_goes_through_its_profile_proxy_and_claude_does_not(env_proxy, live_session, tmp_path, monkeypatch):
    """One proxy for the profile, a different one in the shell's environment. The browser's traffic reaches the profile's, and none of
    it, nor any of Claude's, reaches the environment's."""
    from camoufox.sync_api import Camoufox
    from pigeon.engine import camoufox_options, host_os, new_fingerprint
    profile_proxy = RecordingProxy()
    info = dict(fingerprint=new_fingerprint(host_os()), os=host_os(), canvas="real", proxy={"server": profile_proxy.url})
    opts = camoufox_options(info, tmp_path / "prof", True)
    opts["geoip"] = False  # no exit-IP lookup through a fake proxy
    assert opts["proxy"]["server"] == profile_proxy.url
    with Camoufox(**opts) as ctx:
        page = ctx.new_page()
        page.goto("http://reddit-mock.test/r/saas/", wait_until="domcontentloaded")
        assert "reached-via-proxy" in page.content()
    assert any("reddit-mock.test" in h for h in profile_proxy.hits), profile_proxy.hits   # the browser used the profile's proxy

    monkeypatch.setenv("PIGEON_API_KEY", "k")
    assert Backend(base="http://127.0.0.1:4410/v1", key="k", home=live_session, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[]))).status(7)["state"] == "idle"
    assert not any("reddit-mock.test" in h for h in env_proxy.hits) and env_proxy.hits == [], env_proxy.hits  # and nothing else did


# ---- the proxy is on the PROFILE: the browser's own, and nothing the machine has ----
def test_proxy_bypass_adds_the_model_hosts_and_keeps_the_profiles_own():
    from pigeon.engine import DIRECT_HOSTS, proxy_bypass
    assert proxy_bypass({}) == ".deepseek.com,.openrouter.ai" and {".deepseek.com", ".openrouter.ai"} <= set(DIRECT_HOSTS)
    assert proxy_bypass({"bypass": "intranet.example, .deepseek.com"}) == "intranet.example,.deepseek.com,.openrouter.ai"  # no repeats, theirs kept


def test_the_browser_gets_the_model_bypass_only_when_it_has_a_proxy_and_no_proxy_means_no_proxy(tmp_path):
    from pigeon.engine import camoufox_options, host_os, new_fingerprint
    base = dict(fingerprint=new_fingerprint(host_os()), os=host_os(), canvas="real")
    with_px = camoufox_options({**base, "proxy": {"server": "http://px.example:8080", "username": "u", "password": "p"}}, tmp_path / "a", True)
    assert with_px["proxy"]["server"] == "http://px.example:8080" and ".deepseek.com" in with_px["proxy"]["bypass"].split(",")
    assert "network.proxy.type" not in with_px["firefox_user_prefs"]  # the profile's proxy is what configures it
    without = camoufox_options({**base, "proxy": None}, tmp_path / "b", True)
    assert "proxy" not in without
    assert without["firefox_user_prefs"]["network.proxy.type"] == 0  # direct: never a proxy picked up from the device's network settings


def test_a_note_says_when_the_machine_has_a_proxy_that_loft_ignores(monkeypatch):
    from pigeon.netguard import device_proxy_env
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    assert device_proxy_env() == []
    monkeypatch.setenv("HTTPS_PROXY", "http://corp:3128")
    assert device_proxy_env() == ["HTTPS_PROXY"]


def test_the_installed_extension_knows_it_is_inside_loft(tmp_path, monkeypatch):
    from pigeon import extension
    src = tmp_path / "built"
    src.mkdir()
    (src / "manifest.json").write_text(json.dumps({"name": "Pigeon", "version": "1.2.3"}))
    monkeypatch.setenv("PIGEON_EXTENSION_SRC", str(src))
    monkeypatch.setenv("PIGEON_EXTENSION_HOME", str(tmp_path / "installed"))
    extension.install()
    marker = json.loads((tmp_path / "installed" / "loft.json").read_text())
    assert marker["loft"] is True and marker["app"].startswith("http://127.0.0.1") and marker["token"].startswith("pext_")
    assert not (src / "loft.json").exists()  # a store build never gets the marker


@needs_browser
def test_a_model_call_from_inside_the_browser_goes_direct_while_reddit_stays_on_the_proxy(tmp_path, monkeypatch):
    """The extension's model calls are browser traffic. The model host is sent direct (Playwright's proxy bypass); everything else rides the
    profile's proxy. 'model.test' stands in for the model host: Firefox is told it resolves locally, so a direct request can succeed."""
    from camoufox.sync_api import Camoufox
    import pigeon.engine as eng

    class Model(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>reached-model-directly</body></html>")

        def log_message(self, *a):
            pass
    model = serve(Model)

    def visit(direct_hosts):
        monkeypatch.setattr(eng, "DIRECT_HOSTS", direct_hosts)
        proxy = RecordingProxy()
        info = dict(fingerprint=eng.new_fingerprint(eng.host_os()), os=eng.host_os(), canvas="real", proxy={"server": proxy.url})
        opts = eng.camoufox_options(info, tmp_path / f"p{len(direct_hosts)}", True)
        opts["geoip"] = False
        opts["firefox_user_prefs"]["network.dns.localDomains"] = "model.test"  # resolves to this machine, so 'direct' can work
        with Camoufox(**opts) as ctx:
            page = ctx.new_page()
            page.goto("http://reddit-mock.test/r/saas/", wait_until="domcontentloaded")
            try:
                page.goto(f"http://model.test:{model.server_address[1]}/", wait_until="domcontentloaded", timeout=15000)
                body = page.content()
            except Exception:
                body = ""
        return proxy.hits, body

    hits, body = visit(("model.test",))
    assert any("reddit-mock.test" in h for h in hits), hits                 # Reddit: on the profile's proxy
    assert "reached-model-directly" in body                                 # the model host: direct
    assert not any("model.test" in h for h in hits), hits                   # ... and it never touched the proxy

    hits, body = visit(())                                                  # control: without the bypass it WOULD ride the proxy
    assert any("model.test" in h for h in hits), hits


def test_no_ad_blocker_rides_along_but_the_pigeon_extension_still_does(tmp_path):
    """Camoufox adds uBlock Origin to every browser unless told not to, and on Reddit it aborts Reddit's own calls (w3-reporting,
    perfMetrics, sentry). Through Camoufox's own launch_options: uBlock's folder is not in what the browser loads, ours still is."""
    from camoufox import DefaultAddons
    from camoufox.addons import get_addon_path
    from camoufox.utils import launch_options
    from camoufox.pkgman import launch_path
    from pigeon.engine import camoufox_options, host_os, new_fingerprint
    opts = camoufox_options(dict(fingerprint=new_fingerprint(host_os()), os=host_os(), canvas="real"), tmp_path / "p", True)
    assert DefaultAddons.UBO in opts["exclude_addons"]
    ours = tmp_path / "pigeon-ext"
    ours.mkdir()
    (ours / "manifest.json").write_text("{}")
    lo = {k: v for k, v in opts.items() if k not in ("persistent_context", "user_data_dir")}
    try:
        browser = launch_path()
    except Exception:
        pytest.skip("Camoufox browser not installed")
    env = launch_options(**{**lo, "addons": [str(ours)]})["env"]  # Camoufox hands its config to the browser in CAMOU_CONFIG_1..n
    loaded = json.loads("".join(env[f"CAMOU_CONFIG_{i}"] for i in range(1, 100) if f"CAMOU_CONFIG_{i}" in env)).get("addons") or []
    assert str(ours) in loaded
    assert get_addon_path("UBO", browser) not in loaded


def test_the_control_channel_is_up_before_the_start_page_loads(tmp_path, monkeypatch):
    """The Pigeon panel in the window connects through the control channel; the start page (front page, then /login, through a proxy)
    takes tens of seconds, so the channel must not wait for it (founder: "this always takes too much time to connect")."""
    from pigeon import control, reddit_only
    live_at_start = []
    monkeypatch.setattr(reddit_only, "open_start", lambda page, url, log=None: live_at_start.append(control.is_live(5, tmp_path)))
    run_interactive(tmp_path, {"start_url": "https://www.reddit.com/login"})
    assert live_at_start == [True]
    assert not control.is_live(5, tmp_path)  # and it is closed again when the browser goes
