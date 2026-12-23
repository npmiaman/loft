"""The NestCRM calendar bridge: the queue and its evening plan (calendar.py), the scheduler's sessions and its cap of three open
browsers (autostart.py), and one account's session delivering its items (agent/calendar_run.py). No browser, no network: all fakes."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from pigeon import calendar as cal
from pigeon import communities
from pigeon.agent import calendar_run, campaign, ops
from pigeon.agent.agent import Agent, _Outcome
from pigeon.agent.bridge import Stop
from pigeon.agent.state import State
from pigeon.autostart import MAX_OPEN, AutoStart

from .test_cadence import World, at
from .test_campaign import FakeBridge

TORONTO, DUBAI, KOLKATA = ZoneInfo("America/Toronto"), ZoneInfo("Asia/Dubai"), ZoneInfo("Asia/Kolkata")


def local(ts, z):
    return datetime.fromtimestamp(ts, z)


# ------------------------------------------------------------ when
def test_the_country_comes_from_the_proxy_username_and_india_without_one():
    assert cal.country_from_proxy({"username": "siawaiso-CA-552353"}) == "CA"
    assert cal.country_from_proxy({"username": "siawaiso-ae-city_dubai-552329"}) == "AE"
    assert cal.country_from_proxy({"username": "siawaiso-au-city_brisbane-552333"}) == "AU"
    assert cal.country_from_proxy({"username": "siawaiso-715504"}) == "IN"
    assert cal.country_from_proxy(None) == "IN"  # Leap1: no proxy on purpose


def test_an_item_goes_out_in_the_evening_of_the_accounts_country_and_the_same_moment_every_time():
    now = datetime(2026, 12, 20, 9, tzinfo=TORONTO).timestamp()
    t = cal.run_at(11, "2026-12-20", "CA", now)
    assert t == cal.run_at(11, "2026-12-20", "CA", now)  # seeded per account and day
    lt = local(t, TORONTO)
    assert lt.date().isoformat() == "2026-12-20" and (17, 0) <= (lt.hour, lt.minute) <= (22, 30)
    d = local(cal.run_at(16, "2026-12-20", "AE", now), DUBAI)
    assert (17, 0) <= (d.hour, d.minute) <= (22, 30)
    others = {cal.run_at(p, "2026-12-20", "CA", now) for p in range(1, 12)}
    assert len(others) > 5  # accounts don't all go at once


def test_an_evening_already_over_moves_to_the_next_one_and_a_late_moment_in_a_lasting_evening_runs_now():
    over = datetime(2026, 12, 20, 23, tzinfo=KOLKATA).timestamp()
    nxt = local(cal.run_at(5, "2026-12-20", "IN", over), KOLKATA)
    assert nxt.date().isoformat() == "2026-12-21" and 17 <= nxt.hour <= 22
    past_day = local(cal.run_at(5, "2026-12-01", "IN", over), KOLKATA)
    assert past_day.date().isoformat() == "2026-12-21"
    moment, end = cal.evening(5, "2026-12-20", "IN")
    assert cal.run_at(5, "2026-12-20", "IN", end - 1) == end - 1  # its moment passed, the evening lasts: right away


def test_config_reads_env_then_the_config_file_and_has_a_default_url(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"nestcrm": {"token": "file-token"}}))
    assert cal.config({}, tmp_path) == dict(url=cal.DEFAULT_URL, token="file-token")
    assert cal.config({"NESTCRM_TOKEN": "env", "NESTCRM_URL": "http://x/"}, tmp_path) == dict(url="http://x", token="env")
    assert cal.config({}, tmp_path / "none")["token"] == ""


# ------------------------------------------------------------ the queue
ACCOUNTS = {"professional_bet7741": 11, "background_raise_219": 5}


def item(i, **kw):
    return dict(id=i, kind="comment", account="professional_bet7741", day="2026-12-20", at="2026-12-20T10:00",
                target_url="https://www.reddit.com/r/saas/comments/abc/x/", sub=None, title=None, body="hello", username=None) | kw


class Q:
    def __init__(self, tmp_path, items):
        self.snap = [{"org_id": 3, "org": "Indic Roots", "items": items}]
        self.reports, self.fail_report, self.t = [], False, datetime(2026, 12, 20, 9, tzinfo=TORONTO).timestamp()
        self.c = cal.Calendar(path=tmp_path / "calendar-queue.json", fetch=lambda: self.snap, report=self.report,
                              account_pid=ACCOUNTS.get, country=lambda pid: {11: "CA", 5: "IN"}[pid], now=lambda: self.t,
                              log=lambda m: None)

    def report(self, body):
        if self.fail_report:
            raise OSError("offline")
        self.reports.append(body)

    def items(self):
        return json.loads(self.c.path.read_text())["items"]


def test_published_items_are_queued_for_their_account_and_an_unknown_account_is_reported_failed_once(tmp_path):
    q = Q(tmp_path, [item(1), item(2, account="nobody_here")])
    q.c.poll(force=True)
    its = q.items()
    assert its["1"]["pid"] == 11 and its["1"]["state"] == "queued" and its["1"]["run_at"] > q.t
    assert q.reports == [{"id": 2, "status": "failed", "error": "no Pigeon agent is signed in as u/nobody_here"}]
    q.c.poll(force=True)
    assert len(q.reports) == 1


def test_the_snapshot_updates_and_drops_queued_items_but_never_one_being_sent(tmp_path):
    q = Q(tmp_path, [item(1), item(2)])
    q.c.poll(force=True)
    q.t = q.items()["1"]["run_at"]
    assert q.c.due() == [11] and len(q.c.take(11)) == 2  # one account, one day: one moment, one session
    q.snap[0]["items"] = [item(1, body="edited"), item(3), item(4, day="2026-12-22")]
    q.c.poll(force=True)
    its = q.items()
    assert its["1"]["body"] == "hello" and its["2"]["state"] == "sending" and its["3"]["state"] == "queued"
    q.snap[0]["items"] = [item(4, day="2026-12-23", body="moved")]
    q.c.poll(force=True)
    its = q.items()
    assert "3" not in its and its["4"]["body"] == "moved" and local(its["4"]["run_at"], TORONTO).day == 23


def test_a_session_reports_what_went_out_and_puts_the_rest_on_a_later_evening_then_gives_up(tmp_path):
    q = Q(tmp_path, [item(1), item(2)])
    q.c.poll(force=True)
    q.t = max(i["run_at"] for i in q.items().values())
    assert sorted(i["id"] for i in q.c.take(11)) == [1, 2]
    q.c.finish(11, [dict(id=1, status="done", url="https://www.reddit.com/r/saas/comments/abc/x/"),
                    dict(id=2, status="retry", error="daily comment cap reached")])
    assert q.reports == [{"id": 1, "status": "done", "url": "https://www.reddit.com/r/saas/comments/abc/x/"}]
    two = q.items()["2"]
    assert two["state"] == "queued" and local(two["run_at"], TORONTO).date().isoformat() == "2026-12-21"
    for _ in range(cal.MAX_TRIES - 1):
        q.t = q.items()["2"]["run_at"]
        q.c.take(11)
        q.c.abort(11, "the browser didn't open")
    assert q.items()["2"]["state"] == "failed" and q.reports[-1]["id"] == 2 and q.reports[-1]["status"] == "failed"


def test_an_item_held_only_by_the_gap_between_comments_goes_later_the_same_day_and_keeps_its_tries(tmp_path):
    q = Q(tmp_path, [item(1), item(2)])
    q.c.poll(force=True)
    q.t = max(i["run_at"] for i in q.items().values())
    q.c.take(11)
    q.c.finish(11, [dict(id=1, status="done", url="u"),
                    dict(id=2, status="retry", error="last comment was 0 min ago: leave at least 75 min between comments")])
    two = q.items()["2"]
    assert two["state"] == "queued" and two["tries"] == 0
    assert q.t + 85 * 60 <= two["run_at"] <= q.t + 105 * 60
    assert [r["id"] for r in q.reports] == [1]


def test_a_report_nestcrm_did_not_get_is_sent_again_later(tmp_path):
    q = Q(tmp_path, [item(1)])
    q.c.poll(force=True)
    q.t = q.items()["1"]["run_at"]
    q.c.take(11)
    q.fail_report = True
    q.c.finish(11, [dict(id=1, status="done", url="u")])
    assert not q.reports and not q.items()["1"]["reported"]
    q.fail_report = False
    q.c.poll(force=True)
    assert q.reports == [{"id": 1, "status": "done", "url": "u"}]


def test_nestcrm_unreachable_changes_nothing_and_a_restart_requeues_what_was_being_sent(tmp_path):
    q = Q(tmp_path, [item(1)])
    q.c.poll(force=True)
    q.c.fetch = lambda: (_ for _ in ()).throw(OSError("offline"))
    with pytest.raises(OSError):
        q.c.poll(force=True)
    assert "1" in q.items()
    q.t = q.items()["1"]["run_at"]
    q.c.take(11)
    q.c.recover()
    assert q.items()["1"]["state"] == "queued"


# ------------------------------------------------------------ the scheduler: three at most, staggered, calendar first
def test_never_more_than_three_browsers_and_launches_are_staggered(tmp_path):
    w = World(tmp_path, pids=(1, 2, 3, 4, 5))
    w.auto.tick()
    w.auto.tick()
    assert len(w.launched) == 1  # the next waits a few minutes
    for _ in range(10):
        w.t += 421
        w.auto.tick()
        assert len(w.open) <= MAX_OPEN
    assert len(w.launched) == MAX_OPEN


def test_a_browser_a_person_opened_counts_against_the_three(tmp_path):
    w = World(tmp_path, pids=(1, 2, 3, 4))
    w.open |= {1, 2}
    for _ in range(5):
        w.auto.tick()
        w.t += 421
    assert len(w.launched) == 1


class FakeCal:
    def __init__(self, due):
        self.due_pids, self.finished, self.aborted, self.polls = list(due), [], [], 0

    def poll(self):
        self.polls += 1

    def due(self):
        return self.due_pids

    def take(self, pid):
        self.due_pids.remove(pid)
        return [{"id": 7, "kind": "comment"}]

    def finish(self, pid, results):
        self.finished.append((pid, results))

    def abort(self, pid, why):
        self.aborted.append((pid, why))


def with_cal(w, fc, verify=lambda p: None):
    sent = []
    w.auto.calendar, w.auto.calendar_verify = fc, verify
    w.auto.calendar_job = lambda pid, items: sent.append((pid, items))
    return sent


def test_a_calendar_session_goes_first_sends_its_items_reports_and_closes(tmp_path):
    w = World(tmp_path, pids=(1,))
    fc = FakeCal([9])
    sent = with_cal(w, fc)
    w.auto.tick()
    assert w.launched == [9]  # the calendar's account, before the cadence's
    w.auto.tick()
    assert sent == [(9, [{"id": 7, "kind": "comment"}])]
    w.state = {"state": "idle", "last": {"kind": "calendar", "ok": True, "results": [{"id": 7, "status": "done", "url": "u"}]}}
    w.auto.tick()
    assert fc.finished == [(9, [{"id": 7, "status": "done", "url": "u"}])] and 9 in w.closed and fc.polls == 3


def test_a_calendar_browser_off_its_proxy_sends_nothing_and_its_items_wait(tmp_path):
    w = World(tmp_path, pids=())
    fc = FakeCal([9])
    sent = with_cal(w, fc, verify=lambda p: "the browser isn't on this profile's proxy")
    w.auto.tick()
    w.auto.tick()
    assert not sent and w.closed == [9] and fc.aborted == [(9, "the browser isn't on this profile's proxy")]


def test_a_calendar_browser_stopped_by_hand_is_left_open(tmp_path):
    w = World(tmp_path, pids=())
    fc = FakeCal([9])
    with_cal(w, fc)
    w.auto.tick()
    w.auto.tick()
    w.state = {"state": "idle", "last": {"kind": "calendar", "stopped": True, "results": [{"id": 7, "status": "retry"}]}}
    w.auto.tick()
    assert fc.finished and not w.closed


# ------------------------------------------------------------ one account's session
@pytest.fixture
def st(tmp_path):
    s = State(tmp_path / "pigeon.json")
    s.settings.update(writer="claude", my_username="me_acct", active_start=0, active_end=24, comments_per_day=1)
    return s


class FakeAgent:
    def __init__(self, st, fail=None):
        self.st, self.b, self.fail, self.calls = st, FakeBridge(), fail or {}, []

    def _go(self, kind, *a, **k):
        self.calls.append((kind, a, k))
        if kind in self.fail:
            raise self.fail[kind]

    def post_opportunity(self, oid, cap=None):
        self._go("comment", oid, cap=cap)

    def submit_idea(self, iid, force=False, cap=None):
        self._go("post", iid, cap=cap)
        return "https://www.reddit.com/r/saas/comments/new/"

    def reply_to_url(self, url, text, cap=None):
        self._go("reply", url, text, cap=cap)
        return url


ITEMS = [dict(id=1, kind="comment", target_url="https://www.reddit.com/r/saas/comments/abc/x/", body="hi"),
         dict(id=2, kind="post", sub="r/saas", title="T", body="B"),
         dict(id=3, kind="reply", target_url="https://www.reddit.com/r/saas/comments/abc/x/c1/", body="yo")]


def test_each_kind_goes_out_under_the_hard_ceiling_not_the_warm_up_number(st):
    a = FakeAgent(st)
    res = calendar_run.deliver(a, ITEMS, gap=lambda: 0)
    assert [r["status"] for r in res] == ["done", "done", "done"]
    assert [c[2]["cap"] for c in a.calls] == [campaign.CEILING["comment"], campaign.CEILING["post"], campaign.CEILING["comment"]]
    assert st.opportunities[0]["id"] == "cal1" and st.post_ideas[0]["subreddit"] == "saas"


def test_an_item_that_went_out_is_never_sent_twice(st):
    calendar_run.deliver(FakeAgent(st), ITEMS[:1], gap=lambda: 0)
    again = FakeAgent(st)
    assert calendar_run.deliver(again, ITEMS[:1], gap=lambda: 0)[0]["status"] == "done" and not again.calls


def test_a_rule_card_rewrite_fails_while_a_cap_waits_for_another_evening(st):
    a = FakeAgent(st, fail={"comment": communities.Blocked("names a product", True), "post": RuntimeError("daily post cap reached"),
                            "reply": RuntimeError("the team already commented in this thread: u/x")})
    assert [r["status"] for r in calendar_run.deliver(a, ITEMS, gap=lambda: 0)] == ["failed", "retry", "failed"]


def test_a_stop_leaves_the_rest_for_later_and_only_a_persons_stop_keeps_the_browser(st):
    a = FakeAgent(st, fail={"post": Stop()})
    res = calendar_run.deliver(a, ITEMS, gap=lambda: 0)
    assert [r["status"] for r in res] == ["done", "retry", "retry"] and a.stopped
    b = FakeAgent(State(st.path.parent / "b" / "pigeon.json"), fail={"comment": _Outcome("rate limited")})
    calendar_run.deliver(b, ITEMS, gap=lambda: 0)
    assert not b.stopped


def test_the_calendar_job_returns_every_items_result(st):
    out = ops.run_browser_op(FakeAgent(st), "calendar", {"items": ITEMS[:2]})
    assert out["out"] == "calendar: 2 of 2 sent" and [r["id"] for r in out["results"]] == [1, 2]


def test_a_reply_goes_under_the_comment_in_its_permalink_and_counts_as_a_comment(st, monkeypatch):
    monkeypatch.setattr(Agent, "wander", lambda self, why, lo=300, hi=900: None)
    b = FakeBridge()
    url = calendar_run.deliver(Agent(b, st, None), [dict(id=4, kind="reply", body="good point",
                               target_url="https://www.reddit.com/r/saas/comments/abc/some_title/def9/")], gap=lambda: 0)[0]
    assert url["status"] == "done" and b.sent("replyToComment") == [{"cmd": "replyToComment", "commentId": "def9", "text": "good point"}]
    assert st.get_daily()["comments"] == 1  # over the account's own cap of 1 next time? the ceiling (12) is what binds
    second = calendar_run.deliver(Agent(FakeBridge(), st, None), [dict(id=5, kind="reply", body="and another",
                                  target_url="https://www.reddit.com/r/saas/comments/abc/t/ghi1/")], gap=lambda: 0)[0]
    assert second["status"] == "done"


def test_a_comment_has_5_to_15_minutes_of_scrolling_before_it_and_after_the_last_one(st):
    a = FakeAgent(st)
    a.wander = lambda why: a.calls.append(("wander", why))
    calendar_run.deliver(a, [ITEMS[0], ITEMS[2]], gap=lambda: 0)
    assert [c[0] if c[0] != "wander" else c[1] for c in a.calls] == [
        "before commenting", "comment", "before commenting", "reply", "after commenting"]
