"""NestCRM's published calendar, turned into each account's evening sessions. Runs inside the Pigeon app, beside the cadence.

NestCRM is where the person plans what goes out (comments, replies to other people's comments, posts, DMs), for which of our
Reddit accounts, on which day; nothing reaches the agents until they press Publish there. This side polls the published snapshot,
keeps a local queue (calendar-queue.json), and hands each account's items to that account's own browser in one session.

When: the calendar fixes the day, never the hour. Each account goes out at a random moment of the EVENING in its own country (the
country of its proxy; no country, or no proxy, means India), drawn per account and day so asking twice gives the same answer. An
item whose evening is already over when it arrives goes the next evening; so does one the agent couldn't send now (a cap, a pause).
How many browsers run at once is the scheduler's business (autostart.py: at most MAX_OPEN across cadence and calendar).

Snapshot rules: an item missing from the latest snapshot was cancelled or edited away, so a queued copy is dropped; a changed item
replaces its queued copy. Every item is reported back exactly once, when it went out or can't. All I/O is injected: tested with fakes."""
from __future__ import annotations

import json
import os
import random
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from .agent.cadence import COUNTRY_ZONES

DEFAULT_URL = "https://nestcrm-six.vercel.app"
POLL_EVERY = 300  # seconds between two reads of the published calendar
EVENING = (17 * 60, 22 * 60 + 30)  # minutes after local midnight: when people there are off work and online
HOME_COUNTRY = "IN"
MAX_TRIES = 3  # sessions an item may be handed to (opened, cut off) before it is given up as failed
FIELDS = ("kind", "account", "day", "target_url", "sub", "title", "body", "username")


# ------------------------------------------------------------ config and the two NestCRM calls
def config(env: dict | None = None, home: Path | None = None) -> dict:
    """{url, token}: NESTCRM_URL/NESTCRM_TOKEN, else config.json's "nestcrm" block. token "" = not set up."""
    env = os.environ if env is None else env
    cfg: dict = {}
    try:
        from .client import HOME
        cfg = json.loads(((home or HOME) / "config.json").read_text()).get("nestcrm") or {}
    except Exception:
        pass
    return dict(url=(env.get("NESTCRM_URL") or cfg.get("url") or DEFAULT_URL).rstrip("/"),
                token=env.get("NESTCRM_TOKEN") or cfg.get("token") or "")


def http_fetch(cfg: dict) -> Callable[[], list]:
    def fetch() -> list:
        import httpx
        r = httpx.get(f"{cfg['url']}/api/v1/calendar/published", headers={"Authorization": f"Bearer {cfg['token']}"}, timeout=30)
        r.raise_for_status()
        return r.json()
    return fetch


def http_report(cfg: dict) -> Callable[[dict], None]:
    def report(body: dict) -> None:
        import httpx
        r = httpx.post(f"{cfg['url']}/api/v1/calendar/report", json=body, headers={"Authorization": f"Bearer {cfg['token']}"}, timeout=30)
        r.raise_for_status()
    return report


# ------------------------------------------------------------ when
def country_from_proxy(proxy: dict | None) -> str:
    """Two-letter country from a proxy username like siawaiso-CA-552353 or siawaiso-ae-city_dubai-552329; HOME_COUNTRY otherwise."""
    user = (proxy or {}).get("username") or ""
    for part in user.split("-")[1:]:
        if re.fullmatch(r"[A-Za-z]{2}", part) and part.upper() in COUNTRY_ZONES:
            return part.upper()
    return HOME_COUNTRY


def evening(pid: int, day: str, country: str) -> tuple[float, float]:
    """(this account's moment on that day, the end of that evening), as timestamps. Seeded per account and day."""
    z = ZoneInfo(COUNTRY_ZONES.get(country.upper(), COUNTRY_ZONES[HOME_COUNTRY]))
    midnight = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=z)
    minute = random.Random(f"calendar:{pid}:{day}").uniform(*EVENING)
    return (midnight + timedelta(minutes=minute)).timestamp(), (midnight + timedelta(minutes=EVENING[1])).timestamp()


