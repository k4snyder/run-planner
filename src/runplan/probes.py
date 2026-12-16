"""Zero-cost usage probes (parallel), cache, manual budgets, and rolling burn-rate pace."""
from concurrent.futures import ThreadPoolExecutor
import configparser
import datetime as dt
import json
import math
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import cache_path, config_dir
from . import goals as goals_mod
from .picks import cli_binary

CACHE_TTL = 300           # seconds
STALE_BUDGET_DAYS = 7
HISTORY_LIMIT = 60        # rolling probe snapshots for burn-rate estimates
HISTORY_WINDOW_S = 21600  # 6 hours lookback
MIN_PACE_SPAN_S = 300     # require >= 5 min between snapshots before projecting rate
RECENT_WINDOW_S = 3600    # a burst is judged over the last hour
RECENT_MIN_SPAN_S = 900   # ... from a snapshot at least 15 min old, so one request is not a rate
RECENT_MIN_DROP = 3.0     # points the last hour must lose (for credits: percent of the credit floor)
BURST_FACTOR = 2.0        # show the recent rate once it is this many times the long-run rate
RESET_JITTER = 1.0        # a reading may come back this much higher without counting as a reset


def _atomic_write(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def fmt_duration(seconds):
    if seconds is None or seconds < 0:
        return ""
    mins = int(round(seconds / 60.0))
    if mins < 60:
        return f"{max(1, mins)}m"
    hours = mins / 60.0
    if hours < 48:
        h = int(hours)
        m = mins - h * 60
        return f"{h}h {m}m" if (h < 10 and m >= 5) else f"{hours:.0f}h"
    days = int(hours // 24)
    rem_h = int(round(hours - days * 24))
    return f"{days}d {rem_h}h" if rem_h else f"{days}d"


def iso_to_ts(s):
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        ts = t.timestamp()
        return ts if ts > 86400 else None  # ignore Unix epoch placeholder (1970-01-01)
    except ValueError:
        return None


def fmt_reset(val, now_ts=None):
    if not val:
        return ""
    if isinstance(val, (int, float)):
        now = time.time() if now_ts is None else now_ts
        delta = val - now
        return f"resets in {fmt_duration(delta)}" if delta > 0 else "resetting"
    s = str(val).strip()
    ts = iso_to_ts(s)
    if ts is not None:
        now = time.time() if now_ts is None else now_ts
        delta = ts - now
        return f"resets in {fmt_duration(delta)}" if delta > 0 else "resetting"
    return s if s.lower().startswith("resets") else f"resets {s}"


# ---------------------------------------------------------------- probes
# Each probe returns {"windows": {name: pct_left}, "details": {name: [...]}, "credits": float|None, "note": str}

def parse_claude_usage(text):
    windows, details = {}, {}
    pat = r"Current (week|session)[^(\n]*\(([^)]+)\)\s*[:\-]\s*(\d+(?:\.\d+)?)% used(?:[^\n]*?(resets [^\n·(]+))?"
    for m in re.finditer(pat, text, re.I):
        kind, label, used = m.group(1).lower(), m.group(2).strip(), float(m.group(3))
        left = round(100.0 - used, 1)
        reset = (m.group(4) or "").strip()
        windows[label] = left
        details.setdefault(label, []).append({"label": kind, "left": left, "reset": reset})
    for m in re.finditer(r"Current session\s*[:\-]\s*(\d+(?:\.\d+)?)% used(?:[^\n]*?(resets [^\n·(]+))?", text, re.I):
        left = round(100.0 - float(m.group(1)), 1)
        reset = (m.group(2) or "").strip()
        windows["session"] = left
        details["session"] = [{"label": "5h", "left": left, "reset": reset}]
    if not windows:
        raise ValueError("no '% used' lines in claude /usage output")
    return {"windows": windows, "details": details, "credits": None, "note": ""}


def probe_claude():
    exe = shutil.which("claude") or "claude"
    out = subprocess.run([exe, "-p", "/usage", "--output-format", "json"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace",
                         timeout=60, stdin=subprocess.DEVNULL)
    if out.returncode != 0:
        raise RuntimeError(f"claude /usage exited {out.returncode}")
    return parse_claude_usage(json.loads(out.stdout).get("result") or "")


def parse_agy_usage(data):
    windows, details = {}, {}
    for g in data["command"]["data"]["groups"]:
        buckets = []
        for b in g["buckets"]:
            left = round(b["remaining_fraction"] * 100.0, 1)
            buckets.append({"label": b.get("window") or b.get("id", "?"), "left": left,
                            "reset": b.get("reset_time") or ""})
        if buckets:
            windows[g["name"]] = min(b["left"] for b in buckets)
            details[g["name"]] = buckets
    return {"windows": windows, "details": details, "credits": None, "note": ""}


def probe_agy():
    exe = shutil.which("agy") or "agy"
    out = subprocess.run([exe, "usage", "--json"], capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL)
    if out.returncode != 0:
        raise RuntimeError(f"agy usage exited {out.returncode}")
    return parse_agy_usage(json.loads(out.stdout))


def _codex_window(slot, minutes):
    """Codex can return a weekly limit in either slot, even on its own."""
    if minutes == 300:
        return "5h"
    if minutes == 10080:
        return "weekly"
    if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0:
        return f"codex {slot} ({minutes} min)"
    return f"codex {slot} (duration unknown)"


def parse_codex_limits(result):
    rl = result["rateLimits"]
    windows, details = {}, {}
    for key in ("primary", "secondary"):
        w = rl.get(key)
        if w:
            left = round(100.0 - float(w["usedPercent"]), 1)
            label = _codex_window(key, w.get("windowDurationMins"))
            windows[label] = min(left, windows.get(label, left))
            details.setdefault(label, []).append({"label": label, "left": left, "reset": w.get("resetsAt")})
    cr = rl.get("credits") or {}
    credits = float(cr["balance"]) if cr.get("hasCredits") and cr.get("balance") is not None else 0.0
    unlimited = bool(cr.get("unlimited"))
    if unlimited:
        credits = "unlimited"
    note = "plan limit reached, running on credits" if not result.get("ordinaryUsageAllowed", True) else ""
    return {"windows": windows, "details": details, "credits": credits, "note": note}


def _jsonrpc_stdio(argv, msgs, want_id, timeout, what):
    """Write JSON-RPC lines to a CLI's stdio server and return the reply whose id is want_id (cross-platform)."""
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
    q = queue.Queue()

    def _reader():
        try:
            for line in p.stdout:
                q.put(line)
        except (OSError, ValueError):
            pass
        finally:
            q.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    try:
        p.stdin.write("".join(json.dumps(m) + "\n" for m in msgs))
        p.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                line = q.get(timeout=remaining)
            except queue.Empty:
                break
            if line is None:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == want_id:
                return msg
        raise TimeoutError(f"{what} gave no answer")
    finally:
        for stream in (p.stdin, p.stdout):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        p.kill()
        p.wait()


def probe_codex(timeout=20):
    """Ask `codex app-server` (JSON-RPC over stdio) for account/rateLimits/read (cross-platform)."""
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"clientInfo": {"name": "runplan", "version": "0.2"}}},
        {"jsonrpc": "2.0", "method": "initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"},
    ]
    exe = shutil.which("codex") or "codex"
    msg = _jsonrpc_stdio([exe, "app-server"], msgs, 2, timeout, "codex app-server")
    if "error" in msg:
        raise RuntimeError(msg["error"].get("message", "codex error"))
    return parse_codex_limits(msg["result"])


