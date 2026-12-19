"""Loft is Reddit-only, and a profile can't be created before the Pigeon extension is installed.

Run:  uv run pytest tests/test_reddit_extension.py
"""
import json

import pytest
from fastapi.testclient import TestClient

import pigeon.client as lc
import pigeon.engine as le
from pigeon import extension
from pigeon.desktop import make_app
from pigeon.reddit_only import allowed_navigation, check_start_url, install_guard, is_reddit_url, NotReddit
from tests.conftest import FP


# ---- the Reddit-only guard ----
@pytest.mark.parametrize("url,ok", [
    ("https://www.reddit.com/r/saas", True), ("https://old.reddit.com/login", True), ("https://redd.it/abc", True),
    ("https://i.redd.it/x.png", True), ("https://evilreddit.com/", False), ("https://reddit.com.evil.io/", False),
    ("https://user@reddit.com/", False), ("https://accounts.google.com/o/oauth2", False), ("http://localhost:8000", False),
    ("file:///etc/passwd", False), ("javascript:alert(1)", False), ("", False),
])
def test_what_counts_as_reddit(url, ok):
    assert is_reddit_url(url) is ok
    assert allowed_navigation(url) is ok or url.startswith(("about", "data", "blob"))


def test_local_pages_are_allowed_but_not_other_schemes():
    assert allowed_navigation("about:blank") and allowed_navigation("moz-extension://x/panel.html")
    assert not allowed_navigation("file:///etc/passwd") and not allowed_navigation("ftp://reddit.com/")


def test_start_url_must_be_reddit_or_empty():
    assert check_start_url("") == "" and check_start_url(None) == ""
    assert check_start_url(" https://www.reddit.com/login ") == "https://www.reddit.com/login"
    with pytest.raises(NotReddit, match="only opens Reddit"):
        check_start_url("https://example.com")


class FakeReq:
    def __init__(self, url, nav=True, top=True):
        self.url, self._nav = url, nav
        self.frame = type("F", (), {"parent_frame": None if top else object()})()

    def is_navigation_request(self):
        return self._nav


class FakeRoute:
    def __init__(self, req):
        self.request, self.did = req, None

    def abort(self, why):
        self.did = ("abort", why)

    def fallback(self):
        self.did = ("fallback",)


def run_guard(req):
    handlers, logs = [], []
    ctx = type("C", (), {"route": lambda self, pat, fn: handlers.append((pat, fn))})()
    install_guard(ctx, logs.append)
    route = FakeRoute(req)
    handlers[0][1](route)
    return route.did, logs


def test_guard_blocks_top_level_navigation_off_reddit_only():
    assert run_guard(FakeReq("https://example.com/"))[0] == ("abort", "blockedbyclient")
    assert run_guard(FakeReq("https://www.reddit.com/r/x"))[0] == ("fallback",)
    assert run_guard(FakeReq("about:blank"))[0] == ("fallback",)
    # sub-resources and third-party frames (captcha, analytics, fonts) must keep working or Reddit itself breaks
    assert run_guard(FakeReq("https://www.google.com/recaptcha/api.js", nav=False))[0] == ("fallback",)
    assert run_guard(FakeReq("https://captcha.example/frame", nav=True, top=False))[0] == ("fallback",)


def test_guard_logs_each_blocked_site_once():
    handlers, logs = [], []
    ctx = type("C", (), {"route": lambda self, pat, fn: handlers.append(fn)})()
    install_guard(ctx, logs.append)
    for _ in range(3):
        handlers[0](FakeRoute(FakeReq("https://example.com/a")))
    assert len(logs) == 1 and "example.com" in logs[0]


# ---- the extension gate ----
@pytest.fixture
def ext_src(tmp_path):
    d = tmp_path / "built"
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps({"name": "Pigeon", "version": "9.9.9"}))
    return d


@pytest.fixture
def app(tmp_path, monkeypatch, server, ext_src):
    monkeypatch.setattr(lc, "HOME", tmp_path / "home")
    monkeypatch.setattr(lc, "CONFIG", tmp_path / "home" / "config.json")
    monkeypatch.setattr(le, "PROFILES", tmp_path / "home" / "profiles")
    monkeypatch.setattr(le, "new_fingerprint", lambda os_name="windows": dict(FP, os=os_name))
    monkeypatch.setenv("PIGEON_EXTENSION_GATE", "on")
    monkeypatch.setenv("PIGEON_MAX_LIVE_PROFILES", "10")  # the plan's allowance; its own tests below lower it
    monkeypatch.setenv("PIGEON_EXTENSION_HOME", str(tmp_path / "installed"))
    monkeypatch.setenv("PIGEON_EXTENSION_SRC", str(ext_src))
    t = TestClient(make_app(), base_url="http://127.0.0.1")
    t.headers["X-Pigeon"] = "1"
    t.post("/api/login", json={"server": server, "email": "a@x.io", "password": "password1", "signup": True})
    return t


def test_new_team_starts_empty_until_the_extension_is_installed(app):
    app.post("/api/teams", json={"name": "Agency"})
    assert app.get("/api/state").json()["profiles"] == []  # no starter account, and team creation itself did not fail


def test_no_profile_without_the_extension(app):
    app.post("/api/teams", json={"name": "T"})
    assert app.get("/api/extension").json()["installed"] is False
    r = app.post("/api/profiles", json={"name": "a"})
    assert r.status_code == 412 and "Install the Pigeon extension first" in r.json()["detail"]
    r = app.post("/api/profiles/bulk", json={"count": 2})
    assert r.status_code == 412
    assert app.get("/api/state").json()["profiles"] == []


