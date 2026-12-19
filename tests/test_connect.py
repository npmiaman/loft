"""Pigeon in someone's own Claude, everything on their own machine: `pigeon setup`, `pigeon connect-claude`, and the MCP starting Loft by itself."""
import json
import os
import signal
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from pigeon import connect, mcp as pm


# ---- Claude Desktop's config ----
def test_adds_pigeon_and_keeps_everything_else(tmp_path):
    p = tmp_path / "Claude" / "claude_desktop_config.json"
    p.parent.mkdir()
    p.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
    out = connect.add_to_claude_desktop(p, ["/py", "-m", "pigeon.cli"], ["mcp"])
    cfg = json.loads(p.read_text())
    assert "added" in out and cfg["theme"] == "dark" and cfg["mcpServers"]["other"] == {"command": "x"}
    assert cfg["mcpServers"]["pigeon"] == {"command": "/py", "args": ["-m", "pigeon.cli", "mcp"]}
    assert json.loads((p.parent / "claude_desktop_config.json.pigeon-backup").read_text())["mcpServers"] == {"other": {"command": "x"}}


def test_running_it_again_changes_nothing_and_a_new_command_replaces_the_old(tmp_path):
    p = tmp_path / "c.json"
    connect.add_to_claude_desktop(p, ["/py"], ["mcp"])
    assert connect.add_to_claude_desktop(p, ["/py"], ["mcp"]) == "Claude Desktop: already set up"
    connect.add_to_claude_desktop(p, ["/py"], ["mcp", "--no-send"])
    assert json.loads(p.read_text())["mcpServers"]["pigeon"]["args"] == ["mcp", "--no-send"]


def test_a_broken_config_is_left_alone(tmp_path):
    p = tmp_path / "c.json"
    p.write_text("{not json")
    assert "isn't valid JSON" in connect.add_to_claude_desktop(p, ["/py"], ["mcp"]) and p.read_text() == "{not json"


def test_config_locations():
    assert connect.desktop_config_path("Darwin", Path("/Users/a")) == Path("/Users/a/Library/Application Support/Claude/claude_desktop_config.json")
    assert connect.desktop_config_path("Windows", Path("C:/u"), {"APPDATA": "C:/u/AppData/Roaming"}) == Path("C:/u/AppData/Roaming/Claude/claude_desktop_config.json")
    assert connect.desktop_config_path("Linux", Path("/home/a")) is None


# ---- Claude Code ----
def test_claude_code_gets_a_user_scoped_server_and_an_old_one_is_replaced():
    calls = []
    run = lambda a, **k: (calls.append(a), SimpleNamespace(returncode=0, stdout="", stderr=""))[1]
    out = connect.add_to_claude_code(["/py", "-m", "pigeon.cli"], ["mcp"], run=run, claude="/bin/claude")
    assert "added" in out
    assert calls == [["/bin/claude", "mcp", "remove", "pigeon", "--scope", "user"],
                     ["/bin/claude", "mcp", "add", "--scope", "user", "pigeon", "--", "/py", "-m", "pigeon.cli", "mcp"]]


def test_no_claude_code_or_a_failure_is_said_plainly(monkeypatch):
    monkeypatch.setattr(connect.shutil, "which", lambda n: None)
    assert "not found" in connect.add_to_claude_code(["/py"], ["mcp"])
    run = lambda a, **k: SimpleNamespace(returncode=1, stdout="", stderr="boom")
    assert "couldn't add Pigeon (boom)" in connect.add_to_claude_code(["/py"], ["mcp"], run=run, claude="/c")


def test_the_registered_command_works_from_anywhere():
    cmd = connect.pigeon_command()
    assert Path(cmd[0]).is_absolute()
    assert connect.mcp_args(no_send=True) == ["mcp", "--no-send"]