_GROK_PERIODS = {"USAGE_PERIOD_TYPE_WEEKLY": "weekly", "USAGE_PERIOD_TYPE_MONTHLY": "monthly",
                 "USAGE_PERIOD_TYPE_DAILY": "daily"}


def _num(v):
    """A finite number, also from Grok's {"val": n} wrappers; otherwise None."""
    if isinstance(v, dict):
        v = v.get("val")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def parse_grok_billing(result):
    """Grok Build's `_x.ai/billing` answer: percent of the plan's period used, the period and its end.
    No percentage (and no on-demand cap to divide by) is unknown usage, never 100% left."""
    cfg = (result or {}).get("config") if isinstance(result, dict) else None
    if not isinstance(cfg, dict):
        raise ValueError("grok billing has no config")
    used = _num(cfg.get("creditUsagePercent"))
    if used is None:
        cap, spent = _num(cfg.get("onDemandCap")), _num(cfg.get("onDemandUsed"))
        if cap and cap > 0 and spent is not None:
            used = spent / cap * 100.0
    if used is None:
        raise ValueError("grok billing gave no usage percent")
    period = cfg.get("currentPeriod") if isinstance(cfg.get("currentPeriod"), dict) else {}
    ptype = str(period.get("type") or "")
    label = _GROK_PERIODS.get(ptype) or (ptype.replace("USAGE_PERIOD_TYPE_", "").lower() or "plan")
    reset = period.get("end") or cfg.get("billingPeriodEnd") or ""
    left = round(min(100.0, max(0.0, 100.0 - used)), 1)
    return {"windows": {label: left}, "details": {label: [{"label": label, "left": left, "reset": reset}]},
            "credits": None, "note": ""}


