"""The VS Code panel's tool catalog (vscode/media/tools.js) must match the tools `pigeon mcp` really registers, in both directions,
so a new server tool can't ship as an anonymous grey card and a renamed one can't leave a dead entry. Also runs the panel's node tests."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from pigeon import mcp as pm, mcp_server as ms

VSCODE = Path(__file__).resolve().parent.parent / "vscode"
node = pytest.mark.skipif(not shutil.which("node"), reason="node isn't installed")


def server_tools() -> set[str]:
    direct = {t.name for t in asyncio.run(ms.server.list_tools())}
    orch = {t.name for t in asyncio.run(pm.build_server(pm.Backend(base="http://127.0.0.1:4410/v1", key="k")).list_tools())}
    return direct | orch


def catalog() -> dict:
    out = subprocess.run(["node", "-e", "const T=require('./media/tools.js');"
                          "console.log(JSON.stringify(Object.fromEntries(T.names.map(n=>[n,T.catalog[n][2]]))))"],
                         cwd=VSCODE, capture_output=True, text=True, check=True).stdout
    return json.loads(out)


@node
def test_every_server_tool_has_a_card_and_every_card_has_a_tool():
    have, want = set(catalog()), server_tools()
    assert want - have == set(), f"tools with no card in vscode/media/tools.js: {sorted(want - have)}"
    assert have - want == set(), f"cards for tools the server doesn't register: {sorted(have - want)}"


@node
def test_the_tools_that_reach_other_people_are_marked_live():
    kinds = catalog()
    assert {n for n, k in kinds.items() if k == "live"} == {"send_lead", "reply_dm", "reply_engagement", "post_comment", "submit_post", "campaign_start"}
    assert {n for n, k in kinds.items() if k == "direct"} == {"send_reddit_dm", "post_reddit_comment"}


@node
def test_the_panels_own_node_tests_pass():
    r = subprocess.run(["node", "--test", "--test-timeout=30000", "test/tools.test.js", "test/fleet.test.js", "test/compose.test.js", "test/liveui.test.js"], cwd=VSCODE, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-500:]
