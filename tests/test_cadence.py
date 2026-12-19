"""The three cadences: same ramp, different upvotes/comments, a random daily time in the account's waking hours, started by itself."""
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from pigeon.agent import cadence, campaign, ops
from pigeon.agent.state import DEFAULT_SETTINGS, State
from pigeon.autostart import AutoStart

NY = "America/New_York"


@pytest.fixture
def st(tmp_path):
    return State(tmp_path / "pigeon.json")


def put(st, name, **kw):
    return ops.campaign_set(ops.Ctx(st, None, None), {"cadence": name, "timezone": NY, **kw})


def camp(seed="a", **kw):
    return {"cadence": "steady", "seed": seed, "timezone": NY, **kw}


def at(date, hour, minute=0, zone=NY):
    return datetime.fromisoformat(f"{date}T{hour:02}:{minute:02}").replace(tzinfo=ZoneInfo(zone)).timestamp()


@pytest.mark.parametrize("name", list(cadence.CADENCES))
def test_quotas_stay_under_the_cadence_and_the_schedule_keeps_its_phases(st, name):
    put(st, name)
    for day, phase in ((1, 0), (8, 1), (15, 2)):
        ops.campaign_set(ops.Ctx(st, None, None), {"day": day})
        p, std = campaign.today(st, karma=80), campaign.DEFAULT_SCHEDULE[phase]
        assert p["phase"] == std["name"] and p["day"] == day
        for k in ("browse_min", "join"):  # upvotes come from the plan now (campaign.plan_for)
            lo, hi = cadence.CADENCES[name][p["phase"]][k]
            assert p["quota"][k] <= hi
        assert p["quota"]["comment"] == campaign.plan_for(st.campaign, day)["comment"]  # comments come from the six-week plan


def test_the_ramp_starts_low_and_reaches_the_full_cadence():
    assert cadence.ramp(1) == cadence.RAMP_START and cadence.ramp(cadence.RAMP_DAYS) == 1.0
    early = [cadence.draw(camp(str(s)), "Warm up", "2026-12-01", day=1)["browse_min"] for s in range(40)]
    late = [cadence.draw(camp(str(s)), "Warm up", "2026-12-01", day=14)["browse_min"] for s in range(40)]
    assert sum(early) / len(early) < sum(late) / len(late) - 2


def test_numbers_vary_by_day_but_hold_still_within_one():
    days = [cadence.draw(camp(), "Outreach", f"2026-12-{d:02}") for d in range(1, 29)]
    assert len({(d["browse_min"], d["join"]) for d in days}) > 5
    assert days[0] == cadence.draw(camp(), "Outreach", "2026-12-01")


def test_a_start_hour_puts_the_session_at_the_top_of_that_hour_every_day():
    for seed in range(30):
        for date in ("2026-12-07", "2026-12-08"):
            t = cadence.session_time(camp(str(seed), start_hour=9), DEFAULT_SETTINGS, date)
            assert t.strftime("%Y-%m-%d") == date and t.hour == 9 and t.minute < 20


@pytest.mark.parametrize("zone", ["America/Chicago", "Asia/Kolkata", "Australia/Sydney"])
def test_the_time_is_random_and_inside_the_countrys_waking_hours(zone):
    times = []
    for seed in range(60):
        t = cadence.session_time(camp(str(seed), timezone=zone), DEFAULT_SETTINGS, "2026-12-07")
        assert t.tzinfo.key == zone and 9 <= t.hour and t + timedelta(minutes=30) <= t.replace(hour=21, minute=0)
        times.append((t.hour, t.minute))
    assert len(set(times)) > 45


def test_a_cadence_needs_a_known_country(st):
    with pytest.raises(ValueError, match="country"):
        ops.campaign_set(ops.Ctx(st, None, None), {"cadence": "light"})
    out = ops.campaign_set(ops.Ctx(st, None, None), {"cadence": "light", "country": "us"})
    assert out["campaign"]["timezone"] == "America/Chicago" and out["campaign"]["next_session"]
    with pytest.raises(ValueError):
        put(st, "frantic")
    assert put(st, "off")["campaign"]["next_session"] is None


def test_changing_zone_never_resets_todays_sends(st):
    st.get_daily()["count"] = 7
    put(st, "light", timezone="Pacific/Auckland")
    assert st.get_daily()["count"] == 7
    ops.campaign_set(ops.Ctx(st, None, None), {"timezone": "Pacific/Honolulu"})
    assert st.get_daily()["count"] == 7


def test_no_session_on_the_day_it_ran_or_for_a_time_before_the_cadence_was_set():
    c = camp()
    t = cadence.session_time(c, DEFAULT_SETTINGS, "2026-12-07").timestamp()
    assert cadence.next_session(c, DEFAULT_SETTINGS, t + 60).strftime("%d") == "07"
    assert cadence.next_session({**c, "ran": "2026-12-07"}, DEFAULT_SETTINGS, t + 60).strftime("%d") == "08"
    assert cadence.next_session({**c, "cadence_since": t + 30}, DEFAULT_SETTINGS, t + 60).strftime("%d") == "08"
    assert cadence.next_session(c, DEFAULT_SETTINGS, at("2026-12-07", 23)).strftime("%d") == "08"  # missed: not at night


