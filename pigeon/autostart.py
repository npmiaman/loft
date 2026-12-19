"""Starts each cadence account's daily work at its time (agent/cadence.py). Runs inside the Pigeon app: no app, no sessions.

A day's work is split into 2 or 3 phases (cadence.phase_plan): each phase is its own browser session, doing its share of the day's
quota (30/40/30, 30/30/40, 40/30/30, or 30/70 and 70/30). Between two phases the account waits 2-3 or 4-5 hours, picked at random,
counted from the moment the first browser closed. The first phase starts at the account's time (about 9 am); later phases start
when their wait is over, while the account's waking hours last.

For an account whose phase has come it opens the browser, sets the share of today's quota this phase may do, starts the campaign
job, and closes the browser when the job ends (unless someone pressed Stop). It never touches a browser it didn't open, and tries
each phase up to MAX_TRIES times.

It also runs the NestCRM calendar (calendar.py): an account whose planned items are due gets its own browser and a "calendar" job
with those items, and its results go back to the calendar. Calendar sessions go first: they were planned for this day.

At most MAX_OPEN browsers are open at once, counting every agent browser on this machine (cadence, calendar, and ones a person
opened), and two launches are STAGGER apart, so overdue accounts don't all open at once after the computer wakes.

Tracking: the ledger (one entry per account) says what today is doing:
  state "started"  a phase is running (or was, when the laptop shut down or the app stopped). It resumes on the next start, while
                   the waking hours last, up to MAX_TRIES tries for that phase. Its counters are on disk, so the campaign only does
                   what is still left of this phase's share.
  state "waiting"  a phase is done and the next one starts at `next_at`.
  state "done"     the day's last phase finished, or someone closed or stopped the browser by hand (their choice: not reopened today).
Each entry also keeps the day's split and gaps (shares, gaps), which phase it is on (phase), and the day's counters (progress).

Dependencies are injected, so it is testable without a browser."""
from __future__ import annotations

import json
import random
import threading
import time
from pathlib import Path
from typing import Callable

from .agent import cadence
from .agent.state import DEFAULT_SETTINGS

OPEN_TIMEOUT = 300  # seconds a browser gets to open and answer
MAX_OPEN = 3  # agent browsers open at once on this machine, whatever opened them
STAGGER = (180, 420)  # seconds between two launches: 3-7 minutes, random
RETRY_GAP = 120  # seconds before trying to open again after a launch was refused
MAX_TRIES = 3  # launches per phase, counting resumes after a shutdown
PROGRESS_KEYS = ("browse_sec", "upvotes", "joins", "comments", "posts", "count")


def _entry(tried: dict, pid: int) -> dict:
    """The ledger entry for an account. Older ledgers stored just the date of the day it ran: that day is done."""
    v = tried.get(str(pid))
    if isinstance(v, str):
        return dict(date=v, state="done", attempts=1)
    return dict(v or {})


