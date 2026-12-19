"""The per-client subreddit playbooks: matching an account to its client, linting drafts, and the campaign and agent honouring them."""
import json

import pytest

from pigeon import communities as cm

PB = {
    "client": "titru", "title": "Titru", "match": ["titru", "titru.in"], "product": "Ayurvedic oils",
    "mentions": [r"\btitru\b", r"titru\.in"], "disclosure": "(full disclosure: I work with Titru)",
    "banned_claims": [r"\bcures?\b", r"\bregrow"], "claims_note": "No efficacy claims.", "ground_rules": ["be a person"],
    "data_note": "test", "timezone": "Asia/Kolkata",
    "subreddits": {
        "IndianHaircare": dict(name="IndianHaircare", subscribers=180000, tier="A", fit="hair", mention="if_asked", mention_rule="if asked",
                               post="help_only", post_rule="genuine only", links_ok=False, requirements=["30 karma"], comment_mix={"help": 100},
                               comment_types=["routine"], post_formats=[], never=["DMs"], human_steps=[], timing={"tz": "Asia/Kolkata", "best_days": ["Sat"]}, rules=[]),
        "AskIndianWomen": dict(name="AskIndianWomen", subscribers=350000, tier="B", fit="broad", mention="never", mention_rule="never",
                               post="no", post_rule="comment only", links_ok=False, requirements=[], comment_mix={}, comment_types=[], post_formats=[],
                               never=["promo"], human_steps=[], timing={}, rules=[]),
        "longhair": dict(name="longhair", subscribers=600000, tier="C", fit="global", mention="promo_thread", mention_rule="promo thread only",
                         post="no", post_rule="comment only", links_ok=False, requirements=[], comment_mix={}, comment_types=[], post_formats=[],
                         never=[], human_steps=[], timing={}, rules=[]),
        "IndianBeautyDeals": dict(name="IndianBeautyDeals", subscribers=1, tier="X", fit="deals only", mention="never", mention_rule="never",
                                  post="no", post_rule="no", links_ok=False, requirements=[], comment_mix={}, comment_types=[], post_formats=[],
                                  never=[], human_steps=[], timing={}, rules=[]),
    },
}


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    (tmp_path / "titru.json").write_text(json.dumps(PB))
    monkeypatch.setenv("PIGEON_COMMUNITIES", str(tmp_path))
    return tmp_path


def test_client_is_matched_from_the_product_profile():
    assert cm.for_product({"name": "Titru", "url": "https://titru.in"})["client"] == "titru"
    assert cm.for_product({"name": "Titrum Labs", "url": "https://x.com"}) is None
    assert cm.for_product(None) is None and cm.clients() == ["titru"]


def test_plain_help_passes():
    r = cm.check(PB, "IndianHaircare", "Oil an hour before washing, not overnight, and use a mild shampoo twice.")
    assert r["ok"] and not r["names_product"]


def test_naming_the_product_needs_disclosure_and_the_sub_allowing_it():
    assert not cm.check(PB, "IndianHaircare", "Try Titru's scalp oil.")["ok"]  # no disclosure
    assert cm.check(PB, "IndianHaircare", "Try Titru's scalp oil (full disclosure: I work with Titru).", thread_title="Which oil for dry scalp?")["ok"]
    r = cm.check(PB, "IndianHaircare", "Try Titru's scalp oil (full disclosure: I work with Titru).", thread_title="My oiling routine")
    assert not r["ok"] and "asks for a tool" in r["problems"][0]  # mention: if_asked needs a thread that asks
    r = cm.check(PB, "r/AskIndianWomen", "Titru is nice (I work with Titru).")
    assert not r["ok"] and "never" in r["problems"][0]


def test_promo_thread_only_subs_need_the_promo_thread():
    t = "We make oils at Titru, I work with Titru."
    assert not cm.check(PB, "longhair", t, thread_title="Help with split ends")["ok"]
    assert cm.check(PB, "longhair", t, thread_title="Monthly Marketplace thread - December")["ok"]