def probe_grok(timeout=20):
    """Ask Grok Build's agent server (`grok agent stdio`, ACP JSON-RPC) for `_x.ai/billing`. No prompt is sent,
    so it spends no tokens. Grok Build's own `grok usage` needs its daemon route; this works on either route."""
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": 1, "clientCapabilities": {}}},
        {"jsonrpc": "2.0", "id": 2, "method": "_x.ai/billing", "params": {}},
    ]
    exe = shutil.which("grok") or "grok"
    msg = _jsonrpc_stdio([exe, "agent", "stdio"], msgs, 2, timeout, "grok agent stdio")
    err = msg.get("error")
    if isinstance(err, dict):
        if err.get("code") == -32601:
            raise RuntimeError("this grok has no billing method; update grok or set a manual budget")
        raise RuntimeError(err.get("message", "grok error"))
    return parse_grok_billing(msg.get("result"))


PROBES = {"claude": probe_claude, "agy": probe_agy, "codex": probe_codex, "grok": probe_grok}


# ---------------------------------------------------------------- history / pace

def history_path():
    return cache_path().with_name("history.jsonl")


def load_history(path=None):
    p = Path(path) if path else history_path()
    if not p.exists():
        return []
    rows = []
    for ln in p.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(ln))
        except ValueError:
            continue
    return rows


def record_history(states, now_ts=None, path=None):
    p = Path(path) if path else history_path()
    now = time.time() if now_ts is None else now_ts
    rows = load_history(p)
    if rows and now - rows[-1].get("ts", 0) < 60:
        return rows
    snap = {}
    for n, s in states.items():
        cr = s["credits"] if isinstance(s["credits"], (int, float)) else None
        if s["left"] is not None or cr not in (None, 0.0):
            snap[n] = {"left": s["left"], "credits": cr}
    if not snap:
        return rows
    rows.append({"ts": round(now, 1), "pools": snap})
    rows = rows[-HISTORY_LIMIT:]
    _atomic_write(p, "".join(json.dumps(r, allow_nan=False) + "\n" for r in rows))
    return rows


def _since_reset(pts, cur):
    """Snapshots since the last reset, newest first. A small upward wobble is not a reset."""
    seg, high = [], cur
    for ts, val in reversed(pts):
        if val + RESET_JITTER < high:  # the window reset after this snapshot
            break
        seg.append((ts, val))
        high = max(high, val)
    return seg


def _rate(points, cur, now, min_span_s, min_drop):
    """(burn per hour, seconds covered) measured from the highest snapshot at least min_span_s old.

    points are newest first. The oldest of equal highs is used, so a flat stretch before the burn
    counts, and a snapshot on the low side of a wobble never becomes the starting point.
    None when no snapshot is old enough or the drop is too small to trust.
    """
    peak = None
    for ts, val in points:
        if now - ts >= min_span_s and (peak is None or val >= peak[1]):
            peak = (ts, val)
    if peak is None or peak[1] - cur < min_drop:
        return None
    span_s = now - peak[0]
    return (peak[1] - cur) / (span_s / 3600.0), span_s


