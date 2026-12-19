"""Profiles by name: every command and tool that takes a profile id also takes its name ("Titru1"), so nobody has to remember
that Titru1 is 8. Ids stay the real key underneath (the server, saved versions and folders all use them); this only translates.

A number is always read as an id. A name matches exactly, then ignoring case, then ignoring case, spaces, dashes and underscores
("titru 1" finds "Titru1"). Never a partial match: "Leap" must not quietly pick Leap1 over Leap2."""
from __future__ import annotations

import re


class NoSuchProfile(LookupError):
    pass


def _loose(s: str) -> str:
    return re.sub(r"[\s_-]+", "", s).casefold()


def resolve(ref, profiles: list[dict]) -> int:
    """The id of the profile `ref` names (an id, a digit string, or a name). Raises NoSuchProfile with the choices."""
    if isinstance(ref, bool):
        raise NoSuchProfile(f"not a profile: {ref!r}")
    if isinstance(ref, int):
        return ref
    s = str(ref).strip()
    if re.fullmatch(r"#?\d+", s):
        return int(s.lstrip("#"))
    for same in (lambda n: n == s, lambda n: n.casefold() == s.casefold(), lambda n: _loose(n) == _loose(s)):
        hits = [p for p in profiles if same(p.get("name") or "")]
        if len(hits) == 1:
            return hits[0]["id"]
        if len(hits) > 1:
            raise NoSuchProfile(f"{len(hits)} profiles are called {s!r} (ids {', '.join(str(p['id']) for p in hits)}): use the id, or rename one")
    names = ", ".join(sorted(p.get("name") or str(p["id"]) for p in profiles)) or "none"
    near = [p["name"] for p in profiles if _loose(s) and _loose(s) in _loose(p.get("name") or "")]
    raise NoSuchProfile(f"no profile called {s!r}." + (f" Did you mean {' or '.join(near)}?" if near else "") + f" Profiles: {names}")


def needs_lookup(*refs) -> bool:
    """True if any ref is a name (so the profile list has to be fetched)."""
    flat = [x for r in refs for x in (r if isinstance(r, (list, tuple)) else [r])]
    return any(isinstance(x, str) and not re.fullmatch(r"\s*#?\d+\s*", x) for x in flat if x is not None)