def test_claims_links_avoid_list_and_posts():
    assert any("Claim" in p for p in cm.check(PB, "IndianHaircare", "This cures hair fall.")["problems"])
    assert any("links" in p for p in cm.check(PB, "IndianHaircare", "see titru.in")["problems"])
    assert not cm.check(PB, "IndianBeautyDeals", "nice deal")["ok"]
    assert not cm.check(PB, "AskIndianWomen", "a question?", kind="post")["ok"]
    assert not cm.check(PB, "IndianHaircare", "F24: my routine with Titru (I work with Titru)", kind="post")["ok"]
    assert cm.check(PB, "UnknownSub", "hello")["warnings"]


DAY = 86400
# Sat 2026-12-12 12:00 in Asia/Kolkata (06:30 UTC): inside every default window
NOW = 1797057000.0


def acct(product=("Titru", "https://titru.in"), day=20, karma=500, log=None):
    """A fake account State: the fields the community rules read."""
    from types import SimpleNamespace
    st = SimpleNamespace(product=product and {"name": product[0], "url": product[1]}, sub_log=log if log is not None else [],
                         campaign={"start": NOW - (day - 1) * DAY - 60, "karma": karma} if day else {}, saved=0,
                         engagements=[], leads={}, list_leads=lambda: [], opportunities=[], post_ideas=[], subreddits=[])
    st.save = lambda: setattr(st, "saved", st.saved + 1)
    return st


def plain(sub, n, ago=2 * DAY, kind="comment"):
    return [dict(t=NOW - ago - i, sub=sub.lower(), kind=kind, promo=False) for i in range(n)]


PROMO_TEXT = "I use Titru's oil for this (full disclosure: I work with Titru)."


def test_guard_blocks_only_for_a_client_with_a_playbook():
    with pytest.raises(cm.Blocked, match="playbook") as e:
        cm.guard(acct(), "AskIndianWomen", "Titru! (I work with Titru)", "comment", now=NOW)
    assert e.value.rewrite
    cm.guard(acct(("Other product", "https://x.com")), "AskIndianWomen", "Titru!", "comment", now=NOW)  # not this client
    cm.guard(acct(None), "AskIndianWomen", "anything", "comment", now=NOW)


def test_tier_limits_fill_in_and_the_sub_rules_tighten_them():
    pb = cm.load("titru")
    hc, aiw, x = pb["subreddits"]["IndianHaircare"], pb["subreddits"]["AskIndianWomen"], pb["subreddits"]["IndianBeautyDeals"]
    assert hc["limits"]["comments_per_day"] == 3 and hc["limits"]["posts_per_week"] == 1
    assert aiw["limits"]["posts_per_week"] == 0 and aiw["limits"]["promo_per_week"] == 0  # post: no, mention: never
    assert all(v == 0 for v in x["limits"].values())
    assert hc["schedule"]["tz"] == "Asia/Kolkata" and len(hc["schedule"]["comment_hours"]) == 8


def test_new_account_is_normal_everywhere_and_says_why():
    m = cm.mode(cm.load("titru"), "IndianHaircare", acct(day=3, karma=10), NOW)
    assert m["mode"] == "normal"
    why = " ".join(m["why"])
    assert "day 3" in why and "karma 10" in why and "plain comments" in why
    assert cm.mode(cm.load("titru"), "IndianBeautyDeals", acct(), NOW)["mode"] == "off"
    assert cm.mode(cm.load("titru"), "AskIndianWomen", acct(log=plain("AskIndianWomen", 30)), NOW)["mode"] == "normal"
    assert cm.mode(cm.load("titru"), "SomewhereElse", acct(), NOW)["known"] is False


