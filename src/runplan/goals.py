"""Usage goals: what the owner wants from a pool right now.

The default is save: keep the pool's reserve in hand. A spend goal says "use this pool up to a
target by a deadline", for the stretch before quota expires. Only the owner declares one. It lives
in goals.ini beside picks.ini and expires at its deadline, so a sprint cannot carry over.
"""
import configparser
import datetime as dt
import math
import os
import re
import tempfile
import time
from io import StringIO

from . import config_dir

ON_PACE = 0.10            # a burn within 10% of the needed rate counts as on pace
JUDGE_POINTS = 5.0        # judge the burn over a stretch in which the goal's line moves this far
JUDGE_MIN_S = 3600        # ... and over no less than an hour

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_UNIT_S = {"w": 604800, "d": 86400, "h": 3600, "m": 60}
# A unit may follow straight on from the last one ("1h30m") and may be spelled out ("30min").
_UNIT = r"(?:w(?:eeks?)?|d(?:ays?)?|h(?:(?:ou)?rs?)?|m(?:in(?:ute)?s?)?)(?![a-z])"
_DUR_RX = re.compile(rf"(\d+(?:\.\d+)?)\s*({_UNIT})", re.I)
_REL_RX = re.compile(rf"^\+\s*(?:\d+(?:\.\d+)?\s*{_UNIT}\s*)+$", re.I)  # '--by' takes the same units
MAX_AHEAD_S = 366 * 86400  # a deadline further off than this is refused


def _duration(text):
    """Seconds in '1h30m', '5h 9m' or '2 days'; 0 when there is none."""
    return sum(float(n) * _UNIT_S[u[0].lower()] for n, u in _DUR_RX.findall(text))


def goals_path():
    return config_dir() / "goals.ini"


# ---------------------------------------------------------------- times

