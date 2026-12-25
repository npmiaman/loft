"""Tests for proxy bandwidth conservation: autoplay disabling, video blocking, daily MB cap, and off-proxy public reader."""
import asyncio
import json
from types import SimpleNamespace

from pigeon import mcp as pm, mcp_server as ms
from pigeon.agent import governor
from pigeon.agent.attach import PigeonHost
from pigeon.agent.state import DEFAULT_SETTINGS, State
from pigeon.engine import BACKGROUND_OFF_PREFS, camoufox_options
from pigeon.reddit_only import allowed_host, allowed_request, install_guard
from pigeon.session import track_bandwidth


def test_camoufox_options_disables_autoplay(monkeypatch, tmp_path):
    monkeypatch.setattr("pigeon.engine.native_fonts", lambda _os: None)
    fp = {"screen": {"width": 1440, "height": 900}, "navigator": {"userAgent": "Mozilla/5.0", "language": "en-US"}}
    opts = camoufox_options({"os": "windows", "canvas": "noise", "fingerprint": fp}, tmp_path / "profile")
    prefs = opts["firefox_user_prefs"]
    assert prefs["media.autoplay.default"] == 5
    assert prefs["media.autoplay.blocking_policy"] == 2
    assert prefs["network.dns.disableIPv6"] is True


def test_camoufox_options_turn_off_firefox_background_downloads(monkeypatch, tmp_path):
    """Remote Settings, updates, Safe Browsing and telemetry fetched more over the proxy than Reddit itself did."""
    monkeypatch.setattr("pigeon.engine.native_fonts", lambda _os: None)
    fp = {"screen": {"width": 1440, "height": 900}, "navigator": {"userAgent": "Mozilla/5.0", "language": "en-US"}}
    proxy = {"server": "http://1.2.3.4:80", "username": "u", "password": "p"}
    for info in ({"os": "windows", "canvas": "noise", "fingerprint": fp},
                 {"os": "windows", "canvas": "noise", "fingerprint": fp, "proxy": proxy}):
        prefs = camoufox_options(info, tmp_path / "profile")["firefox_user_prefs"]
        for k, v in BACKGROUND_OFF_PREFS.items():
            assert prefs[k] == v, k
    assert BACKGROUND_OFF_PREFS["services.settings.server"].startswith("data:")
    assert BACKGROUND_OFF_PREFS["browser.translations.enable"] is False
    assert BACKGROUND_OFF_PREFS["browser.safebrowsing.malware.enabled"] is False
    assert BACKGROUND_OFF_PREFS["app.update.enabled"] is False
    assert not any(k.startswith("media.gmp") for k in BACKGROUND_OFF_PREFS)  # OpenH264 stays: WebRTC's codec list is page-visible


def test_only_reddit_captcha_model_and_local_requests_are_allowed(monkeypatch):
    monkeypatch.delenv("PIGEON_ALLOW_HOSTS", raising=False)
    for ok in ("https://www.reddit.com/svc/shreddit/events", "https://www.redditstatic.com/shreddit/x.js", "https://i.redd.it/a.jpg",
               "https://styles.redditmedia.com/t5/x.png", "https://www.google.com/recaptcha/api.js",
               "https://www.gstatic.com/recaptcha/releases/x/recaptcha__en.js", "https://www.recaptcha.net/recaptcha/api.js",
               "https://newassets.hcaptcha.com/c/x.js", "https://challenges.cloudflare.com/turnstile/v0/api.js",
               "https://api.deepseek.com/chat/completions", "http://127.0.0.1:4410/api/ext", "about:blank", "data:text/plain,x",
               "moz-extension://abc/panel.html"):
        assert allowed_request(ok), ok
    for bad in ("https://connect.facebook.net/en_US/fbevents.js", "https://ad.doubleclick.net/x", "https://www.googletagmanager.com/gtm.js",
                "https://www.google.com/search?q=x", "https://www.gstatic.com/images/x.png", "https://js.hs-scripts.com/1.js",
                "https://px.ads.linkedin.com/x", "https://us-assets.i.posthog.com/static/array.js", "https://fpjs.io/x",
                "https://notreddit.com/x", "https://reddit.com.evil.io/x", "ftp://reddit.com/x", ""):
        assert not allowed_request(bad), bad
    monkeypatch.setenv("PIGEON_ALLOW_HOSTS", "newcaptcha.example, .other.example")
    assert allowed_request("https://a.newcaptcha.example/x") and allowed_request("https://other.example/x")


def test_install_guard_never_sets_a_request_route_so_the_cache_stays_on():
    """Playwright disables the browser's HTTP cache on any context with a route; the guard must not add one."""
    routed = []
    blocked = {"connect.facebook.net"}
    ctx = type("C", (), {"route": lambda self, *a: routed.append(a), "pigeon_gateway": SimpleNamespace(blocked=blocked)})()
    install_guard(ctx, lambda _m: None)
    assert routed == []
    assert ctx.pigeon_blocked_hosts is blocked