# ---- pigeon setup ----
def test_setup_does_each_step_and_keeps_going_past_a_failure(monkeypatch, tmp_path):
    from pigeon import desktop, extension
    import pigeon.client as lc
    monkeypatch.setattr(desktop, "browser_installed", lambda: True)
    monkeypatch.setattr(extension, "status", lambda: {"installed": False})
    monkeypatch.setattr(extension, "install", lambda: {"installed": True, "version": "1.2.3"})
    monkeypatch.setattr(lc, "load_config", lambda: {})  # not signed in
    monkeypatch.setattr(connect, "connect_claude", lambda *a, **k: ["Claude Code: added Pigeon (check with /mcp)", "Claude Desktop: already set up"])
    lines = []
    code = connect.setup(log=lines.append)
    text = "\n".join(lines)
    assert code == 1  # one thing needs the person
    assert "✓ browser" in text and "✓ extension: the Pigeon extension v1.2.3" in text and "✗ account: not signed in" in text and "pigeon setup --server" in text
    assert "✓ Claude Code: added" in text and "✓ Claude Desktop: already set up" in text and "list my Pigeon profiles" in text


def test_setup_downloads_the_browser_when_missing(monkeypatch):
    from pigeon import desktop, extension
    import pigeon.client as lc
    have = {"v": False}
    monkeypatch.setattr(desktop, "browser_installed", lambda: have["v"])
    monkeypatch.setattr(extension, "status", lambda: {"installed": True, "version": "1"})
    monkeypatch.setattr(lc, "load_config", lambda: {"token": "t", "server": "https://p.example"})
    monkeypatch.setattr(connect, "ensure_team", lambda name="My team": None)  # already in a team
    monkeypatch.setattr(connect, "connect_claude", lambda *a, **k: [])
    ran = []
    def run(cmd, **k):
        ran.append(cmd)
        have["v"] = True
        return SimpleNamespace(returncode=0)
    lines = []
    assert connect.setup(log=lines.append, run=run) == 0
    assert ran and ran[0][-1] == "fetch-browser" and "✓ browser: Camoufox installed" in lines


# ---- the MCP starts Loft by itself ----
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


FAKE_APP = """
import http.server, json, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = json.dumps([{"id": 1, "name": "acct", "os": "mac", "running": False}]).encode()
        self.send_response(200); self.send_header("content-type", "application/json"); self.send_header("content-length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port") + 1])), H).serve_forever()
"""


@pytest.fixture
def autostart(tmp_path, monkeypatch):
    import pigeon.client as lc
    import pigeon.desktop as desk
    script = tmp_path / "fake_app.py"
    script.write_text(FAKE_APP)
    started = []
    monkeypatch.setattr(desk, "self_cmd", lambda *a: (started.append(a), [sys.executable, str(script), *a])[1])
    monkeypatch.setattr(lc, "HOME", tmp_path / "home")
    for k in ("PIGEON_HOSTED", "PIGEON_AUTOSTART_APP", "PIGEON_API_BASE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PIGEON_APP_START_WAIT", "15")
    port = free_port()
    yield SimpleNamespace(started=started, port=port, base=f"http://127.0.0.1:{port}/v1", home=tmp_path / "home")
    for line in os.popen(f"lsof -ti tcp:{port}").read().split():
        try:
            os.kill(int(line), signal.SIGKILL)
        except (ProcessLookupError, ValueError):
            pass


def test_if_loft_isnt_running_the_mcp_starts_it_in_the_background_once(autostart):
    b = pm.Backend(base=autostart.base, key="k")
    assert b.profiles()[0]["name"] == "acct"
    assert autostart.started == [("app", "--no-window", "--port", str(autostart.port))]
    assert b.profiles()[0]["name"] == "acct" and len(autostart.started) == 1  # already up: not started again
    assert (autostart.home / "app.log").exists()  # its output goes to a file, never to the MCP's stdout


def test_it_never_starts_loft_on_a_server_or_when_turned_off(autostart, monkeypatch):
    monkeypatch.setenv("PIGEON_AUTOSTART_APP", "0")
    with pytest.raises(RuntimeError, match="couldn't be started"):
        pm.Backend(base=autostart.base, key="k").profiles()
    monkeypatch.delenv("PIGEON_AUTOSTART_APP")
    monkeypatch.setenv("PIGEON_HOSTED", "1")
    with pytest.raises(RuntimeError, match="couldn't be started"):
        pm.Backend(base=autostart.base, key="k").profiles()
    assert autostart.started == []