def iso_utc(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    """ISO text -> epoch seconds; a time without a zone is local. None when it is not ISO."""
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.astimezone()
    ts = t.timestamp()
    return ts if ts > 86400 else None  # ignore the 1970 placeholder some CLIs send


def parse_reset(val, now):
    """A window's reset as epoch seconds, or None when it cannot be told.

    Reads an epoch number, ISO text, 'resets in 5h 9m', 'resets Dec 13 at 10pm' and 'resets 4pm'.
    """
    if val is None or val == "" or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        try:
            ts = float(val)
        except OverflowError:
            return None
        return ts if math.isfinite(ts) and ts > 86400 else None
    s = str(val).strip()
    ts = parse_iso(s)
    if ts is not None:
        return ts
    low = s.lower()
    if " in " in f" {low}":
        secs = _duration(f" {low}".split(" in ", 1)[1])
        return now + secs if secs else None
    local = dt.datetime.fromtimestamp(now)
    m = re.search(r"([a-z]{3})[a-z]*\s+(\d{1,2}),?(?:\s+at)?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", low)
    try:
        if m and m.group(1) not in _MONTHS:
            return None  # a date we cannot read is unknown, not "today"
        if m:
            cand = local.replace(month=_MONTHS[m.group(1)], day=int(m.group(2)),
                                 hour=_hour(m.group(3), m.group(5)), minute=int(m.group(4) or 0),
                                 second=0, microsecond=0)
            if cand.timestamp() < now - 86400 * 180:  # a January date read in December
                cand = cand.replace(year=cand.year + 1)
            return cand.timestamp()
        m = re.search(r"(?<![\d:])(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", low)
        if m:
            cand = local.replace(hour=_hour(m.group(1), m.group(3)), minute=int(m.group(2) or 0),
                                 second=0, microsecond=0)
            if cand.timestamp() <= now:
                cand += dt.timedelta(days=1)
            return cand.timestamp()
    except ValueError:
        return None
    return None


def _hour(text, ampm):
    hour = int(text) % 12 if ampm else int(text)
    return hour + 12 if ampm == "pm" else hour


_AMPM_RX = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", re.I)  # 9am, 11:30 pm, 12 a.m.
_NAMED = {"midnight": (0, 0), "noon": (12, 0)}
# Every refusal lists these, so whoever typed the deadline sees what would have worked.
_BY_TIMES = ("HH:MM (24-hour), 11:30pm, 12am, noon or midnight (the next one), +6h or +1h30m, "
             "a date-time 'YYYY-MM-DD HH:MM' (local) or an ISO time")
_BY_FORMS = _BY_TIMES + ", or reset"


def _next_clock(hour, minute, now):
    """The next local hour:minute after now: today's while it is still ahead, otherwise tomorrow's."""
    local = dt.datetime.fromtimestamp(now)
    cand = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand <= local:  # wall clock: a time skipped by today's DST change has passed too
        again = cand.replace(fold=1).timestamp()  # an hour the clocks repeat shows it a second time
        if again > now and dt.datetime.fromtimestamp(again) == cand:
            return again
        cand += dt.timedelta(days=1)
    return cand.timestamp()


def parse_by(s, now, reset_ts=None):
    """A deadline as epoch seconds. Raises ValueError with the reason.

    Takes 'HH:MM' (24-hour), '11:30pm', '12 a.m.', 'noon' or 'midnight' (each the next one), '+6h',
    a date-time such as '2026-12-16 00:00' or an ISO time (local unless it names a zone), or 'reset'.
    """
    s = (s or "").strip()
    low = s.lower()
    if low == "reset":
        if not reset_ts:
            raise ValueError(f"no reset time is known for this pool; pass --by {_BY_TIMES}")
        return float(reset_ts)
    if low in _NAMED:
        return _next_clock(*_NAMED[low], now)
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"bad --by {s!r}: a 24-hour time runs 00:00-23:59; use {_BY_FORMS}")
        return _next_clock(hh, mm, now)
    m = _AMPM_RX.fullmatch(s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2) or 0)
        if not (1 <= hh <= 12 and 0 <= mm <= 59):
            raise ValueError(f"bad --by {s!r}: with am or pm the hour is 1-12 and the minutes 00-59 "
                             f"(12am is midnight, 12pm is noon); use {_BY_FORMS}")
        return _next_clock(_hour(hh, m.group(3).lower() + "m"), mm, now)
    if _REL_RX.match(s):
        secs = _duration(s)
        if secs <= 0:
            raise ValueError(f"--by {s!r} must be a positive duration")
        if secs > MAX_AHEAD_S:  # checked before adding: a huge number overflows a date
            raise ValueError(_TOO_FAR.format(s))
        return now + secs
    ts = parse_iso(s)
    if ts is None:
        raise ValueError(f"bad --by {s!r}; use {_BY_FORMS}")
    if ts - now > MAX_AHEAD_S:
        raise ValueError(_TOO_FAR.format(s))
    return ts


_TOO_FAR = "--by {!r} is more than a year away; a deadline more than a year away is not accepted"


def local_when(ts, now):
    """'22:00' within 20 hours, 'Sun 22:00' within six days, otherwise 'Dec 20 22:00' (local time)."""
    lt = time.localtime(ts)
    gap = abs(ts - now)
    if gap < 20 * 3600:
        return time.strftime("%H:%M", lt)
    return time.strftime("%a %H:%M" if gap < 6 * 86400 else "%b %d %H:%M", lt)


# ---------------------------------------------------------------- storage

def _parser():
    # Every section is one pool. A private default section keeps [DEFAULT] from leaking into the others.
    return configparser.ConfigParser(interpolation=None, default_section="~runplan-defaults~")


def _read():
    cp = _parser()
    try:
        cp.read(goals_path(), encoding="utf-8")
    except (configparser.Error, UnicodeDecodeError):
        return _parser()  # an unreadable file means no goals
    return cp


