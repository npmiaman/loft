"""Proxies, exit IPs and Reddit accounts that must never be used again. Checked on every browser launch (engine.prepare_launch).

The list here is permanent. ~/.loft/blocked.json can add to it ({"proxies": [], "ips": [], "accounts": []}) but cannot remove from it."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from .client import HOME, PigeonError

# Old Titru1 (profile 8, u/Feeling_Advance4581) on siawaiso-in-city_chandigarh-552328: retired by Aman on 2026-12-19, never to be used.
# Its exit IP was never recorded, so the proxy number is what's blocked; Webshare can hand that number a different IP on any day.
PROXIES = {"552328"}
IPS: set[str] = set()
ACCOUNTS = {"feeling_advance4581"}

FILE = HOME / "blocked.json"


def _lists() -> tuple[set[str], set[str], set[str]]:
    px, ips, accts = set(PROXIES), set(IPS), set(ACCOUNTS)
    try:
        extra = json.loads(FILE.read_text())
        px |= {str(x).strip() for x in extra.get("proxies") or []}
        ips |= {str(x).strip() for x in extra.get("ips") or []}
        accts |= {str(x).strip().lower().removeprefix("u/") for x in extra.get("accounts") or []}
    except (OSError, ValueError, AttributeError):
        pass
    return px, ips, accts


def _proxy_ids(proxy: dict) -> set[str]:
    """The username and its trailing number (siawaiso-in-city_chandigarh-552328 -> 552328), so a re-spelled username still matches."""
    user = str(proxy.get("username") or "")
    ids = {user} if user else set()
    m = re.search(r"(\d+)$", user)
    if m:
        ids.add(m.group(1))
    server = str(proxy.get("server") or "")
    m = re.search(r"//([^:@/]+)(?::[^@/]*)?@", server)  # a username written into the server URL
    if m:
        ids.add(m.group(1))
        n = re.search(r"(\d+)$", m.group(1))
        if n:
            ids.add(n.group(1))
    return ids


def check_proxy(proxy: Optional[dict]) -> None:
    if not proxy:
        return
    hit = _proxy_ids(proxy) & _lists()[0]
    if hit:
        raise PigeonError(403, f"proxy {sorted(hit)[0]} is blocked for good (pigeon/blocked.py); give this profile another proxy")


def check_ip(ip: str) -> None:
    if ip and ip.strip() in _lists()[1]:
        raise PigeonError(403, f"exit IP {ip} is blocked for good (pigeon/blocked.py); this proxy must not be used")


def check_account(user_data_dir: Path) -> None:
    """Refuse a profile whose saved Reddit username is blocked."""
    try:
        data = json.loads((Path(user_data_dir) / "pigeon.json").read_text())
    except (OSError, ValueError):
        return
    user = str((data.get("settings") or {}).get("my_username") or "").strip().lower().removeprefix("u/")
    if user and user in _lists()[2]:
        raise PigeonError(403, f"Reddit account u/{user} is blocked for good (pigeon/blocked.py); this profile must not be opened")
