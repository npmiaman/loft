"""profile_delete: Claude can remove old browser profiles, but only with the profile's exact name typed back, never while it is open,
and it wipes the session from disk (Loft's own delete only marks the profile deleted on the team server)."""
import httpx
import pytest

from pigeon import control
from pigeon.mcp import Backend


@pytest.fixture
def setup(tmp_path):
    calls = []
    profiles = [{"id": 8, "name": "Reddit 1", "os": "mac", "running": None}, {"id": 9, "name": "In use", "os": "mac", "running": {"by": "Aman"}}]

    def handler(r):
        calls.append((r.method, r.url.path))
        if r.method == "GET":
            return httpx.Response(200, json=profiles)
        return httpx.Response(200, json={"ok": True})
    folder = tmp_path / "8"
    (folder / "data").mkdir(parents=True)
    (folder / "data" / "cookies.sqlite").write_text("session")
    b = Backend(base="http://127.0.0.1:4410/v1", key="k", transport=httpx.MockTransport(handler), home=tmp_path)
    return b, calls, folder


def deletes(calls):
    return [c for c in calls if c[0] == "DELETE"]


def test_without_the_exact_name_nothing_is_deleted(setup):
    b, calls, folder = setup
    for confirm in ("", "reddit 1", "Reddit", "8"):
        with pytest.raises(RuntimeError, match=r"can't be undone.*confirm='Reddit 1'"):
            b.profile_delete(8, confirm)
    assert deletes(calls) == [] and (folder / "data" / "cookies.sqlite").exists()


def test_with_the_name_it_is_removed_from_the_team_and_its_session_wiped(setup):
    b, calls, folder = setup
    out = b.profile_delete(8, " Reddit 1 ")
    assert deletes(calls) == [("DELETE", "/v1/profiles/8")]
    assert out["deleted"] == {"id": 8, "name": "Reddit 1"} and out["wiped_local_session"] == str(folder) and not folder.exists()


def test_an_open_profile_is_never_deleted(setup, tmp_path):
    b, calls, _ = setup
    with pytest.raises(RuntimeError, match=r"is open.*profile_stop\(9\)"):
        b.profile_delete(9, "In use")
    ctl = control.SessionControl(8, home=tmp_path)  # a live session for 8 on this machine
    ctl.start()
    try:
        with pytest.raises(RuntimeError, match="is open"):
            b.profile_delete(8, "Reddit 1")
    finally:
        ctl.close()
    assert deletes(calls) == []


def test_an_unknown_profile_says_so(setup):
    b, calls, _ = setup
    with pytest.raises(RuntimeError, match="No profile 99"):
        b.profile_delete(99, "x")


def test_a_profile_with_no_session_on_this_machine_still_goes(setup, tmp_path):
    b, calls, folder = setup
    import shutil
    shutil.rmtree(folder)
    out = b.profile_delete(8, "Reddit 1")
    assert out["wiped_local_session"] is None and "no session was stored" in out["note"] and deletes(calls)