def _write(cp):
    path = goals_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = StringIO()
    cp.write(buf)
    fd, tmp = tempfile.mkstemp(prefix=".goals.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(buf.getvalue())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _goal(section):
    if (section.get("mode") or "").strip().lower() != "spend":
        return None
    try:
        to = float(section.get("to", "100"))
    except ValueError:
        return None
    by_ts = parse_iso(section.get("by"))
    if by_ts is None or not math.isfinite(to) or not 0 < to <= 100:
        return None
    return {"mode": "spend", "to": to, "by": iso_utc(by_ts), "by_ts": by_ts,
            "set": section.get("set", ""), "owner_said": section.get("owner_said", "")}


def load_goals(now=None):
    """Active spend goals: {pool: {"mode", "to", "by", "by_ts", "set", "owner_said"}}. A pool not listed is on save."""
    now = time.time() if now is None else now
    cp = _read()
    out = {}
    for pool in cp.sections():
        g = _goal(cp[pool])
        if g and g["by_ts"] > now:
            out[pool] = g
    return out


def set_spend(deadlines, to=100.0, owner_said="", now=None):
    """Declare a spend goal for each pool in {pool: deadline epoch}. Goals past their deadline are dropped."""
    now = time.time() if now is None else now
    to = float(to)
    if not math.isfinite(to) or not 0 < to <= 100:
        raise ValueError(f"--to must be above 0 and at most 100 (percent used), got {to:g}")
    for pool, by_ts in deadlines.items():
        if not by_ts or not math.isfinite(by_ts) or by_ts <= now:
            raise ValueError(f"the deadline for {pool} is not in the future")
    cp = _read()
    for pool in list(cp.sections()):
        g = _goal(cp[pool])
        if g is None or g["by_ts"] <= now:
            cp.remove_section(pool)
    for pool, by_ts in deadlines.items():
        if cp.has_section(pool):
            cp.remove_section(pool)
        cp.add_section(pool)
        cp[pool].update({"mode": "spend", "to": f"{to:g}", "by": iso_utc(by_ts), "set": iso_utc(now),
                         "owner_said": " ".join((owner_said or "").split())})
    _write(cp)
    return load_goals(now)


def clear_goals(pools):
    """Back to save. Returns the pools that had a goal on file."""
    cp = _read()
    had = [p for p in pools if cp.has_section(p)]
    if had:
        for p in had:
            cp.remove_section(p)
        _write(cp)
    return had


# ---------------------------------------------------------------- judgement

def judge_window(goal, left, now):
    """Seconds of history to measure the burn over: long enough for the goal's line to move JUDGE_POINTS."""
    to_spend = (left or 0.0) - (100.0 - goal["to"])
    secs = goal["by_ts"] - now
    if to_spend <= 0 or secs <= 0:
        return JUDGE_MIN_S
    return max(JUDGE_MIN_S, JUDGE_POINTS / (to_spend / secs))


def judge(goal, left, burn, now):
    """Where a spend goal stands.

    left: percent left now (None when unknown). burn: (points per hour, seconds measured) or None.
    -> {"status", "to_spend", "needed_hr", "rate_hr", "rate_span_s", "unused", "early_s"} where status is
    reached | early | on pace | behind | unknown, `unused` is the percent projected to be left above
    the target at the deadline and `early_s` is how long before the deadline the target is reached.
    """
    out = {"status": "unknown", "to_spend": None, "needed_hr": None, "rate_hr": None,
           "rate_span_s": None, "unused": None, "early_s": None}
    if left is None:
        return out
    to_spend = round(left - (100.0 - goal["to"]), 1)
    out["to_spend"] = max(to_spend, 0.0)
    if to_spend <= 0:
        out["status"] = "reached"
        return out
    secs = max(goal["by_ts"] - now, 1.0)
    needed = to_spend / (secs / 3600.0)
    out["needed_hr"] = round(needed, 2)
    if burn is None:
        return out
    rate, span_s = burn
    out["rate_hr"], out["rate_span_s"] = round(rate, 2), round(span_s)
    if rate >= needed * (1 + ON_PACE):
        out["status"] = "early"
        out["early_s"] = round(secs - to_spend / rate * 3600.0)
    elif rate <= needed * (1 - ON_PACE):
        out["status"] = "behind"
        out["unused"] = round(to_spend - rate * secs / 3600.0, 1)
    else:
        out["status"] = "on pace"
    return out