class AutoStart:
    def __init__(self, *, accounts: Callable[[], list[int]], peek: Callable[[int], dict | None], is_open: Callable[[int], bool],
                 launch: Callable[[int], None], start_job: Callable[[int], None], status: Callable[[int], dict],
                 close: Callable[[int], None], alive: Callable[[int], bool], ledger: Path,
                 set_share: Callable[[int, str, float], None] = lambda pid, date, share: None,
                 verify: Callable[[int], str | None] = lambda pid: None,
                 open_pids: Callable[[], set[int]] | None = None, calendar=None,
                 calendar_job: Callable[[int, list], None] = lambda pid, items: None,
                 calendar_verify: Callable[[int], str | None] | None = None,
                 now: Callable[[], float] = time.time, rng: random.Random | None = None, log: Callable[[str], None] = print):
        self.accounts, self.peek, self.is_open = accounts, peek, is_open
        self.launch, self.start_job, self.status, self.close, self.alive = launch, start_job, status, close, alive
        self.set_share = set_share
        self.verify = verify  # None when the browser is on its profile's proxy; else why it must not run Reddit
        self.ledger, self.now, self.rng, self.log = ledger, now, rng or random.Random(), log
        # every agent browser open on this machine, not just this scheduler's: a person's own session counts against MAX_OPEN
        self.open_pids = open_pids or (lambda: {p for p in self.accounts() if self.is_open(p)})
        self.calendar, self.calendar_job = calendar, calendar_job  # calendar.Calendar (or None: no NestCRM token)
        self.calendar_verify = calendar_verify or verify
        self.mine: dict[int, dict] = {}  # browsers this scheduler opened: {phase: opening|running, since, date, k, cum, shares, gaps}
        self.next_launch_at = 0.0
        self.stop = threading.Event()

    # ------------------------------------------------------------ the ledger
    def _read(self) -> dict:
        return json.loads(self.ledger.read_text()) if self.ledger.exists() else {}

    def _write(self, tried: dict) -> None:
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.ledger.with_suffix(".tmp")
        tmp.write_text(json.dumps(tried, indent=1))
        tmp.replace(self.ledger)

    def _set(self, pid: int, **changes) -> None:
        """Update one account's ledger entry; `progress` is read from the account's counters now."""
        tried = self._read()
        entry = {**_entry(tried, pid), **changes}
        try:
            daily = (self.peek(pid) or {}).get("daily") or {}
            entry["progress"] = {k: daily.get(k, 0) for k in PROGRESS_KEYS}
        except Exception:
            pass
        tried[str(pid)] = entry
        self._write(tried)

    # ------------------------------------------------------------ starting
    def tick(self) -> None:
        if self.calendar:
            try:
                self.calendar.poll()
            except Exception as e:  # NestCRM unreachable: the queue already on disk still runs
                self.log(f"calendar: couldn't read NestCRM: {e}")
        for pid in list(self.mine):
            if self.mine[pid].get("type") == "calendar":
                self._follow_calendar(pid)
            else:
                self._follow(pid)
        if self.now() < self.next_launch_at or len(self.open_pids() | set(self.mine)) >= MAX_OPEN:
            return
        if self.calendar and self._start_calendar():
            return
        tried = self._read()
        due = []
        for pid in self.accounts():
            try:
                d = self._due(pid, tried)
            except Exception as e:  # deleted profile, server unreachable: the others still run
                self.log(f"cadence: can't read profile {pid}: {e}")
                continue
            if d:
                due.append((pid, d))
        if not due:
            return
        pid, d = self.rng.choice(due)
        try:
            self.launch(pid)
        except Exception as e:  # e.g. as many browsers open as the plan allows: try again later
            self.log(f"cadence: profile {pid} not started yet: {getattr(e, 'detail', e)}")
            self.next_launch_at = self.now() + RETRY_GAP
            return
        self._gap()
        prev = _entry(tried, pid)
        now = self.now()
        tried[str(pid)] = dict(date=d["date"], state="started", phase=d["phase"], shares=d["shares"], gaps=d["gaps"],
                               attempts=d["attempts"], started=now, progress=prev.get("progress"))
        self._write(tried)
        cum = round(sum(d["shares"][:d["phase"] + 1]), 4)
        self.mine[pid] = dict(phase="opening", since=now, date=d["date"], k=d["phase"], cum=cum, shares=d["shares"], gaps=d["gaps"])
        what = f"phase {d['phase'] + 1} of {len(d['shares'])} ({round(d['shares'][d['phase']] * 100)}%)"
        self.log(f"cadence: {'resuming' if d['attempts'] > 1 else 'opening'} profile {pid} for {d['date']}, {what}, "
                 f"try {d['attempts']} of {MAX_TRIES}")

    def _due(self, pid: int, tried: dict) -> dict | None:
        """What should start now for this account, or None: {date, phase, shares, gaps, attempts}."""
        raw = self.peek(pid) or {}
        camp = raw.get("campaign") or {}
        settings = {**DEFAULT_SETTINGS, **raw.get("settings", {})}
        if pid in self.mine or self.is_open(pid):
            return None
        if (raw.get("daily") or {}).get("paused_until", 0) > self.now():
            return None
        now = self.now()
        entry = _entry(tried, pid)
        if entry.get("state") in ("started", "waiting") and camp.get("cadence") and entry.get("date"):
            w = cadence.window(camp, settings, entry["date"])
            if w and w[0].timestamp() <= now < w[1].timestamp():  # today's work is still in progress and the waking hours last
                base = dict(date=entry["date"], phase=entry.get("phase", 0), shares=entry.get("shares") or [1.0],
                            gaps=entry.get("gaps") or [])
                if entry["state"] == "started" and entry.get("attempts", 0) < MAX_TRIES:  # cut off: pick this phase up again
                    return {**base, "attempts": entry.get("attempts", 0) + 1}
                if entry["state"] == "waiting" and now >= (entry.get("next_at") or 0):  # the wait before this phase is over
                    return {**base, "attempts": 1}
        at = cadence.next_session(camp, settings, now)
        if not at or at.timestamp() > now:
            return None
        date = at.strftime("%Y-%m-%d")
        if entry.get("date") == date:  # today was already started (finished, or used up its tries)
            return None
        plan = cadence.phase_plan(camp, date)
        return dict(date=date, phase=0, shares=plan["shares"], gaps=plan["gaps"], attempts=1)

    def _gap(self) -> None:
        """The next launch waits a random 3-7 minutes after this one."""
        self.next_launch_at = self.now() + self.rng.uniform(*STAGGER)

    # ------------------------------------------------------------ the calendar
    def _start_calendar(self) -> bool:
        """Open one account whose calendar items are due. True when a launch was made (or refused: either way, wait)."""
        due = [p for p in self.calendar.due() if p not in self.mine and not self.is_open(p)]
        if not due:
            return False
        pid = self.rng.choice(due)
        try:
            self.launch(pid)
        except Exception as e:
            self.log(f"calendar: profile {pid} not started yet: {getattr(e, 'detail', e)}")
            self.next_launch_at = self.now() + RETRY_GAP
            return True
        self._gap()
        items = self.calendar.take(pid)
        self.mine[pid] = dict(type="calendar", phase="opening", since=self.now(), items=items)
        self.log(f"calendar: opening profile {pid} for {len(items)} planned item(s)")
        return True

    def _follow_calendar(self, pid: int) -> None:
        job = self.mine[pid]
        if not self.alive(pid):
            why = "the browser didn't open" if job["phase"] == "opening" else "the browser was closed before the session ended"
            self.log(f"calendar: profile {pid}: {why}")
            del self.mine[pid]
            self.calendar.abort(pid, why)  # sent ones are remembered in the account's calendar-done.json: never sent twice
            return
        why, st = None, {}
        try:
            if job["phase"] == "opening":
                why = self.calendar_verify(pid)
                if why is None:
                    self.calendar_job(pid, job["items"])
                    job["phase"] = "running"
                    return
            else:
                st = self.status(pid)
        except Exception as e:
            if job["phase"] == "opening" and self.now() - job["since"] > OPEN_TIMEOUT:
                self.log(f"calendar: profile {pid} never answered: {e}")
                del self.mine[pid]
                self.calendar.abort(pid, f"the browser never answered: {e}")
                self._shut(pid)
            return
        if why is not None:
            self.log(f"calendar: profile {pid} not run: {why}")
            del self.mine[pid]
            self.calendar.abort(pid, why)
            self._shut(pid)
            return
        if st.get("state") != "idle":
            return
        last = st.get("last") or {}
        del self.mine[pid]
        self.calendar.finish(pid, last.get("results") if last.get("kind") == "calendar" else [])
        if not last.get("stopped"):  # someone pressed Stop: the browser is theirs now
            self._shut(pid)

    def _shut(self, pid: int) -> None:
        try:
            self.close(pid)
        except Exception as e:
            self.log(f"calendar: couldn't close profile {pid}: {e}")

    # ------------------------------------------------------------ following
    def _follow(self, pid: int) -> None:
        job = self.mine[pid]
        if not self.alive(pid):
            if job["phase"] == "opening":  # never came up: stays "started", so it is tried again later today
                self.log(f"cadence: profile {pid}'s browser didn't open; will try again")
            else:  # the app is still running and the browser is gone: closed by hand, so today is not reopened
                self.log(f"cadence: profile {pid}'s browser was closed; today's work is marked done")
                self._set(pid, state="done", ended=self.now())
            del self.mine[pid]
            return
        why = None
        try:
            if job["phase"] == "opening":
                why = self.verify(pid)  # checked before anything is sent: a browser off its proxy never runs Reddit
                if why is None:
                    self.set_share(pid, job["date"], job["cum"])  # this browser does only its part of today's quota
                    self.start_job(pid)
                    job["phase"] = "running"
                    return
            else:
                st = self.status(pid)
        except Exception as e:
            if job["phase"] == "opening" and self.now() - job["since"] > OPEN_TIMEOUT:
                self.log(f"cadence: profile {pid} never answered: {e}")
                self._close(pid)
            return
        if why is not None:
            self._refuse(pid, why)
            return
        if st.get("state") != "idle":
            return
        if (st.get("last") or {}).get("stopped"):  # someone pressed Stop: the browser is theirs now, and today stops here
            self._set(pid, state="done", ended=self.now())
            del self.mine[pid]
            return
        self._close(pid)

    def _refuse(self, pid: int, why: str) -> None:
        """The browser isn't on its proxy: close it, run nothing today, and say why in the ledger."""
        del self.mine[pid]
        self.log(f"cadence: profile {pid} not run: {why}; today is marked done")
        self._set(pid, state="done", ended=self.now(), note=why)
        try:
            self.close(pid)
        except Exception as e:
            self.log(f"cadence: couldn't close profile {pid}: {e}")

    def _close(self, pid: int) -> None:
        """This phase's work is done: close its browser, then wait for the next phase (or the day is over)."""
        job = self.mine.pop(pid)
        now = self.now()
        k = job["k"]
        if k + 1 < len(job["shares"]):
            self._set(pid, state="waiting", phase=k + 1, attempts=0, next_at=now + job["gaps"][k], ended=now)
            self.log(f"cadence: profile {pid}'s phase {k + 1} is done; next phase in {round(job['gaps'][k] / 3600, 1)} hours")
        else:
            self._set(pid, state="done", ended=now)
        try:
            self.close(pid)
        except Exception as e:
            self.log(f"cadence: couldn't close profile {pid}: {e}")

    def run(self, every: float = 30) -> None:
        while not self.stop.wait(every):
            try:
                self.tick()
            except Exception as e:  # not signed in yet, server down: try again on the next tick
                self.log(f"cadence: {e}")