def test_promo_opens_only_after_day_karma_warmup_and_ratio():
    pb = cm.load("titru")
    assert cm.mode(pb, "IndianHaircare", acct(log=plain("IndianHaircare", 9)), NOW)["mode"] == "promo"
    assert cm.mode(pb, "IndianHaircare", acct(log=plain("IndianHaircare", 4)), NOW)["mode"] == "normal"  # warmup + ratio
    assert cm.mode(pb, "IndianHaircare", acct(karma=None, log=plain("IndianHaircare", 9)), NOW)["mode"] == "normal"
    assert cm.mode(pb, "IndianHaircare", acct(day=14, log=plain("IndianHaircare", 9)), NOW)["mode"] == "normal"
    # one mention already this month: the next needs ~10 more plain comments (1 in 10)
    log = plain("IndianHaircare", 9) + [dict(t=NOW - 3 * DAY, sub="indianhaircare", kind="comment", promo=True)]
    m = cm.mode(pb, "IndianHaircare", acct(log=log), NOW)
    assert m["mode"] == "normal" and any("1 in 10" in w for w in m["why"])
    # weekly promo cap (tier A: 2)
    log = plain("IndianHaircare", 60, ago=10 * DAY) + [dict(t=NOW - DAY, sub="indianhaircare", kind="comment", promo=True)] * 2
    assert any("this week" in w for w in cm.mode(pb, "IndianHaircare", acct(log=log), NOW)["why"])


def test_naming_the_brand_in_normal_mode_is_refused_for_a_rewrite():
    with pytest.raises(cm.Blocked, match="normal mode") as e:
        cm.guard(acct(day=3), "IndianHaircare", PROMO_TEXT, "comment", "Any oil recommendations?", now=NOW)
    assert e.value.rewrite
    cm.guard(acct(log=plain("IndianHaircare", 9)), "IndianHaircare", PROMO_TEXT, "comment", "Any oil recommendations?", now=NOW)  # promo: fine
    cm.guard(acct(day=3), "IndianHaircare", "Oil an hour before washing, then a mild shampoo.", "comment", now=NOW)


def test_caps_and_hours_hold_a_draft_without_a_rewrite():
    text = "Oil an hour before washing, then a mild shampoo."
    with pytest.raises(cm.Blocked, match="comment limit") as e:
        cm.guard(acct(log=plain("IndianHaircare", 3, ago=3600)), "IndianHaircare", text, "comment", now=NOW)
    assert not e.value.rewrite
    cm.guard(acct(log=plain("IndianHaircare", 3, ago=3600)), "IndianHaircare", text, "reply", now=NOW)  # replies aren't capped
    with pytest.raises(cm.Blocked, match="post limit"):
        cm.guard(acct(log=plain("IndianHaircare", 1, ago=DAY, kind="post")), "IndianHaircare", "A routine that worked", "post", now=NOW)


def test_windows_follow_the_subs_own_clock(folder):
    pb = json.loads((folder / "titru.json").read_text())
    pb["subreddits"]["IndianHaircare"]["schedule"] = dict(tz="Asia/Kolkata", comment_hours=["18-24"], post_hours=["18-21"], post_days=["Sun"])
    (folder / "titru.json").write_text(json.dumps(pb))
    s = cm.sub(cm.load("titru"), "IndianHaircare")
    assert not cm.open_now(s, "comment", NOW) and cm.next_open(s, "comment", NOW) == "Sat 18:00 Asia/Kolkata"
    assert cm.next_open(s, "post", NOW) == "Sun 18:00 Asia/Kolkata"
    assert cm.open_now(s, "comment", NOW + 6 * 3600)
    with pytest.raises(cm.Blocked, match="dead hours") as e:
        cm.guard(acct(), "IndianHaircare", "Oil an hour before washing.", "comment", now=NOW)
    assert not e.value.rewrite and "Sat 18:00" in str(e.value)
    assert cm._in_blocks(["21-02"], 23) and cm._in_blocks(["21-02"], 1) and not cm._in_blocks(["21-02"], 2)