def _fmt_rate(rate_hr, unit):
    return f"{rate_hr:.1f} {unit}" if rate_hr < 100 else f"{rate_hr:,.0f} {unit}"


def compute_pace(history, pool_name, state, pool_cfg, now_ts=None):
    """Estimate burn rate and ETA to reserve/floor from passive probe snapshots.

    The long-run rate runs from the high-water mark since the last reset. When the last hour burned
    at least BURST_FACTOR times faster, both rates are shown and the ETA uses the recent one.
    """
    now = time.time() if now_ts is None else now_ts
    cutoff = now - HISTORY_WINDOW_S
    cr = state.get("credits")
    use_credits = (state["left"] == 0.0 and isinstance(cr, (int, float))
                   and cr > 0 and "min_credits" in pool_cfg)
    key = "credits" if use_credits else "left"
    cur = state.get(key)
    if not isinstance(cur, (int, float)):
        return ""
    pts = []
    for r in history:
        ts = r.get("ts", 0)
        val = (r.get("pools") or {}).get(pool_name, {}).get(key)
        if ts >= cutoff and ts < now and isinstance(val, (int, float)):
            pts.append((ts, float(val)))
    seg = _since_reset(pts, cur)
    long_run = _rate(seg, cur, now, MIN_PACE_SPAN_S, 0.5)
    if not long_run:
        return ""
    rate_hr, span_s = long_run
    floor = pool_cfg["min_credits"] if use_credits else pool_cfg["reserve"]
    unit = "credits/hr" if use_credits else "%/hr"
    shown = _fmt_rate(rate_hr, unit)
    last_hour = [p for p in seg if p[0] >= now - RECENT_WINDOW_S]
    min_drop = RECENT_MIN_DROP * (floor / 100.0 if use_credits else 1.0)
    recent = _rate(last_hour, cur, now, RECENT_MIN_SPAN_S, min_drop)
    if recent and recent[0] >= BURST_FACTOR * rate_hr:
        shown = (f"{_fmt_rate(recent[0], unit)} in the last {fmt_duration(recent[1])} "
                 f"(~{shown} over {fmt_duration(span_s)})")
        rate_hr = recent[0]
    rem = cur - floor
    if rem <= 0:
        return f"burn ~{shown} (at floor)"
    eta = fmt_duration((rem / rate_hr) * 3600.0)
    label = f"{floor:,.0f} floor" if use_credits else f"{floor:.0f}% reserve"
    return f"burn ~{shown} -> hits {label} in ~{eta}"


def burn_over(history, pool_name, cur, now, window_s):
    """(points per hour, seconds measured) for a pool's percent over about the last window_s.

    Unlike the pace line this may be zero: a stall is what a spend goal has to see. Measured from
    the highest snapshot inside the window, or from the newest older one when the window holds
    none. None without a snapshot at least MIN_PACE_SPAN_S old.
    """
    if not isinstance(cur, (int, float)):
        return None
    pts = []
    for r in history:
        ts = r.get("ts", 0)
        val = (r.get("pools") or {}).get(pool_name, {}).get("left")
        if now - HISTORY_WINDOW_S <= ts < now and isinstance(val, (int, float)):
            pts.append((ts, float(val)))
    seg = [p for p in _since_reset(pts, cur) if now - p[0] >= MIN_PACE_SPAN_S]
    inside = [p for p in seg if p[0] >= now - window_s]
    got = _rate(inside or seg[:1], cur, now, MIN_PACE_SPAN_S, float("-inf"))
    return (max(got[0], 0.0), got[1]) if got else None


