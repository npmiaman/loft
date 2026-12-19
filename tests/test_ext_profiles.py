"""The Pigeon extension deleting old profiles from inside a Loft browser (/ext/*): its own narrow key from loft.json, extension pages only,
the exact name to confirm, never an open profile, and the session wiped from disk."""
import json

import pytest
from fastapi.testclient import TestClient

import pigeon.client as lc
import pigeon.engine as le
from pigeon import extension
from pigeon.desktop import make_app
from tests.conftest import FP

ORIGIN = "moz-extension://1234-abcd"


@pytest.fixture
def app(tmp_path, monkeypatch, server):
    monkeypatch.setattr(lc, "HOME", tmp_path / "home")
    monkeypatch.setattr(lc, "CONFIG", tmp_path / "home" / "config.json")
    monkeypatch.setattr(le, "PROFILES", tmp_path / "home" / "profiles")
    import pigeon.control as ctl
    monkeypatch.setattr(ctl, "PROFILES", tmp_path / "home" / "profiles")  # not this machine's real sessions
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
    marker = json.loads((tmp_path / "installed" / "loft.json").read_text())
    ids = {p["name"]: p["id"] for p in [t.post("/api/profiles", json={"name": n}).json() for n in ("Old test", "Keep me")]}
    (le.PROFILES / str(ids["Old test"]) / "data").mkdir(parents=True)
    (le.PROFILES / str(ids["Old test"]) / "data" / "cookies.sqlite").write_text("session")
    return t, marker, ids


def ext(t, marker, method, path, body=None, **headers):
    h = {"Origin": ORIGIN, "X-Pigeon-Ext": marker["token"], **headers}
    return t.request(method, path, json=body, headers=h)


def test_install_tells_the_extension_where_loft_is_and_gives_it_its_own_key(app):
    t, marker, _ = app
    assert marker["loft"] is True and marker["app"] == "http://127.0.0.1:4410" and marker["token"].startswith("pext_")
    assert marker["token"] != t.get("/api/apikey").json()["key"]  # not Loft's main API key


def test_it_lists_the_teams_profiles(app):
    t, marker, ids = app
    r = ext(t, marker, "GET", "/ext/profiles")
    assert r.status_code == 200 and {p["name"] for p in r.json()} >= {"Old test", "Keep me"}
    assert r.headers["access-control-allow-origin"] == ORIGIN


def test_deleting_needs_the_exact_name_then_removes_it_and_wipes_its_session(app):
    t, marker, ids = app
    pid = ids["Old test"]
    r = ext(t, marker, "POST", f"/ext/profiles/{pid}/delete", {"confirm": "old test"})
    assert r.status_code == 400 and "Type the profile's name (Old test)" in r.json()["detail"]
    assert (le.PROFILES / str(pid)).exists()
    r = ext(t, marker, "POST", f"/ext/profiles/{pid}/delete", {"confirm": "Old test"})
    assert r.status_code == 200 and r.json()["wiped_local_session"] is True
    assert not (le.PROFILES / str(pid)).exists()
    names = [p["name"] for p in ext(t, marker, "GET", "/ext/profiles").json()]
    assert "Old test" not in names and "Keep me" in names


def test_an_open_profile_is_never_deleted(app, monkeypatch):
    from pigeon import control
    t, marker, ids = app
    monkeypatch.setattr(control, "is_live", lambda pid, home=None: pid == ids["Keep me"])
    r = ext(t, marker, "POST", f"/ext/profiles/{ids['Keep me']}/delete", {"confirm": "Keep me"})
    assert r.status_code == 409 and "is open" in r.json()["detail"]


def test_the_key_is_required_and_web_pages_are_turned_away(app):
    t, marker, ids = app
    assert t.get("/ext/profiles", headers={"Origin": ORIGIN}).status_code == 401
    assert ext(t, marker, "GET", "/ext/profiles", **{"X-Pigeon-Ext": "pext_wrong"}).status_code == 401
    assert ext(t, marker, "GET", "/ext/profiles", Origin="https://www.reddit.com").status_code == 403
    # Loft's main API key doesn't open /ext, and the extension's key doesn't open /v1
    assert t.get("/ext/profiles", headers={"Origin": ORIGIN, "X-Pigeon-Ext": t.get("/api/apikey").json()["key"]}).status_code == 401
    assert t.get("/v1/profiles", headers={"X-API-Key": marker["token"]}).status_code == 401


def test_the_browser_preflight_is_answered_for_extension_pages(app):
    t, marker, _ = app
    r = t.options("/ext/profiles/1/delete", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST",
                                                     "Access-Control-Request-Headers": "content-type,x-pigeon-ext"})
    assert r.status_code == 204 and r.headers["access-control-allow-origin"] == ORIGIN and "X-Pigeon-Ext" in r.headers["access-control-allow-headers"]


def test_each_install_gets_a_new_build_and_running_copies_are_seen(app, tmp_path):
    t, marker, _ = app
    first = marker["build"]
    assert ext(t, marker, "GET", "/ext/build").json() == {"build": first}
    t.post("/api/extension/install")
    second = json.loads((tmp_path / "installed" / "loft.json").read_text())["build"]
    assert second != first and ext(t, marker, "GET", "/ext/build").json() == {"build": second}  # what an old copy compares itself with
    ext(t, marker, "GET", "/ext/build", **{"X-Pigeon-Build": first})
    status = t.get("/v1/extension", headers={"X-API-Key": t.get("/api/apikey").json()["key"]}).json()
    assert status["build"] == second and first in status["running_builds"]