def test_record_counts_what_we_did_and_whether_it_named_the_brand():
    st = acct()
    cm.record(st, "r/IndianHaircare", "comment", "plain help", now=NOW - 10)
    cm.record(st, "IndianHaircare", "post", PROMO_TEXT, now=NOW - 5)
    u = cm.usage(st.sub_log, "indianhaircare", NOW)
    assert u["comments_day"] == 1 and u["posts_week"] == 1 and u["promo_week"] == 1 and u["plain_comments"] == 1 and st.saved == 2


def test_save_validates_and_keeps_only_what_was_set(folder):
    new = json.loads(json.dumps(PB))
    new["client"] = "Acme Co"
    del new["subreddits"]["longhair"]["never"]
    with pytest.raises(ValueError, match="longhair is missing never"):
        cm.save(new)
    new["subreddits"]["longhair"]["never"] = []
    new["subreddits"]["IndianHaircare"]["examples"] = [dict(text="This cures it", kind="comment")]
    with pytest.raises(ValueError, match="example"):
        cm.save(new)
    new["subreddits"]["IndianHaircare"]["examples"] = []
    new["subreddits"]["IndianHaircare"]["schedule"] = dict(tz="Mars/Base")
    with pytest.raises(ValueError, match="time zone"):
        cm.save(new)
    del new["subreddits"]["IndianHaircare"]["schedule"]
    assert cm.save(new).name == "acmeco.json"
    assert "limits" not in json.loads((folder / "acmeco.json").read_text())["subreddits"]["IndianHaircare"]
    s = cm.set_sub("acmeco", "r/indianhaircare", {"tier": "C"})  # a tier change moves the defaults with it
    assert s["limits"]["comments_per_day"] == 1
    s = cm.set_sub("acmeco", "IndianHaircare", {"limits": {"comments_per_day": 2}, "approved": True})
    assert s["limits"]["comments_per_day"] == 2 and s["limits"]["comments_per_week"] == 3 and s["approved"]


def test_status_lists_every_sub_with_a_mode():
    out = cm.status(acct(day=3))
    assert out["client"] == "titru" and [m["sub"] for m in out["subreddits"]][0] == "IndianHaircare"
    assert {m["mode"] for m in out["subreddits"]} == {"normal", "off"}
    assert cm.status(acct(None)) is None


def test_campaign_attaches_the_playbook_and_posts_only_where_allowed():
    from pigeon.agent import campaign
    st = acct(day=3)
    st.opportunities = [dict(id="o1", status="pending", draft="", subreddit="IndianHaircare", title="t", post_url="u", snippet="s"),
                        dict(id="o2", status="pending", draft="", subreddit="IndianBeautyDeals", title="t", post_url="u", snippet="s")]
    st.subreddits = [dict(name=n, enabled=True, rules_risk="low") for n in ("AskIndianWomen", "IndianHaircare", "NotInPlaybook")]
    words = campaign.needs_words(st, {"left": dict(comment=2, dm=0, post=1)})
    cs = [w for w in words if w["kind"] == "comment"]
    assert [c["opp_id"] if "opp_id" in c else c.get("id") for c in cs] and len(cs) == 1  # the off sub gets no words
    c = cs[0]
    assert c["community"]["tier"] == "A" and c["community"]["must"] == ["30 karma"] and c["mode"] == "normal" and c["not_promo_because"]
    post = next(w for w in words if w["kind"] == "post")
    assert post["subreddits"] == ["IndianHaircare"] and "IndianHaircare" in post["communities"]


def test_a_refused_draft_comes_back_to_claude_with_the_reason():
    from pigeon.agent import campaign
    st = acct(day=3)
    st.opportunities = [dict(id="o1", status="pending", draft="", subreddit="IndianHaircare", title="t", post_url="u", snippet="s",
                             rejected=dict(draft=PROMO_TEXT, why="r/IndianHaircare is in normal mode"))]
    c = next(w for w in campaign.needs_words(st, {"left": dict(comment=1, dm=0, post=0)}) if w["kind"] == "comment")
    assert "normal mode" in json.dumps(c) and PROMO_TEXT in json.dumps(c)


