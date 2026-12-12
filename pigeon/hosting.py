"""First-boot setup for a Loft that runs on a server (deploy/host): sign the owner in, make the team, install the Pigeon extension.

Safe to run on every start: whatever is already done is left alone. The password is only used to sign in (or sign up, for the very
first account on a fresh server); afterwards the app keeps its own token and keys in its data folder.
"""
from __future__ import annotations

import os
import time
from typing import Callable

import httpx


class SetupError(Exception):
    """Something the person has to fix (a wrong password, no extension build): the message says what."""


def _detail(r) -> str:
    try:
        d = r.json().get("detail", r.text)
    except Exception:
        d = r.text
    return str(d)[:300]


def wait_until_up(http, timeout: float = 90.0, sleep: Callable[[float], None] = time.sleep) -> dict:
    end, last = time.monotonic() + timeout, "no answer"
    while time.monotonic() < end:
        try:
            r = http.get("/api/state")
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
        except httpx.HTTPError as e:
            last = str(e)
        sleep(1.0)
    raise SetupError(f"The Loft app didn't come up within {int(timeout)}s ({last}).")


def bootstrap(http, *, server_url: str, email: str = "", password: str = "", team_name: str = "Team",
              log: Callable[[str], None] = print, wait: float = 90.0, sleep: Callable[[float], None] = time.sleep) -> dict:
    """`http` talks to the Loft app (base url, X-Pigeon: 1). Returns what it did."""
    did: list[str] = []
    st = wait_until_up(http, wait, sleep)

    if not st.get("signed_in"):
        if not (email and password):
            raise SetupError("First start: set PIGEON_OWNER_EMAIL and PIGEON_OWNER_PASSWORD (they create the owner account on this server).")
        body = {"server": server_url, "email": email, "password": password}
        r = http.post("/api/login", json=dict(body, signup=False))
        if r.status_code != 200:  # no such account yet: the first one on a fresh server needs no invite
            r2 = http.post("/api/login", json=dict(body, signup=True, name="Owner"))
            if r2.status_code != 200:
                raise SetupError(f"Couldn't sign in as {email} ({_detail(r)}) or create it ({_detail(r2)}). Is the password right?")
            did.append(f"created the owner account {email}")
        else:
            did.append(f"signed in as {email}")
        st = http.get("/api/state").json()

    # before the team: the team's starter account can only be created once the extension is installed
    ext = http.get("/api/extension").json()
    if ext.get("required", True) and not ext.get("installed"):
        r = http.post("/api/extension/install")
        if r.status_code != 200:
            raise SetupError(f"Couldn't install the Pigeon extension: {_detail(r)}")
        did.append(f"installed the Pigeon extension v{r.json().get('version')}")

    if not (st.get("me") or {}).get("teams"):
        r = http.post("/api/teams", json={"name": team_name})
        if r.status_code != 200:
            raise SetupError(f"Couldn't create the team: {_detail(r)}")
        did.append(f"created the team {team_name!r}")

    for line in did or ["already set up"]:
        log(f"host-init: {line}")
    return {"did": did, "already": not did}


def main(env: dict | None = None) -> int:
    env = os.environ if env is None else env
    app = (env.get("PIGEON_APP_URL") or "http://127.0.0.1:4410").rstrip("/")
    http = httpx.Client(base_url=app, headers={"X-Pigeon": "1"}, timeout=60.0, trust_env=False)  # the app is local: never through a proxy
    from . import analytics as an
    t0 = time.perf_counter()
    try:
        out = bootstrap(http, server_url=(env.get("PIGEON_SERVER_URL") or "http://127.0.0.1:4400").rstrip("/"),
                        email=env.get("PIGEON_OWNER_EMAIL", ""), password=env.get("PIGEON_OWNER_PASSWORD", ""),
                        team_name=env.get("PIGEON_TEAM_NAME") or "Team")
    except SetupError as e:
        an.track("host_init_finished", ok=False, error_kind="setup_error", duration_ms=int((time.perf_counter() - t0) * 1000))
        print(f"host-init: {e}", flush=True)
        return 1
    an.track("host_init_finished", ok=True, step_count=len(out["did"]), is_already=out["already"],
             duration_ms=int((time.perf_counter() - t0) * 1000))
    return 0