def run_at(pid: int, day: str, country: str, now: float) -> float:
    """When to send an item planned for `day`: that day's evening moment; right away if the moment passed but the evening lasts;
    the next evening if that one is over (or the day is past)."""
    z = ZoneInfo(COUNTRY_ZONES.get(country.upper(), COUNTRY_ZONES[HOME_COUNTRY]))
    today = datetime.fromtimestamp(now, z).strftime("%Y-%m-%d")
    d = max(day, today)
    while True:
        at, end = evening(pid, d, country)
        if now < end:
            return max(at, now)
        d = (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")


# ------------------------------------------------------------ the queue
class Calendar:
    def __init__(self, *, path: Path, fetch: Callable[[], list], report: Callable[[dict], None],
                 account_pid: Callable[[str], int | None], country: Callable[[int], str],
                 now: Callable[[], float] = time.time, log: Callable[[str], None] = print):
        self.path, self.fetch, self.report, self.account_pid, self.country = path, fetch, report, account_pid, country
        self.now, self.log = now, log
        self.last_poll = 0.0

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {"items": {}}

    def _write(self, q: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(q, indent=1))
        tmp.replace(self.path)

    def _plan(self, it: dict) -> None:
        it["run_at"] = run_at(it["pid"], it["day"], self.country(it["pid"]), self.now())

    # ---- reading the published snapshot
    def poll(self, force: bool = False) -> None:
        if not force and self.now() - self.last_poll < POLL_EVERY:
            return
        self.last_poll = self.now()
        snap = self.fetch()  # raises when NestCRM can't be read: then nothing changes here
        q = self._read()
        items = q.setdefault("items", {})
        seen: set[str] = set()
        for org in snap or []:
            for raw in org.get("items") or []:
                iid = str(raw["id"])
                seen.add(iid)
                new = {k: raw.get(k) for k in FIELDS} | dict(id=raw["id"], org_id=org.get("org_id"), org=org.get("org"))
                new["day"] = new["day"] or (raw.get("at") or "")[:10]
                cur = items.get(iid)
                if cur and cur["state"] != "queued":  # sending, sent or given up: the snapshot can't change it any more
                    continue
                if cur and all(cur.get(k) == new.get(k) for k in FIELDS):
                    continue
                pid = self.account_pid(new.get("account") or "")
                if pid is None:
                    items[iid] = {**new, "state": "failed", "reported": False,
                                  "error": f"no Pigeon agent is signed in as u/{new.get('account')}"}
                    continue
                items[iid] = {**new, "pid": pid, "state": "queued", "tries": (cur or {}).get("tries", 0), "reported": False}
                self._plan(items[iid])
                self.log(f"calendar: {'updated' if cur else 'queued'} {new['kind']} #{iid} for u/{new['account']} "
                         f"(profile {pid}) at {time.strftime('%Y-%m-%d %H:%M', time.localtime(items[iid]['run_at']))}")
        for iid in [i for i, it in items.items() if it["state"] == "queued" and i not in seen]:
            self.log(f"calendar: #{iid} is no longer published; dropped")
            del items[iid]
        old = self.now() - 30 * 86400
        for iid in [i for i, it in items.items() if it.get("reported") and it.get("ended", self.now()) < old]:
            del items[iid]
        self._write(q)
        self.flush()

    # ---- handing items to the scheduler
    def due(self) -> list[int]:
        """Accounts with an item whose moment has come."""
        now = self.now()
        return sorted({it["pid"] for it in self._read()["items"].values() if it["state"] == "queued" and it["run_at"] <= now})

    def take(self, pid: int) -> list[dict]:
        """This account's due items, marked as being sent. What the browser job gets."""
        q, now = self._read(), self.now()
        out = []
        for it in q["items"].values():
            if it["state"] == "queued" and it["pid"] == pid and it["run_at"] <= now:
                it.update(state="sending", tries=it.get("tries", 0) + 1, since=now)
                out.append({k: it.get(k) for k in ("id", *FIELDS)})
        self._write(q)
        return out

    def finish(self, pid: int, results: list[dict]) -> None:
        """What the browser job said, per item. Items it said nothing about go back to the queue."""
        q, now = self._read(), self.now()
        by = {str(r.get("id")): r for r in results or []}
        for iid, it in q["items"].items():
            if it["state"] != "sending" or it["pid"] != pid:
                continue
            r = by.get(iid) or dict(status="retry", error="no result from the browser")
            gap = re.search(r"leave at least (\d+) min between", r.get("error") or "")
            if r["status"] in ("done", "failed"):
                it.update(state=r["status"], url=r.get("url", ""), error=r.get("error", ""), ended=now, reported=False)
            elif gap:  # the playbook's spacing after the comment just posted: the item isn't at fault, so later today, and the try doesn't count
                it.update(state="queued", error=r["error"], tries=max(0, it["tries"] - 1),
                          run_at=now + (int(gap.group(1)) + random.uniform(10, 30)) * 60)
                self.log(f"calendar: #{iid} waits for the gap between comments; at {time.strftime('%H:%M', time.localtime(it['run_at']))}")
            elif it["tries"] >= MAX_TRIES:
                it.update(state="failed", error=f"gave up after {it['tries']} sessions: {r.get('error', '')}", ended=now, reported=False)
            else:
                tomorrow = (datetime.fromtimestamp(now, ZoneInfo(COUNTRY_ZONES.get(self.country(pid), COUNTRY_ZONES[HOME_COUNTRY])))
                            + timedelta(days=1)).strftime("%Y-%m-%d")
                it.update(state="queued", error=r.get("error", ""), run_at=run_at(pid, tomorrow, self.country(pid), now))
                self.log(f"calendar: #{iid} not sent now ({r.get('error', '')}); next evening")
        self._write(q)
        self.flush()

    def abort(self, pid: int, why: str) -> None:
        """The session never ran (browser didn't open, wrong proxy): its items wait for another try."""
        self.finish(pid, [dict(id=it["id"], status="retry", error=why)
                          for it in self._read()["items"].values() if it["state"] == "sending" and it["pid"] == pid])

    def recover(self) -> None:
        """After an app restart nothing is being sent: items left 'sending' go back to the queue (calendar-done.json in the
        account's own state keeps one that did go out from going twice)."""
        q = self._read()
        for it in q["items"].values():
            if it["state"] == "sending":
                it["state"] = "queued"
        self._write(q)

    # ---- telling NestCRM
    def flush(self) -> None:
        q = self._read()
        changed = False
        for iid, it in q["items"].items():
            if it["state"] in ("done", "failed") and not it.get("reported"):
                body = {"id": it["id"], "status": it["state"]} | ({"url": it["url"]} if it.get("url") else {}) \
                    | ({"error": it["error"]} if it.get("error") else {})
                try:
                    self.report(body)
                except Exception as e:  # NestCRM unreachable: told on a later poll
                    self.log(f"calendar: couldn't report #{iid} yet: {e}")
                    break
                it["reported"] = True
                changed = True
        if changed:
            self._write(q)