def test_a_remote_base_url_is_never_started_locally(autostart):
    with pytest.raises(RuntimeError):
        pm.Backend(base="http://app/v1", key="k", transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("x")))).profiles()
    assert autostart.started == []


# ---- signing in from setup, against a real team server ----
@pytest.fixture
def fresh_home(tmp_path, monkeypatch, server):
    import pigeon.client as lc
    monkeypatch.setattr(lc, "HOME", tmp_path / "home")
    monkeypatch.setattr(lc, "CONFIG", tmp_path / "home" / "config.json")
    from pigeon import desktop, extension
    monkeypatch.setattr(desktop, "browser_installed", lambda: True)
    monkeypatch.setattr(extension, "status", lambda: {"installed": True, "version": "1"})
    monkeypatch.setattr(connect, "connect_claude", lambda *a, **k: ["Claude Code: added Pigeon"])
    return server


def run_setup(server, **kw):
    lines = []
    code = connect.setup(server=server, log=lines.append, **kw)
    return code, "\n".join(lines)


def test_a_new_person_signs_up_and_gets_their_own_team(fresh_home):
    import pigeon.client as lc
    code, out = run_setup(fresh_home, email="solo@x.io", password="password1", register=True, team_name="Solo Co")
    assert code == 0, out
    assert "✓ account: created and signed in as solo@x.io" in out and "✓ team: created 'Solo Co'" in out
    assert out.count("✓ account") == 1
    cfg = lc.load_config()
    teams = lc.Client(persist=True).me()["teams"]
    assert [t["name"] for t in teams] == ["Solo Co"] and cfg["team"] == teams[0]["id"]


def test_running_setup_again_creates_no_second_team(fresh_home):
    import pigeon.client as lc
    run_setup(fresh_home, email="solo@x.io", password="password1", register=True)
    code, out = run_setup(fresh_home)
    assert code == 0 and "✓ account: signed in to" in out and "team: created" not in out
    assert len(lc.Client(persist=True).me()["teams"]) == 1


def test_someone_invited_joins_that_team_and_none_is_made(fresh_home):
    import pigeon.client as lc
    owner = lc.Client(server=fresh_home, token="")
    owner.register("owner@x.io", "password1")
    tid = owner.create_team("Agency")["id"]
    invite = owner.invite(tid)["code"]
    code, out = run_setup(fresh_home, email="new@x.io", password="password1", register=True, invite=invite)
    assert code == 0, out
    assert "team: created" not in out
    assert [t["name"] for t in lc.Client(persist=True).me()["teams"]] == ["Agency"] and lc.load_config()["team"] == tid


def test_a_wrong_password_is_said_plainly_and_nothing_is_saved(fresh_home):
    import pigeon.client as lc
    lc.Client(server=fresh_home, token="").register("solo@x.io", "password1")
    code, out = run_setup(fresh_home, email="solo@x.io", password="wrong-one")
    assert code == 1 and "✗ account: couldn't sign in as solo@x.io" in out
    assert not lc.load_config().get("token")


def test_the_password_is_asked_for_when_not_given(fresh_home):
    asked = []
    code, out = run_setup(fresh_home, email="solo@x.io", register=True, ask_password=lambda p: (asked.append(p), "password1")[1])
    assert code == 0 and asked == ["Pigeon password for solo@x.io: "]


# ---- a hosted server waiting for someone's own browsers (pigeon bridge) ----
def test_a_server_with_no_browser_connected_says_to_run_bridge_not_to_start_loft(autostart, monkeypatch):
    from pigeon.relay import RelayHub
    monkeypatch.setenv("PIGEON_HOSTED", "1")
    b = pm.Backend(base=autostart.base, key="k", relay=RelayHub())  # relay mode "auto", nobody connected yet, no Loft on the server
    with pytest.raises(RuntimeError, match="pigeon bridge") as e:
        b.profiles()
    assert "pigeon app --no-window" not in str(e.value)
    assert autostart.started == []  # and nothing was started on the server


def test_on_your_own_computer_a_relay_never_blocks_the_automatic_start(autostart):
    b = pm.Backend(base=autostart.base, key="k")  # plain `pigeon mcp`: no relay at all
    assert b.profiles()[0]["name"] == "acct" and len(autostart.started) == 1