def test_install_then_create_and_the_extension_is_what_launches_load(app, tmp_path):
    app.post("/api/teams", json={"name": "T"})
    st = app.post("/api/extension/install").json()
    assert st["installed"] and st["version"] == "9.9.9"
    assert extension.addons() == [str(tmp_path / "installed")]  # what open_profile hands Camoufox
    assert app.post("/api/profiles", json={"name": "a"}).status_code == 200
    assert app.post("/api/profiles/bulk", json={"count": 2}).status_code == 200
    # a team created now gets its starter account again
    app.post("/api/teams", json={"name": "T2"})
    assert [p["name"] for p in app.get("/api/state").json()["profiles"]] == ["My Reddit account"]


def test_install_without_a_build_explains_itself(app, monkeypatch, tmp_path):
    monkeypatch.setenv("PIGEON_EXTENSION_SRC", str(tmp_path / "nothing"))
    monkeypatch.setattr(extension, "REPO_EXT", tmp_path / "no-repo")
    monkeypatch.setattr(extension, "__file__", str(tmp_path / "pigeon" / "extension.py"))
    r = app.post("/api/extension/install")
    assert r.status_code == 500 and "No Pigeon extension build" in r.json()["detail"]


def test_profiles_can_only_start_on_reddit(app):
    app.post("/api/teams", json={"name": "T"})
    app.post("/api/extension/install")
    r = app.post("/api/profiles", json={"name": "a", "start_url": "https://example.com"})
    assert r.status_code == 400 and "only opens Reddit" in r.json()["detail"]
    assert app.post("/api/profiles/bulk", json={"count": 1, "start_url": "https://example.com"}).status_code == 400
    pid = app.post("/api/profiles", json={"name": "ok", "start_url": "https://www.reddit.com/r/saas"}).json()["id"]
    assert app.patch(f"/api/profiles/{pid}", json={"start_url": "https://evil.io"}).status_code == 400
    assert app.patch(f"/api/profiles/{pid}", json={"start_url": "https://www.reddit.com/"}).status_code == 200


def test_plan_allowance_is_one_profile_per_browser(app, monkeypatch):
    app.post("/api/teams", json={"name": "T"})
    app.post("/api/extension/install")
    monkeypatch.setenv("PIGEON_MAX_LIVE_PROFILES", "2")
    n = len(app.get("/api/state").json()["profiles"])  # the starter account counts
    for i in range(2 - n):
        assert app.post("/api/profiles", json={"name": f"p{i}"}).status_code == 200
    r = app.post("/api/profiles", json={"name": "extra"})
    assert r.status_code == 403 and "plan includes 2 browsers" in r.json()["detail"]
    assert app.post("/api/profiles/bulk", json={"count": 1}).status_code == 403
    assert len(app.get("/api/state").json()["profiles"]) == 2
    monkeypatch.setenv("PIGEON_MAX_LIVE_PROFILES", "3")  # upgrading lets one more in
    assert app.post("/api/profiles", json={"name": "extra"}).status_code == 200


def test_running_browsers_are_capped_at_the_allowance(monkeypatch):
    from pigeon import allowance
    monkeypatch.setenv("PIGEON_MAX_LIVE_PROFILES", "2")
    assert allowance.refusal("running", 1) is None
    assert allowance.refusal("running", 2) is not None
    assert "2 are running" in allowance.refusal("running", 2)
    monkeypatch.delenv("PIGEON_MAX_LIVE_PROFILES")
    monkeypatch.setattr(lc, "load_config", lambda: {"browsers": 4})
    assert allowance.browsers() == 4
    monkeypatch.setattr(lc, "load_config", lambda: {})
    assert allowance.browsers() == 2


def test_status_says_whether_the_extension_is_required(app, monkeypatch):
    assert app.get("/api/extension").json()["required"] is True
    monkeypatch.setenv("PIGEON_EXTENSION_GATE", "off")
    st = app.get("/api/extension").json()
    assert st["required"] is False and st["installed"] is False  # the truth about the install, plus "nothing is blocked on it"


class EntryPage:
    """A page that records where it is sent. Its search box and results are absent, so entry can only fail: the test is what it tried."""
    def __init__(self):
        self.url, self.gotos = "about:blank", []

    def goto(self, url, **kw):
        self.gotos.append(url)
        self.url = url

    def evaluate(self, *a, **kw):
        return None

    def query_selector(self, sel):
        return None


def test_reddit_is_reached_by_a_search_and_never_opened_directly():
    from pigeon.reddit_only import ENTRY_SEARCH, enter_reddit, open_start
    page = EntryPage()
    assert enter_reddit(page, sleep=lambda s: None) is False  # no search box in this fake: nothing reached Reddit
    assert page.gotos == [ENTRY_SEARCH]  # the only address typed in was the search page
    page = EntryPage()
    open_start(page, "https://www.reddit.com/r/saas/", sleep=lambda s: None)
    assert page.gotos == [ENTRY_SEARCH] and not any("reddit.com" in g for g in page.gotos)


def test_the_search_page_is_allowed_and_other_sites_are_not():
    from pigeon.reddit_only import allowed_navigation
    assert allowed_navigation("https://www.google.com/") and allowed_navigation("https://www.google.com/search?q=reddit.com")
    assert allowed_navigation("https://www.google.co.in/search?q=reddit.com")  # Google's country versions
    assert not allowed_navigation("http://www.google.com/") and not allowed_navigation("https://google.com.evil.example/")
    assert not allowed_navigation("https://duckduckgo.com/") and not allowed_navigation("https://bing.com/")