def test_real_files_if_present_are_well_formed(monkeypatch):
    monkeypatch.delenv("PIGEON_COMMUNITIES")
    for c in cm.clients():
        pb = cm.load(c)
        for s in pb["subreddits"].values():
            assert s["tier"] in "ABCX" and s["mention"] in cm.MENTIONS and s["post"] in cm.POSTS, (c, s["name"])


# --- a dated plan (Leap-style): account pace, windows past midnight, dated promo, account ratio, style rules, DM rules ---

def planned(folder, **policy):
    pb = json.loads(json.dumps(PB))
    pb["promo_policy"] = dict(min_day=1, min_karma=0, warmup_comments=0, ratio=0, **policy)
    pb["pace"] = dict(comments_per_day=3, min_gap_minutes=60, same_sub_in_a_row=False)
    pb["dm_policy"] = dict(only_after_reply=True, max_chars=500, must_disclose=True, no_links=True, never_from_tiers=["C"])
    pb["style_rules"] = [dict(pattern=r"[-–—]", why="No dashes", level="problem"),
                         dict(pattern=r"\bI (?:use|tried)\b", why="No first hand claims", level="warning")]
    pb["subreddits"]["IndianHaircare"]["examples"] = []
    pb["plan"] = dict(start="2026-12-07", weeks=2, fresh_per_week={"2": [8, 10]}, checklist=["read the thread"], weekly=["check karma"],
                      comments=[dict(id="H1", sub="IndianHaircare", thread="Oiling before washing?", tier="A", week=1,
                                     text="Oil an hour before washing, then a mild shampoo twice."),
                                dict(id="L1", sub="longhair", thread="Split ends help", tier="C", week=1,
                                     text="Trim every eight weeks and sleep on a silk pillowcase."),
                                dict(id="H2", sub="IndianHaircare", thread="Which oil?", tier="A", week=2, promo=True,
                                     text="Coconut works for most, Titru's blend too (full disclosure: I work with Titru).")])
    cm.save(pb)
    return cm.load("titru")


def test_save_checks_the_plan(folder):
    pb = json.loads(json.dumps(PB))
    pb["plan"] = dict(start="2026-12-08", comments=[])
    with pytest.raises(ValueError, match="Monday"):
        cm.save(pb)
    pb["plan"] = dict(start="2026-12-07", comments=[dict(id="A", sub="nowhere", thread="t", tier="A", week=1, text="x")])
    with pytest.raises(ValueError, match="isn't in the playbook"):
        cm.save(pb)
    pb["plan"]["comments"] = [dict(id="A", sub="IndianHaircare", thread="t", tier="A", week=1, text="Titru is great (I work with Titru).")]
    with pytest.raises(ValueError, match="promo"):  # names the product but isn't marked promo
        cm.save(pb)
    pb["style_rules"] = [dict(pattern="-", why="No dashes")]
    pb["plan"]["comments"] = [dict(id="A", sub="IndianHaircare", thread="t", tier="A", week=1, text="a well-known trick")]
    with pytest.raises(ValueError, match="No dashes"):
        cm.save(pb)


def test_style_rules_are_problems_or_warnings(folder):
    pb = planned(folder)
    r = cm.check(pb, "IndianHaircare", "Oil first - then wash.")
    assert not r["ok"] and "No dashes" in r["problems"][0]
    r = cm.check(pb, "IndianHaircare", "I tried oiling overnight and it was too heavy.")
    assert r["ok"] and any("first hand" in w for w in r["warnings"])