class World:
    def __init__(self, tmp_path, pids=(1, 2)):
        self.camps = {p: camp(str(p)) for p in pids}
        self.open, self.launched, self.jobs, self.closed = set(), [], [], []
        self.state = {"state": "running"}
        self.proxy_problem = {}  # profile -> why its browser isn't on its proxy (none by default)
        self.t = at("2026-12-07", 20, 40)  # every account's time has passed, waking hours aren't over
        self.auto = AutoStart(accounts=lambda: list(self.camps), peek=lambda p: {"campaign": self.camps[p], "settings": {"active_end": 24}},
                              is_open=lambda p: p in self.open, launch=self.launch, start_job=self.jobs.append,
                              status=lambda p: self.state, close=self.close, alive=lambda p: p in self.open,
                              ledger=tmp_path / "runs.json", now=lambda: self.t, log=lambda m: None,
                              verify=lambda p: self.proxy_problem.get(p))

    def launch(self, p):
        self.open.add(p)
        self.launched.append(p)

    def close(self, p):
        self.open.discard(p)
        self.closed.append(p)


def test_it_opens_staggered_runs_the_job_and_closes(tmp_path):
    w = World(tmp_path)
    w.auto.tick()
    assert len(w.launched) == 1
    w.auto.tick()  # inside the stagger: the second waits, the first gets its job
    assert len(w.launched) == 1 and w.jobs == w.launched
    w.t += 179  # launches are 3-7 minutes apart
    w.auto.tick()
    assert len(w.launched) == 1
    w.t += 242
    w.auto.tick()
    assert sorted(w.launched) == [1, 2]
    w.auto.tick()  # the second gets its job
    w.state = {"state": "idle", "last": {"ok": True}}
    w.auto.tick()
    assert sorted(w.closed) == [1, 2]
    w.t += 1201
    for _ in range(4):
        w.auto.tick()
    assert sorted(w.launched) == [1, 2]  # once a day each


def test_it_leaves_alone_a_browser_someone_is_using_or_stopped(tmp_path):
    w = World(tmp_path, pids=(1,))
    w.open.add(1)
    w.auto.tick()
    assert not w.launched and not w.closed
    w.open.clear()
    w.auto.tick()
    w.auto.tick()
    w.state = {"state": "idle", "last": {"ok": True, "stopped": True}}
    w.auto.tick()
    assert w.open == {1} and not w.closed


def restarted(w, tmp_path):
    """The app starts again after a shutdown: same ledger, nothing open, nothing remembered in memory."""
    return AutoStart(accounts=lambda: list(w.camps), peek=lambda p: {"campaign": w.camps[p]}, is_open=lambda p: False,
                     launch=w.launch, start_job=w.jobs.append, status=lambda p: w.state, close=w.close, alive=lambda p: False,
                     ledger=tmp_path / "runs.json", now=lambda: w.t, log=lambda m: None)


def test_a_session_cut_off_by_a_shutdown_resumes_the_same_day(tmp_path):
    w = World(tmp_path, pids=(1,))
    w.auto.tick()
    assert w.launched == [1]  # started, then the laptop shuts down before the session ends
    restarted(w, tmp_path).tick()
    assert w.launched == [1, 1]
    assert json.loads((tmp_path / "runs.json").read_text())["1"]["attempts"] == 2


def test_a_finished_session_is_not_run_again_that_day(tmp_path, monkeypatch):
    monkeypatch.setattr(cadence, "phase_plan", lambda camp, date: dict(shares=[1.0], gaps=[]))  # one phase: the day ends with it
    w = World(tmp_path, pids=(1,))
    w.auto.tick()  # opens
    w.auto.tick()  # sends the job
    w.state = {"state": "idle", "last": {"ok": True}}
    w.auto.tick()  # the job is over: the browser closes
    assert json.loads((tmp_path / "runs.json").read_text())["1"]["state"] == "done"
    restarted(w, tmp_path).tick()
    assert w.launched == [1]


def test_a_browser_closed_by_hand_is_marked_done_and_not_reopened(tmp_path):
    w = World(tmp_path, pids=(1,))
    w.auto.tick()
    w.auto.tick()  # the job starts
    w.open.discard(1)  # closed by hand while the app keeps running
    w.auto.tick()
    assert json.loads((tmp_path / "runs.json").read_text())["1"]["state"] == "done"
    w.t += 3600
    w.auto.tick()
    assert w.launched == [1]


def test_a_session_that_keeps_getting_cut_off_stops_after_the_tries(tmp_path):
    (tmp_path / "runs.json").write_text(json.dumps({"1": {"date": "2026-12-07", "state": "started", "attempts": 3}}))
    w = World(tmp_path, pids=(1,))
    restarted(w, tmp_path).tick()
    assert not w.launched


