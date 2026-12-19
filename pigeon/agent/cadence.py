"""The three warm-up cadences, and when each day's session happens.

All three run the same ramp and the same six-week plan (campaign.PLAN_TOTALS). They differ only in how much browsing, upvoting and
joining a day asks for, and each day's number is drawn from the cadence's range. The session starts at a random time
inside the waking hours of the account's own country. Both draws are seeded per account and date: two accounts differ, and asking
twice about the same day gives the same answer. An account with no cadence behaves as before (fixed numbers, started by hand,
this computer's clock). Pure logic: no browser."""
from __future__ import annotations

import random
import secrets
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# (low, high) per day, by phase of the default schedule: browsing minutes and joins. Every number is drawn fresh each day, so no two days look the same.
CADENCES: dict[str, dict[str, dict[str, tuple[int, int]]]] = {
    "light": {"Warm up": dict(browse_min=(12, 20), join=(0, 2)),
              "Join the conversation": dict(browse_min=(12, 22), join=(0, 2)),
              "Outreach": dict(browse_min=(10, 18), join=(0, 1))},
    "steady": {"Warm up": dict(browse_min=(15, 30), join=(1, 3)),
               "Join the conversation": dict(browse_min=(15, 28), join=(1, 3)),
               "Outreach": dict(browse_min=(12, 25), join=(0, 2))},
    "active": {"Warm up": dict(browse_min=(25, 40), join=(2, 4)),
               "Join the conversation": dict(browse_min=(25, 40), join=(2, 4)),
               "Outreach": dict(browse_min=(20, 35), join=(1, 3))},
}
RAMP_DAYS = 14  # an account reaches its full cadence on day 14
RAMP_START = 0.5  # and starts at half on day 1
QUIET_DAY_CHANCE = 0.15  # about one day in seven is a quiet one: browsing and joins roughly halved, like a person's off day

# One time zone per country; for wide countries a middle one, so waking hours there are still reasonable at both coasts.
COUNTRY_ZONES = {
    "US": "America/Chicago", "CA": "America/Toronto", "MX": "America/Mexico_City", "BR": "America/Sao_Paulo",
    "AR": "America/Argentina/Buenos_Aires", "GB": "Europe/London", "UK": "Europe/London", "IE": "Europe/Dublin",
    "FR": "Europe/Paris", "DE": "Europe/Berlin", "ES": "Europe/Madrid", "IT": "Europe/Rome", "NL": "Europe/Amsterdam",
    "BE": "Europe/Brussels", "CH": "Europe/Zurich", "AT": "Europe/Vienna", "PT": "Europe/Lisbon", "SE": "Europe/Stockholm",
    "NO": "Europe/Oslo", "DK": "Europe/Copenhagen", "FI": "Europe/Helsinki", "PL": "Europe/Warsaw", "TR": "Europe/Istanbul",
    "AE": "Asia/Dubai", "SA": "Asia/Riyadh", "IL": "Asia/Jerusalem", "IN": "Asia/Kolkata", "PK": "Asia/Karachi",
    "BD": "Asia/Dhaka", "SG": "Asia/Singapore", "MY": "Asia/Kuala_Lumpur", "ID": "Asia/Jakarta", "PH": "Asia/Manila",
    "VN": "Asia/Ho_Chi_Minh", "TH": "Asia/Bangkok", "HK": "Asia/Hong_Kong", "JP": "Asia/Tokyo", "KR": "Asia/Seoul",
    "AU": "Australia/Sydney", "NZ": "Pacific/Auckland", "ZA": "Africa/Johannesburg", "NG": "Africa/Lagos",
    "KE": "Africa/Nairobi", "EG": "Africa/Cairo",
}


def zone_for(country: str = "", timezone: str = "") -> str:
    """A checked IANA time zone from a zone name or a two-letter country code. Raises ValueError for one we don't know."""
    if timezone:
        try:
            ZoneInfo(timezone)
        except Exception:
            raise ValueError(f"unknown time zone {timezone!r} (e.g. America/New_York)")
        return timezone
    code = (country or "").strip().upper()
    if code not in COUNTRY_ZONES:
        raise ValueError(f"unknown country {country!r}: use a two-letter code ({', '.join(sorted(COUNTRY_ZONES))}) or timezone=")
    return COUNTRY_ZONES[code]


def zone_name(camp: dict) -> str | None:
    """The account's time zone: the one set by hand, else the one its browser showed (it follows the proxy's exit IP)."""
    return camp.get("timezone") or camp.get("browser_timezone")