def test_pace_holds_comments_across_all_subs(folder):
    planned(folder)
    text = "Oil an hour before washing."
    st = acct(log=[dict(t=NOW - 600, sub="longhair", kind="comment", promo=False)])
    with pytest.raises(cm.Blocked, match="60 min") as e:
        cm.guard(st, "IndianHaircare", text, "comment", now=NOW)
    assert not e.value.rewrite
    cm.guard(st, "IndianHaircare", text, "reply", now=NOW)  # replies aren't paced
    st = acct(log=[dict(t=NOW - 7200, sub="indianhaircare", kind="comment", promo=False)])
    with pytest.raises(cm.Blocked, match="two in a row"):
        cm.guard(st, "IndianHaircare", text, "comment", now=NOW)
    cm.guard(st, "longhair", "Trim every eight weeks.", "comment", now=NOW)
    st = acct(log=[dict(t=NOW - h * 3600, sub=s, kind="comment", promo=False) for h, s in ((2, "a"), (4, "b"), (6, "c"))])
    with pytest.raises(cm.Blocked, match="3 comments"):
        cm.guard(st, "IndianHaircare", text, "comment", now=NOW)


def test_a_window_past_midnight_belongs_to_the_day_it_started():
    s = dict(schedule=dict(tz="Asia/Kolkata", comment_hours=["23-03"], comment_days=["Fri"], post_hours=[], post_days=[]))
    sat_0130 = NOW - 10.5 * 3600  # Sat 12 Dec 01:30 IST: still Friday night
    assert cm.open_now(s, "comment", sat_0130)
    assert not cm.open_now(s, "comment", sat_0130 + DAY)  # Sun 01:30 is Saturday night
    assert not cm.open_now(s, "comment", sat_0130 - 3 * 3600)  # Fri 22:30


def test_promo_has_dates_and_an_account_wide_ratio(folder):
    pb = planned(folder, from_date="2026-12-14", until_date="2026-12-31", account_ratio=10)
    m = cm.mode(pb, "IndianHaircare", acct(log=plain("longhair", 20)), NOW)  # Sat 12 Dec
    assert m["mode"] == "normal" and any("2026-12-14" in w for w in m["why"])
    later = NOW + 3 * DAY
    assert cm.mode(pb, "IndianHaircare", acct(log=plain("longhair", 20)), later)["mode"] == "promo"
    assert cm.mode(pb, "IndianHaircare", acct(log=plain("longhair", 20)), NOW + 30 * DAY)["mode"] == "normal"
    # 1 in 10 across the whole account, not per sub: 9 plain + 1 promo elsewhere means the next one waits
    log = plain("longhair", 9) + [dict(t=NOW - DAY, sub="longhair", kind="comment", promo=True)]
    assert cm.mode(pb, "IndianHaircare", acct(log=log), later)["mode"] == "normal"
    assert cm.account_ratio(pb, acct(log=log)) == dict(limit=10, comments=10, promo=1)


def test_the_plan_says_what_is_due_and_record_ticks_it_off(folder):
    pb = planned(folder)
    st = acct()
    ps = cm.plan_status(pb, st, NOW)  # Sat 12 Dec: week 1
    assert ps["week"] == 1 and ps["dates"] == "2026-12-07 to 2026-12-13" and [d["id"] for d in ps["due"]] == ["H1", "L1"]
    cm.record(st, "IndianHaircare", "comment", "  oil an hour before washing,   then a mild shampoo twice. ", now=NOW)
    assert st.sub_log[-1]["plan"] == "H1"
    ps = cm.plan_status(pb, st, NOW + 7 * DAY)
    assert ps["week"] == 2 and [d["id"] for d in ps["due"]] == ["L1", "H2"] and ps["overdue"] == ["L1"] and ps["done"] == ["H1"]
    assert ps["fresh_plain_this_week"]["target"] == [8, 10] and ps["due"][1]["names_product"]
    assert cm.plan_status(pb, st, NOW + 2 * DAY)["weekly"] == ["check karma"]  # Mondays only
    assert cm.plan_status(pb, st, NOW)["weekly"] == []
    assert cm.status(st)["plan"]["week"] >= 1