def test_gateway_host_rules_keep_reddit_and_captcha_and_cut_trackers(monkeypatch):
    monkeypatch.delenv("PIGEON_ALLOW_HOSTS", raising=False)
    monkeypatch.delenv("PIGEON_IMAGES", raising=False)
    monkeypatch.setenv("PIGEON_BLOCK_VIDEO", "1")
    for ok in ("www.reddit.com", "www.redditstatic.com", "preview.redd.it", "i.redd.it", "styles.redditmedia.com",
               "w3-reporting.reddit.com", "www.google.com", "www.gstatic.com", "www.recaptcha.net", "newassets.hcaptcha.com",
               "challenges.cloudflare.com", "api.deepseek.com", "127.0.0.1", "localhost"):
        assert allowed_host(ok), ok
    for bad in ("www.googletagmanager.com", "securepubads.g.doubleclick.net", "idsync.rlcdn.com", "connect.facebook.net",
                "accounts.google.com", "fonts.googleapis.com", "www.google.ca", "app.adjust.com", "v.redd.it",
                "packaged-media.redd.it", "reddit.com.evil.example", "evilreddit.com", ""):
        assert not allowed_host(bad), bad
    assert allowed_host("v.redd.it", block_video=False)
    assert not allowed_host("i.redd.it", images="lite") and allowed_host("preview.redd.it", images="lite")
    monkeypatch.setenv("PIGEON_ALLOW_HOSTS", "newcaptcha.example")
    assert allowed_host("a.newcaptcha.example")


def test_daily_bandwidth_cap_and_governor(tmp_path):
    st = State(tmp_path / "state.json")
    assert DEFAULT_SETTINGS["daily_mb_cap"] == 150
    assert "daily_mb_cap" in pm.GOVERNOR_KEYS

    st.settings["daily_mb_cap"] = 10
    st.settings["active_start"] = 0
    st.settings["active_end"] = 24
    st.record_bytes(5 * 1024 * 1024, flush=True)
    assert governor.check_bandwidth(st)["ok"] is True
    assert governor.check_dm(st)["ok"] is True
    assert governor.check_comment(st)["ok"] is True

    st.record_bytes(5 * 1024 * 1024, flush=True)
    bw = governor.check_bandwidth(st)
    assert bw["ok"] is False and "10.0/10 MB" in bw["reason"]
    dm = governor.check_dm(st)
    assert dm["ok"] is False and dm["hard"] is True
    cm = governor.check_comment(st)
    assert cm["ok"] is False

    # Disabling cap (0) clears the block
    st.settings["daily_mb_cap"] = 0
    assert governor.check_bandwidth(st)["ok"] is True


def test_track_bandwidth_and_host_status(tmp_path):
    listeners = {}

    class _Ctx:
        def on(self, name, fn):
            listeners[name] = fn

    st = State(tmp_path / "state.json")
    track_bandwidth(_Ctx(), st, save_step=5000)
    listeners["response"](SimpleNamespace(headers={"content-length": "4096"}))
    listeners["response"](SimpleNamespace(headers={}))  # fallback 2048 -> hits 5000 flush threshold
    reloaded = State(tmp_path / "state.json")
    assert reloaded.get_daily()["bytes"] == 6144

    host = PigeonHost(1, tmp_path)
    host.st.record_bytes(2 * 1024 * 1024, flush=True)
    status = host._status()
    assert status["bandwidth"]["used_mb"] == 2.0
    assert status["bandwidth"]["cap_mb"] == DEFAULT_SETTINGS["daily_mb_cap"]


def test_read_public_reddit_off_proxy(monkeypatch):
    bad = asyncio.run(ms.server.call_tool("read_public_reddit", {"url": "https://example.com/r/saas"}))
    assert json.loads(bad.content[0].text)["ok"] is False

    payload = {
        "data": {
            "children": [
                {"data": {"id": "p1", "title": "Need CRM help", "author": "founder1",
                          "subreddit": "saas", "permalink": "/r/saas/comments/p1/need_crm_help/",
                          "selftext": "Looking for tools", "score": 12, "num_comments": 4, "created_utc": 1700000000}}
            ]
        }
    }

    class _Resp:
        status_code = 200

        def json(self):
            return payload

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url):
            assert url.startswith("https://www.reddit.com/r/saas/hot.json")
            return _Resp()

    monkeypatch.setattr(ms, "direct_client", lambda **kw: _Client())
    res = asyncio.run(ms.server.call_tool("read_public_reddit", {"subreddit": "saas", "sort": "hot", "limit": 5}))
    out = json.loads(res.content[0].text)
    assert out["ok"] is True
    assert out["proxy_bytes"] == 0
    assert out["kind"] == "feed"
    assert out["posts"][0]["author"] == "founder1"


def test_proxy_check_accepts_server_proxy_without_exposing_credentials():
    import httpx
    b = pm.Backend(
        base="http://x/v1",
        key="k",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=[{
            "id": 1,
            "name": "My Reddit account",
            "proxy": {"server": "http://p.webshare.io:80", "username": "siawaiso-773770", "password": "secret"},
        }])),
    )
    res = b.proxy_check(1)
    assert res["proxy_configured"] is True
    assert res["verdict"] == "connected"
    assert res["proxy_host"] == "p.webshare.io:80"
    assert "secret" not in json.dumps(res) and "siawaiso" not in json.dumps(res)