def goal_pace(goal):
    """The pace sentence for a pool with a spend goal: the burn against the rate the goal needs."""
    if goal.get("needed_hr") is None:
        return ""
    need = f"needs ~{_fmt_rate(goal['needed_hr'], '%/hr')}"
    if goal.get("rate_hr") is None:
        return f"{need} (no burn measured yet)"
    span = fmt_duration(goal["rate_span_s"])
    burn = f"burn ~{_fmt_rate(goal['rate_hr'], '%/hr')} over {span}" if goal["rate_hr"] >= 0.05 else f"no burn over {span}"
    if goal["status"] == "early":
        tail = f"reaches it ~{fmt_duration(goal['early_s'])} early"
    elif goal["status"] == "behind":
        tail = f"~{goal['unused']:.0f}% unused at the deadline"
    else:
        tail = "on pace"
    return f"{burn}, {need} -> {tail}"


def binding_reset(state):
    """The reset (epoch seconds) of the window that sets the pool's percent left, or None when unknown."""
    wins = state.get("windows") or []
    return min(wins, key=lambda w: w["left"]).get("reset_ts") if wins else None


def _run_one(fn):
    try:
        return fn()
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def read_probes(names, fresh=False, probes=None, installed_fn=None):
    probes = probes or PROBES
    installed_fn = installed_fn or (lambda b: shutil.which(b) is not None)
    cp = cache_path()
    now = time.time()
    cache = {}
    if not fresh and cp.exists():
        try:
            cache = json.loads(cp.read_text(encoding="utf-8"))
        except ValueError:
            cache = {}
    out, to_run = {}, []
    for n in sorted(set(names)):
        if not installed_fn(n):
            out[n] = {"not_installed": True}
            continue
        entry = cache.get(n)
        entry_ts = entry.get("_ts", cp.stat().st_mtime if cp.exists() else 0) if isinstance(entry, dict) else 0
        if (entry and "error" not in entry and not entry.get("not_installed")
                and now - entry_ts < CACHE_TTL):
            out[n] = entry
        else:
            to_run.append(n)
    if to_run:
        if len(to_run) == 1:
            res = _run_one(probes[to_run[0]])
            res["_ts"] = round(now, 1)
            out[to_run[0]] = res
        else:
            with ThreadPoolExecutor(max_workers=len(to_run)) as pool:
                futs = {n: pool.submit(_run_one, probes[n]) for n in to_run}
                for n, f in futs.items():
                    res = f.result()
                    res["_ts"] = round(now, 1)
                    out[n] = res
        merged = {**cache, **out}
        _atomic_write(cp, json.dumps(merged, allow_nan=False))
    return out


# ---------------------------------------------------------------- budgets

def budgets_path():
    return config_dir() / "budgets.ini"


def load_budgets():
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(budgets_path(), encoding="utf-8")
    return {s: dict(cp[s]) for s in cp.sections()}