def test_dms_follow_the_clients_rules(folder):
    planned(folder)
    st = acct()
    good = "Saw your reply about oiling. Full disclosure, I work with Titru. Is your scalp oily or dry?"
    assert "replied to one of our comments" in cm.dm_block(st, {"username": "x"}, good)
    assert cm.dm_block(st, {"username": "x", "source": "inbound"}, good) is None
    st.engagements = [dict(author="x", title="Split ends help")]
    assert "tier C" in cm.dm_block(st, {"username": "x"}, good)
    st.engagements = [dict(author="y", title="Oiling before washing?")]
    assert cm.dm_block(st, {"username": "y"}, good) is None
    assert "disclosure" in cm.dm_block(st, {"username": "y"}, "Is your scalp oily or dry?").lower() or \
        "work with" in cm.dm_block(st, {"username": "y"}, "Is your scalp oily or dry?")
    assert "links" in cm.dm_block(st, {"username": "y"}, good + " https://titru.in")
    assert "500" in cm.dm_block(st, {"username": "y"}, good + " x" * 300)
    assert cm.dm_block(acct(None), {"username": "y"}, "anything") is None


def test_subs_with_a_karma_minimum_wait_for_it(folder):
    pb = planned(folder)
    assert cm.sub(pb, "IndianHaircare")["min_karma"] == 30 and cm.sub(pb, "longhair")["min_karma"] == 0  # from "30 karma"
    with pytest.raises(cm.Blocked, match="needs 30 karma") as e:
        cm.guard(acct(karma=5), "IndianHaircare", "Oil an hour before washing.", "comment", now=NOW)
    assert not e.value.rewrite and "day 6" in str(e.value)
    cm.guard(acct(karma=5), "longhair", "Trim every eight weeks.", "comment", now=NOW)  # no minimum: keep going
    cm.guard(acct(karma=30), "IndianHaircare", "Oil an hour before washing.", "comment", now=NOW)
    assert [k["sub"] for k in cm.plan_status(pb, acct(karma=5), NOW)["karma_to_build"]] == ["IndianHaircare"]


def test_plain_comments_go_any_day_planned_ones_keep_the_subs_days(folder):
    planned(folder)
    pb = json.loads((folder / "titru.json").read_text())
    pb["pace"]["plain_any_day"] = True
    pb["subreddits"]["longhair"]["schedule"] = dict(tz="Asia/Kolkata", comment_hours=["09-18"], comment_days=["Mon"])
    cm.save(pb)  # NOW is a Saturday, 12:00
    cm.guard(acct(), "longhair", "Silk pillowcases help more than people think.", "comment", now=NOW)
    with pytest.raises(cm.Blocked, match="Mon 09:00"):
        cm.guard(acct(), "longhair", "Trim every eight weeks and sleep on a silk pillowcase.", "comment", now=NOW)  # plan L1
    with pytest.raises(cm.Blocked, match="dead hours"):
        cm.guard(acct(), "longhair", "Silk pillowcases help.", "comment", now=NOW + 8 * 3600)  # 20:00: outside the hours


def test_nine_plain_then_one_mention(folder):
    pb = planned(folder, account_ratio=10)
    assert cm.mode(pb, "IndianHaircare", acct(log=plain("longhair", 8)), NOW)["mode"] == "normal"
    assert cm.mode(pb, "IndianHaircare", acct(log=plain("longhair", 9)), NOW)["mode"] == "promo"
    log = plain("longhair", 9) + [dict(t=NOW - DAY, sub="longhair", kind="comment", promo=True)] + plain("longhair", 8, ago=DAY / 2)
    assert cm.mode(pb, "IndianHaircare", acct(log=log), NOW)["mode"] == "normal"
    assert cm.mode(pb, "IndianHaircare", acct(log=log + plain("longhair", 1, ago=DAY / 3)), NOW)["mode"] == "promo"