def wall(camp: dict, now: float | None = None) -> datetime:
    """The clock this account lives by: its country's if it has a cadence, else this computer's."""
    now = time.time() if now is None else now
    zone = zone_name(camp) if camp.get("cadence") else None
    return datetime.fromtimestamp(now, ZoneInfo(zone) if zone else None)


def date_of(camp: dict, now: float | None = None) -> str:
    return wall(camp, now).strftime("%Y-%m-%d")


def new_seed() -> str:
    return secrets.token_hex(8)


def ramp(day: int) -> float:
    """How far an account has ramped up on its campaign day: half of the cadence's numbers on day 1, all of them from day 14 on."""
    return RAMP_START + (1 - RAMP_START) * min(1.0, (max(1, day) - 1) / (RAMP_DAYS - 1))


def draw(camp: dict, phase: str, date: str, day: int = RAMP_DAYS) -> dict:
    """Today's browsing minutes and joins for this account's cadence ({} without one), drawn from the
    cadence's ranges, scaled by the ramp for campaign day `day`. Seeded per account and date, so asking twice about the same day
    gives the same answer."""
    ranges = CADENCES.get(camp.get("cadence") or "", {}).get(phase, {})
    quiet = random.Random(f"{camp.get('seed')}:{date}:quiet").random() < QUIET_DAY_CHANCE
    out = {}
    for k, (lo, hi) in ranges.items():
        n = round(random.Random(f"{camp.get('seed')}:{date}:{k}").randint(lo, hi) * ramp(day))
        out[k] = round(n / 2) if quiet and k in ("browse_min", "join") else n
    return out


def window(camp: dict, settings: dict, date: str) -> tuple[datetime, datetime] | None:
    """The waking hours of one date in the account's country. None while the country isn't known."""
    zone = zone_name(camp)
    if not zone:
        return None
    start, end = settings["active_start"], settings["active_end"]
    opens = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=ZoneInfo(zone)) + timedelta(hours=start)
    return opens, opens + timedelta(hours=(end - start) % 24 or 24)


PHASE_SPLITS = {3: [[0.3, 0.4, 0.3], [0.3, 0.3, 0.4], [0.4, 0.3, 0.3]], 2: [[0.3, 0.7], [0.7, 0.3]]}
PHASE_GAP_HOURS = [(2, 3), (4, 5)]  # between two phases of one day: 2-3 hours or 4-5 hours, picked at random


def phase_plan(camp: dict, date: str) -> dict:
    """How one day's work is split across browser sessions: 2 or 3 phases with a random split, and the gap (seconds) after each
    phase but the last. Seeded per account and date: the same day always has the same plan, and days differ."""
    rng = random.Random(f"{camp.get('seed')}:{date}:phases")
    n = rng.choice([2, 3])
    shares = rng.choice(PHASE_SPLITS[n])
    gaps = []
    for _ in range(n - 1):
        lo, hi = rng.choice(PHASE_GAP_HOURS)
        gaps.append(round(rng.uniform(lo, hi) * 3600))
    return dict(shares=shares, gaps=gaps)


def session_time(camp: dict, settings: dict, date: str) -> datetime | None:
    """When that date's session starts: a random minute of the waking hours, early enough to finish inside them.
    An account with start_hour set (e.g. 9) starts within the first 20 minutes of that hour instead, every day."""
    w = window(camp, settings, date)
    if not w:
        return None
    if camp.get("start_hour") is not None:
        base = w[0].replace(hour=0) + timedelta(hours=float(camp["start_hour"]))
        return base + timedelta(minutes=random.Random(f"{camp.get('seed')}:{date}:time").randrange(20))
    span = int((w[1] - w[0]).total_seconds() // 60)
    room = max(1, span - int(settings.get("session_minutes") or 30))
    return w[0] + timedelta(minutes=random.Random(f"{camp.get('seed')}:{date}:time").randrange(room))


def next_session(camp: dict, settings: dict, now: float | None = None) -> datetime | None:
    """The next start still to come, or today's if it is overdue and the waking hours aren't over."""
    if not camp.get("cadence") or not zone_name(camp):
        return None
    now = time.time() if now is None else now
    day = wall(camp, now).date()
    for offset in (-1, 0, 1, 2):  # -1: waking hours that run past midnight
        date = (day + timedelta(days=offset)).isoformat()
        at, w = session_time(camp, settings, date), window(camp, settings, date)
        if camp.get("ran") == date or now >= w[1].timestamp() or at.timestamp() < camp.get("cadence_since", 0):
            continue
        return at
    return None