def set_budget(pool, left):
    val = float(left)
    if not math.isfinite(val) or val < 0 or val > 100:
        raise SystemExit(f"budget: percent must be between 0 and 100, got {left!r}")
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(budgets_path(), encoding="utf-8")
    if not cp.has_section(pool):
        cp.add_section(pool)
    cp[pool]["left"] = str(val)
    cp[pool]["set_on"] = dt.date.today().isoformat()
    bp = budgets_path()
    bp.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".budgets.", dir=str(bp.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            cp.write(f)
        os.replace(tmp, bp)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _parse_budget_left(b):
    try:
        val = float(b["left"])
        return val if math.isfinite(val) else None
    except (KeyError, ValueError, TypeError):
        return None


# ---------------------------------------------------------------- pool state

def pool_states(picks, fresh=False, probes=None, budgets=None, today=None, installed_fn=None,
                history=None, now_ts=None, goals=None):
    """-> {pool: {"left", "credits", "source", "warn", "installed", "windows", "pace", "goal"}}

    "goal" is None on save (the default). Under an active spend goal it holds the goal and where it
    stands (see goals.judge), and "pace" compares the burn with the rate the goal needs.
    """
    today = today or dt.date.today()
    now = time.time() if now_ts is None else now_ts
    installed_fn = installed_fn or (lambda b: shutil.which(b) is not None)
    budgets = load_budgets() if budgets is None else budgets
    names = [p["probe"] for p in picks["pools"].values() if p.get("probe", "manual") not in ("manual", "unlimited")]
    readings = read_probes(names, fresh=fresh, probes=probes, installed_fn=installed_fn) if names else {}
    states = {}
    for name, p in picks["pools"].items():
        kind = p.get("probe", "manual")
        st = {"left": None, "credits": None, "source": kind, "type": p.get("type", ""),
              "warn": "", "installed": True, "windows": [], "pace": "", "goal": None}
        if kind == "unlimited":
            bins = {cli_binary(m.get("cmd")) for m in picks["models"].values() if m.get("pool") == name}
            if bins and not any(installed_fn(b) for b in bins if b):
                st["installed"], st["source"] = False, "not installed"
            else:
                st["left"], st["source"] = 100.0, "unlimited"
        elif kind == "manual":
            bins = {cli_binary(m.get("cmd")) for m in picks["models"].values() if m.get("pool") == name}
            if bins and not any(installed_fn(b) for b in bins if b):
                st["installed"], st["source"] = False, "not installed"
            elif name in budgets:
                b = budgets[name]
                val = _parse_budget_left(b)
                if val is None:
                    st["warn"] = f"invalid budget value for {name}; reset with `runplan budget {name} <percent>`"
                else:
                    st["left"] = val
                    st["source"] = f"manual, set {b.get('set_on', '?')}"
                    try:
                        age = (today - dt.date.fromisoformat(b["set_on"])).days
                        if age > STALE_BUDGET_DAYS:
                            st["warn"] = f"budget is {age} days old"
                    except (KeyError, ValueError):
                        pass
            else:
                st["warn"] = f"no budget set (runplan budget {name} <percent>)"
        else:
            r = readings.get(kind, {})
            if r.get("not_installed"):
                st["installed"], st["source"] = False, "not installed"
            elif "error" in r:
                st["warn"] = f"usage check failed: {r['error']}"
                if name in budgets:
                    val = _parse_budget_left(budgets[name])
                    if val is not None:
                        st["left"] = val
                        st["source"] = f"manual fallback, set {budgets[name].get('set_on', '?')}"
            else:
                wins = r["windows"]
                wanted = p["windows"] or list(wins)
                missing = [w for w in wanted if w not in wins]
                found = [wins[w] for w in wanted if w in wins]
                st["left"] = min(found) if found else None
                st["credits"] = r.get("credits")
                dets = r.get("details") or {}
                for w in wanted:
                    for item in dets.get(w, []):
                        lbl = f"{w} {item['label']}" if len(wanted) > 1 and item["label"] != w else item["label"]
                        st["windows"].append({"label": lbl, "left": item["left"],
                                              "reset": fmt_reset(item.get("reset"), now),
                                              "reset_ts": goals_mod.parse_reset(item.get("reset"), now)})
                if missing:
                    st["warn"] = "no reading for " + ", ".join(missing)
                if r.get("note"):
                    st["warn"] = (st["warn"] + "; " if st["warn"] else "") + r["note"]
        states[name] = st
    hist = load_history() if history is None else history
    active = goals_mod.load_goals(now) if goals is None else goals
    for name, st in states.items():
        if not st["installed"]:
            continue
        st["pace"] = compute_pace(hist, name, st, picks["pools"][name], now)
        g = active.get(name)
        if g and g.get("mode") == "spend" and g["by_ts"] > now:
            burn = burn_over(hist, name, st["left"], now, goals_mod.judge_window(g, st["left"], now))
            st["goal"] = {**g, "by_text": goals_mod.local_when(g["by_ts"], now),
                          **goals_mod.judge(g, st["left"], burn, now)}
            if st["goal"]["status"] != "reached":  # once reached, the reserve or credit pace is what matters
                st["pace"] = goal_pace(st["goal"])
    if history is None and probes is None:
        record_history(states, now)
    return states