def test_a_plain_account_never_names_the_product_and_gets_its_own_share(folder, tmp_path):
    pb = json.loads(json.dumps(PB))
    pb["accounts"] = [dict(profile=6, name="Two", role="promo"), dict(profile=5, name="One", role="plain", pace=dict(comments_per_day=2))]
    pb["pace"] = dict(comments_per_day=5)
    pb["plan"] = dict(start="2026-12-07", comments=[
        dict(id="P", sub="IndianHaircare", thread="Which oil?", tier="A", week=1, promo=True, text=PROMO_TEXT),
        dict(id="A", sub="IndianHaircare", thread="t", tier="A", week=1, lane="plain", text="Oil an hour before washing."),
        dict(id="B", sub="IndianHaircare", thread="t2", tier="A", week=1, lane="promo", text="A mild shampoo, twice.")])
    cm.save(pb)
    pb = cm.load("titru")
    two, one, other = (acct(log=plain("IndianHaircare", 9)) for _ in range(3))
    two.path, one.path, other.path = (str(tmp_path / "profiles" / str(i) / "data" / "pigeon.json") for i in (6, 5, 9))
    assert cm.mode(pb, "IndianHaircare", two, NOW)["mode"] == "promo"
    m = cm.mode(pb, "IndianHaircare", one, NOW)
    assert m["mode"] == "normal" and "plain account" in m["why"][0]
    assert cm.role(pb, other) == "plain"  # not listed: never promotes
    with pytest.raises(cm.Blocked, match="plain account"):
        cm.guard(one, "IndianHaircare", PROMO_TEXT, "comment", "Which oil?", now=NOW)
    assert [d["id"] for d in cm.plan_status(pb, two, NOW)["due"]] == ["P", "B"]
    assert [d["id"] for d in cm.plan_status(pb, one, NOW)["due"]] == ["A"]
    assert cm.account_pace(pb, one)["comments_per_day"] == 2 and cm.account_pace(pb, two)["comments_per_day"] == 5
    one.engagements = [dict(author="y", title="t")]
    assert "plain account" in cm.dm_block(one, {"username": "y"}, "hi")
    pb2 = json.loads(json.dumps(PB))
    pb2["plan"] = dict(start="2026-12-07", comments=[dict(id="P", sub="IndianHaircare", thread="Which oil?", tier="A", week=1, promo=True, lane="plain", text=PROMO_TEXT)])
    with pytest.raises(ValueError, match="lane"):
        cm.save(pb2)


def test_a_young_account_ramps_up_and_names_the_product_once_a_day_at_most(folder):
    pb = json.loads(json.dumps(PB))
    pb["pace"] = dict(comments_per_day=5, ramp={"1": 2, "4": 3, "11": 5})
    pb["promo_policy"] = dict(min_day=1, min_karma=0, warmup_comments=0, ratio=0, max_per_day=1)
    cm.save(pb)
    pb = cm.load("titru")
    assert cm.account_pace(pb, acct(day=2), NOW)["comments_per_day"] == 2
    assert cm.account_pace(pb, acct(day=5), NOW)["comments_per_day"] == 3
    assert cm.account_pace(pb, acct(day=30), NOW)["comments_per_day"] == 5
    st = acct(day=2, log=[dict(t=NOW - h * 3600, sub=s, kind="comment", promo=False) for h, s in ((3, "a"), (6, "b"))])
    with pytest.raises(cm.Blocked, match="2 comments"):
        cm.guard(st, "IndianHaircare", "Oil an hour before washing.", "comment", now=NOW)
    log = [dict(t=NOW - 5 * 3600, sub="longhair", kind="comment", promo=True)]
    m = cm.mode(pb, "IndianHaircare", acct(log=log), NOW)
    assert m["mode"] == "normal" and "last 24 hours" in " ".join(m["why"])
    log[0]["t"] = NOW - 25 * 3600
    assert cm.mode(pb, "IndianHaircare", acct(log=log), NOW)["mode"] == "promo"
