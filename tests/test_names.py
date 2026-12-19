"""Profiles by name: every command and MCP tool that takes a profile id also takes the profile's name."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from pigeon import mcp as pm
from pigeon import names
from pigeon.cli import _names_to_ids, build_parser

PROFS = [dict(id=8, name="Titru1"), dict(id=5, name="Leap1"), dict(id=6, name="Leap2"), dict(id=10, name="Client Demo")]


def test_ids_names_and_loose_spellings():
    assert names.resolve(8, PROFS) == 8 and names.resolve("8", PROFS) == 8 and names.resolve("#8", []) == 8
    assert names.resolve("Titru1", PROFS) == 8 and names.resolve("titru1", PROFS) == 8 and names.resolve("titru 1", PROFS) == 8
    assert names.resolve("client-demo", PROFS) == 10 and names.resolve("  Client Demo ", PROFS) == 10


def test_never_guesses():
    with pytest.raises(names.NoSuchProfile, match="Did you mean Leap1 or Leap2"):
        names.resolve("Leap", PROFS)  # a partial name never picks one
    with pytest.raises(names.NoSuchProfile, match="Profiles: Client Demo, Leap1"):
        names.resolve("Nope", PROFS)
    with pytest.raises(names.NoSuchProfile, match="2 profiles are called"):
        names.resolve("Twin", PROFS + [dict(id=1, name="Twin"), dict(id=2, name="Twin")])
    with pytest.raises(names.NoSuchProfile):
        names.resolve(True, PROFS)


def test_exact_name_wins_over_a_looser_one():
    profs = [dict(id=1, name="leap1"), dict(id=2, name="Leap1")]
    assert names.resolve("Leap1", profs) == 2 and names.resolve("leap1", profs) == 1


def test_cli_takes_names_and_only_lists_profiles_when_it_must():
    calls = []
    c = SimpleNamespace(profiles=lambda tid: calls.append(tid) or PROFS)
    args = build_parser().parse_args(["run", "Titru1"])
    _names_to_ids(args, c, {"team": 1})
    assert args.id == 8 and calls == [1]
    args = build_parser().parse_args(["run", "8"])
    _names_to_ids(args, c, {"team": 1})
    assert args.id == 8 and calls == [1]  # an id needs no lookup
    args = build_parser().parse_args(["agent", "run-all", "Leap1", "6", "titru 1"])
    _names_to_ids(args, c, {"team": 1})
    assert args.ids == [5, 6, 8]
    with pytest.raises(SystemExit, match="Did you mean"):
        _names_to_ids(build_parser().parse_args(["rm", "Leap"]), c, {"team": 1})


def test_every_profile_tool_takes_a_name():
    class B(pm.Backend):
        def profiles(self):
            return PROFS

        def op(self, pid, name, args=None):
            return {"pid": pid}

    srv = pm.build_server(B(base="http://127.0.0.1:4410/v1", key="k"))
    tools = asyncio.run(srv.list_tools())
    takes = [t for t in tools if {"id", "ids"} & set(t.input_schema.get("properties") or {})]
    assert len(takes) > 30
    for t in takes:
        for k in {"id", "ids"} & set(t.input_schema["properties"]):
            assert '"string"' in json.dumps(t.input_schema["properties"][k]), t.name
    for ref in ("Titru1", "titru 1", 8, "8"):
        out = asyncio.run(srv.call_tool("community_status", {"id": ref}))
        assert '"pid": 8' in out.content[0].text, ref
    with pytest.raises(Exception, match="Did you mean Leap1 or Leap2"):
        asyncio.run(srv.call_tool("community_status", {"id": "Leap"}))