def test_a_cut_off_session_does_not_resume_after_its_waking_hours(tmp_path):
    (tmp_path / "runs.json").write_text(json.dumps({"1": {"date": "2026-12-07", "state": "started", "attempts": 1}}))
    w = World(tmp_path, pids=(1,))
    w.t = at("2026-12-08", 0, 30)  # just past midnight, the day's window is closed
    restarted(w, tmp_path).tick()
    assert not w.launched


def test_an_old_ledger_entry_counts_as_done(tmp_path):
    (tmp_path / "runs.json").write_text(json.dumps({"1": "2026-12-07"}))
    w = World(tmp_path, pids=(1,))
    restarted(w, tmp_path).tick()
    assert not w.launched


def test_the_calendar_numbers_days_from_the_start_and_marks_today(st):
    put(st, "steady")
    st.campaign = {**st.campaign, "start": at("2026-12-05", 9)}
    now = at("2026-12-07", 10)
    cal = campaign.calendar(st, horizon=10, now=now)
    assert cal["started"] and cal["today"] == 3 and cal["today_date"] == "2026-12-07"
    assert [r["date"] for r in cal["rows"][:3]] == ["2026-12-05", "2026-12-06", "2026-12-07"]
    assert [r["status"] for r in cal["rows"][:4]] == ["done", "done", "today", "upcoming"]
    assert cal["rows"][2]["quota"] == campaign.today(st, now=now)["quota"]
    text = campaign.describe_calendar(cal)
    assert "day 3 today" in text and text.count("▶ today") == 1


def test_a_calendar_before_the_campaign_starts_begins_today(st):
    put(st, "light")
    now = at("2026-12-07", 10)
    cal = campaign.calendar(st, horizon=3, now=now)
    assert not cal["started"] and cal["rows"][0]["date"] == "2026-12-07" and cal["rows"][0]["status"] == "today"
    assert "not started yet" in campaign.describe_calendar(cal)


def test_a_day_is_split_into_two_or_three_phases_with_the_right_shares_and_gaps():
    kinds, gaps_seen = set(), set()
    for seed in range(40):
        for day in range(1, 15):
            p = cadence.phase_plan(camp(str(seed)), f"2026-12-{day:02}")
            assert p["shares"] in ([0.3, 0.4, 0.3], [0.3, 0.3, 0.4], [0.4, 0.3, 0.3], [0.3, 0.7], [0.7, 0.3])
            assert len(p["gaps"]) == len(p["shares"]) - 1
            for g in p["gaps"]:
                assert 2 * 3600 <= g <= 3 * 3600 or 4 * 3600 <= g <= 5 * 3600
                gaps_seen.add("short" if g < 4 * 3600 else "long")
            kinds.add(len(p["shares"]))
    assert kinds == {2, 3} and gaps_seen == {"short", "long"}  # both splits and both gap ranges happen, and they vary by day
    assert cadence.phase_plan(camp("3"), "2026-12-07") == cadence.phase_plan(camp("3"), "2026-12-07")  # same day, same plan


def test_a_two_phase_day_waits_between_phases_and_the_second_starts_after_the_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(cadence, "phase_plan", lambda camp, date: dict(shares=[0.3, 0.7], gaps=[2 * 3600]))
    w = World(tmp_path, pids=(1,))
    w.auto.tick()
    w.auto.tick()  # phase 1 sent to the job
    w.state = {"state": "idle", "last": {"ok": True}}
    w.auto.tick()  # phase 1 done: browser closed, phase 2 waits two hours
    entry = json.loads((tmp_path / "runs.json").read_text())["1"]
    assert entry["state"] == "waiting" and entry["phase"] == 1 and entry["next_at"] == w.t + 2 * 3600
    w.t += 2 * 3600 - 1
    w.auto.tick()
    assert w.launched == [1]  # still waiting
    w.t += 2000
    w.auto.tick()
    assert w.launched == [1, 1]  # phase 2 starts, and its share is the rest of the day's quota
    assert w.jobs and w.closed == [1]


def test_a_browser_off_its_proxy_is_closed_and_never_runs_reddit(tmp_path):
    w = World(tmp_path, pids=(1,))
    w.proxy_problem = {1: "the browser isn't on this profile's proxy"}
    w.auto.tick()  # opens
    w.auto.tick()  # checks the proxy first: wrong, so nothing is sent
    assert w.jobs == [] and w.closed == [1]
    entry = json.loads((tmp_path / "runs.json").read_text())["1"]
    assert entry["state"] == "done" and entry["note"] == "the browser isn't on this profile's proxy"
    w.proxy_problem = {}
    w.t += 3600
    restarted(w, tmp_path).tick()  # the day is marked done, so nothing is retried today
    assert w.launched == [1]


def test_a_browser_on_its_proxy_runs_its_part(tmp_path):
    w = World(tmp_path, pids=(1,))
    w.auto.tick()
    w.auto.tick()
    assert w.jobs == [1] and w.closed == []
