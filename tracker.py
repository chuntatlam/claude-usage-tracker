#!/usr/bin/env python3
"""Track Claude plan usage (Claude apps + Claude Code combined). Stdlib only, Python 3.9+."""
import argparse
import bisect
import csv
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("CLAUDE_USAGE_HOME", "~/.claude-usage-tracker")).expanduser()
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()

WINDOWS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}
LABELS = {"five_hour": "5-hour", "seven_day": "Weekly"}
SAME_WINDOW = 1800  # reset times closer than this belong to the same window
IDLE = 20 * 60  # a longer pause than this ends a stretch of Claude Code work
MIN_POINTS = 3  # percentages come as whole numbers, so fewer steps than this say too little
EARLY_POINTS = 10  # estimates are labelled early below this
SCAN_EVERY = 3600  # how often the status line saves token details

# USD per million tokens: (input, output, cache read). Cache writes are 1.25x (5m) and
# 2x (1h) input. Source: https://platform.claude.com/docs/en/about-claude/pricing
# Used only to weigh tokens against each other; a Pro plan is not billed per token.
PRICES = {
    "claude-fable-5-2": (8, 40, 0.20),
    "claude-fable-5-1": (10, 50, 0.25),
    "claude-fable-5": (10, 50, 1.0),
    "claude-opus-5-6": (4, 20, 0.20),
    "claude-opus-5-5": (4, 20, 0.20),
    "claude-opus": (5, 25, 0.50),
    "claude-sonnet-5-6": (2, 10, 0.10),
    "claude-sonnet-5-5": (2, 10, 0.10),
    "claude-sonnet-5": (2, 10, 0.20),
    "claude-sonnet": (3, 15, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku": (1, 5, 0.10),
}
HAIKU_55_LONG = (0.50, 2.50, 0.05)  # prompts over 100k tokens
DEFAULT_PRICE = (4, 20, 0.20)


def connect():
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(str(DATA_DIR / "usage.db"), timeout=3)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS samples(
            id INTEGER PRIMARY KEY, ts REAL, window TEXT, pct REAL, resets_at REAL, source TEXT);
        CREATE INDEX IF NOT EXISTS samples_w ON samples(window, id);
        CREATE TABLE IF NOT EXISTS messages(
            id TEXT PRIMARY KEY, ts REAL, model TEXT, project TEXT,
            input INTEGER, output INTEGER, cache_read INTEGER, write_5m INTEGER, write_1h INTEGER);
        CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, offset INTEGER);
    """)
    return db


# ---------- plan percentages (combined usage) ----------

def latest(db, window):
    return db.execute("SELECT * FROM samples WHERE window=? ORDER BY id DESC LIMIT 1",
                      (window,)).fetchone()


def record(db, window, pct, resets_at, source, now=None):
    """Store a reading. Automatic readings from idle sessions can be stale, so within a
    window they may only raise the figure; manual readings always win."""
    now = now or time.time()
    if resets_at <= now:
        return False
    last = latest(db, window)
    if last:
        same = abs(last["resets_at"] - resets_at) < SAME_WINDOW
        if source != "manual":
            if same and pct <= last["pct"]:
                return False
            if not same and resets_at < last["resets_at"]:
                return False
        if same:
            resets_at = last["resets_at"]
    db.execute("INSERT INTO samples(ts, window, pct, resets_at, source) VALUES(?,?,?,?,?)",
               (now, window, pct, resets_at, source))
    db.commit()
    return True


def next_reset(db, window, now):
    """Reset time implied by earlier readings, or None. The weekly reset is a fixed slot."""
    last = latest(db, window)
    if not last:
        return None
    reset = last["resets_at"]
    if window == "seven_day":
        while reset <= now:
            reset += WINDOWS[window]
    return reset if reset > now else None


def parse_duration(text):
    """'2h 15m', '2 hr 15 min', '3d', '45m' -> seconds."""
    pattern = r"(\d+)\s*(d(?:ays?)?|h(?:(?:ou)?rs?)?|m(?:in(?:ute)?s?)?)"
    text = text.strip().lower()
    if not re.fullmatch(r"(?:%s\s*)+" % pattern, text):
        raise ValueError("Can't read %r as a duration; try '2h 15m' or '3d 4h'" % text)
    return sum(int(n) * {"d": 86400, "h": 3600, "m": 60}[u[0]] for n, u in re.findall(pattern, text))


def log_manual(db, five=None, week=None, five_resets=None, week_resets=None, now=None):
    now = now or time.time()
    if five is None and week is None:
        raise ValueError("Give a 5-hour percentage, a weekly percentage, or both")
    rows = []
    for window, pct, resets in (("five_hour", five, five_resets), ("seven_day", week, week_resets)):
        if pct is None:
            continue
        pct = float(pct)
        if not 0 <= pct <= 100:
            raise ValueError("Percentages must be between 0 and 100")
        if resets:
            seconds = parse_duration(resets)
            if not 0 < seconds <= WINDOWS[window]:
                raise ValueError("%s reset must be within its window" % LABELS[window])
            reset = now + seconds
        else:
            reset = next_reset(db, window, now)
        if reset is None:
            raise ValueError("%s reset time isn't known yet; add 'resets in', e.g. 2h 15m"
                             % LABELS[window])
        rows.append((window, pct, reset))
    for window, pct, reset in rows:
        record(db, window, pct, reset, "manual", now)


# ---------- Claude Code detail (local transcripts) ----------

def scan(db):
    """Read new transcript lines. History is kept here after Claude Code deletes old files."""
    root = CLAUDE_DIR / "projects"
    offsets = {r["path"]: r["offset"] for r in db.execute("SELECT * FROM files")}
    for path in root.rglob("*.jsonl"):
        key = str(path)
        try:
            size = path.stat().st_size
            start = offsets.get(key, 0)
            if size == start:
                continue
            if size < start:
                start = 0
            with path.open("rb") as f:
                f.seek(start)
                chunk = f.read()
        except OSError:
            continue
        end = chunk.rfind(b"\n") + 1  # leave a half-written last line for next time
        for line in chunk[:end].splitlines():
            if b'"assistant"' in line:
                add_message(db, line)
        db.execute("INSERT OR REPLACE INTO files VALUES(?,?)", (key, start + end))
        db.commit()  # per file, so an interrupted scan keeps its progress


def scan_if_due(db, now=None):
    """Save token details before Claude Code deletes old transcripts."""
    now = now or time.time()
    row = db.execute("SELECT value FROM settings WHERE key='last_scan'").fetchone()
    if row and 0 <= now - float(row["value"]) < SCAN_EVERY:
        return False
    db.execute("INSERT OR REPLACE INTO settings VALUES('last_scan', ?)", (str(now),))
    db.commit()
    scan(db)
    return True


def add_message(db, line):
    try:
        d = json.loads(line)
        if d.get("type") != "assistant":
            return
        m = d["message"]
        u = m["usage"]
        model = m["model"]
        if model.startswith("<"):  # locally generated, not an API call
            return
        ts = datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")).timestamp()
        writes = u.get("cache_creation_input_tokens") or 0
        w1h = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
        row = (m["id"], ts, model, os.path.basename(d.get("cwd") or "") or "unknown",
               u.get("input_tokens") or 0, u.get("output_tokens") or 0,
               u.get("cache_read_input_tokens") or 0, max(writes - w1h, 0), w1h)
    except (ValueError, KeyError, TypeError, AttributeError):
        return
    # One API message spans several transcript lines, so count each id once.
    db.execute("""INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET output=max(output, excluded.output)""", row)


def price(model, prompt_tokens=0):
    if model.startswith("claude-haiku-5-5") and prompt_tokens > 100000:
        return HAIKU_55_LONG
    for prefix in sorted(PRICES, key=len, reverse=True):
        if model.startswith(prefix):
            return PRICES[prefix]
    return DEFAULT_PRICE


def value(m):
    """API-equivalent USD for one message."""
    prompt = m["input"] + m["cache_read"] + m["write_5m"] + m["write_1h"]
    inp, out, read = price(m["model"], prompt)
    return (m["input"] * inp + m["output"] * out + m["cache_read"] * read
            + m["write_5m"] * inp * 1.25 + m["write_1h"] * inp * 2) / 1e6


# ---------- analysis ----------

def current(db, window, now):
    s = latest(db, window)
    if not s:
        return {"window": window, "label": LABELS[window], "state": "none"}
    out = {"window": window, "label": LABELS[window], "pct": s["pct"], "ts": s["ts"],
           "source": s["source"], "resets_at": s["resets_at"], "state": "live"}
    if s["resets_at"] <= now:
        out["state"] = "reset"
        return out
    length = WINDOWS[window]
    elapsed = (s["ts"] - (s["resets_at"] - length)) / length
    if elapsed >= 0.15:
        out["projected"] = s["pct"] / elapsed
    return out


def daily_points(db):
    """Weekly-limit percentage points used per local day: rises between readings."""
    days = defaultdict(float)
    prev = None
    for s in db.execute("SELECT * FROM samples WHERE window='seven_day' ORDER BY id"):
        if prev is not None:  # the first reading includes usage from before tracking began
            new_window = abs(s["resets_at"] - prev["resets_at"]) >= SAME_WINDOW
            rise = s["pct"] if new_window else s["pct"] - prev["pct"]
            if rise > 0:
                days[datetime.fromtimestamp(s["ts"]).strftime("%Y-%m-%d")] += rise
        prev = s
    return days


def calibrate(db, costs, since):
    """Learn the API-equivalent value of 1% of each limit, without any input.

    Only stretches of steady Claude Code work count: the percentages rose, the token cost is
    known, and there was no long pause in which the Claude app might have been used."""
    ticks = []  # readings saved together become one tick
    for s in db.execute("SELECT * FROM samples WHERE ts>=? ORDER BY id", (since,)):
        if not ticks or s["ts"] - ticks[-1]["ts"] > 5:
            ticks.append({"ts": s["ts"], "rows": []})
        ticks[-1]["rows"].append(s)
    times = [t for t, _ in costs]
    totals = {w: [0.0, 0.0] for w in WINDOWS}  # value, points
    state = {}
    for i, tick in enumerate(ticks):
        found = {s["window"]: s for s in tick["rows"]}
        if i:
            start = ticks[i - 1]["ts"]
            a, b = bisect.bisect_right(times, start), bisect.bisect_right(times, tick["ts"])
            marks = [start] + times[a:b] + [tick["ts"]]
            manual = any(s["source"] == "manual" for s in tick["rows"] + ticks[i - 1]["rows"])
            if a < b and not manual and max(y - x for x, y in zip(marks, marks[1:])) <= IDLE:
                spent = sum(v for _, v in costs[a:b])
                for window in WINDOWS:
                    old, new = state.get(window), found.get(window)
                    if not old or old["resets_at"] <= tick["ts"]:
                        continue
                    if new and (new["resets_at"] != old["resets_at"] or new["pct"] < old["pct"]):
                        continue
                    totals[window][0] += spent
                    totals[window][1] += new["pct"] - old["pct"] if new else 0
        state.update(found)
    return {w: {"rate": v / points if points >= MIN_POINTS and v > 0 else None, "points": points}
            for w, (v, points) in totals.items()}


def split_estimate(db, costs, rates, now):
    """Divide each live limit into Claude Code and everything else (mostly the Claude app)."""
    out = {}
    for window in WINDOWS:
        s, rate = latest(db, window), rates[window]["rate"]
        if s and s["resets_at"] > now and rate:
            start = s["resets_at"] - WINDOWS[window]
            code = min(s["pct"], sum(v for ts, v in costs if start <= ts <= s["ts"]) / rate)
            out[window] = {"code": code, "app": s["pct"] - code, "early": rates[window]["points"] < EARLY_POINTS}
    return out


def weekly_history(db, now, weeks=12):
    """One row per weekly-limit cycle, oldest first. pct is None where nothing was read."""
    length = WINDOWS["seven_day"]
    cycles = {}
    for s in db.execute("SELECT * FROM samples WHERE window='seven_day' ORDER BY id"):
        cycles[s["resets_at"]] = s  # the last reading is the cycle's total so far
    if cycles:
        end = max(cycles)
        while end <= now:
            end += length
    else:  # no plan readings yet: use calendar weeks for the Claude Code figures
        today = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
        end = (today + timedelta(days=7 - today.weekday())).timestamp()
    first = end - weeks * length
    spent = [[] for _ in range(weeks)]
    for m in db.execute("SELECT * FROM messages WHERE ts>=? AND ts<?", (first, end)):
        spent[min(int((m["ts"] - first) // length), weeks - 1)].append((m["ts"], value(m)))
    rows = []
    for i in range(weeks - 1, -1, -1):
        stop = end - i * length
        start = stop - length
        # Nearest reset, in case the account's weekly slot ever moved.
        s = next((cycles[r] for r in sorted(cycles, reverse=True) if abs(r - stop) < length / 2), None)
        rows.append({
            "start": start, "end": stop, "current": stop > now,
            "pct": s["pct"] if s else None,
            # Usage after the last reading is unseen, so an early one is only a minimum.
            "read_at": s["ts"] if s else None,
            "partial": bool(s) and stop <= now and stop - s["ts"] > 86400,
            "value": sum(v for _, v in spent[weeks - 1 - i]),
            # Claude Code value at the time of the reading, so the two can be compared.
            "value_read": sum(v for ts, v in spent[weeks - 1 - i] if s and ts <= s["ts"]),
        })
    while len(rows) > 1 and rows[0]["pct"] is None and not rows[0]["value"]:
        rows.pop(0)
    return rows


def utilisation(db, history, now):
    """Judge the last four completed weeks that have readings."""
    done = [w for w in history if not w["current"] and w["pct"] is not None][-4:]
    out = {"weeks": len(done), "needed": 2, "partial": sum(w["partial"] for w in done)}
    peaks = {}
    for s in db.execute("SELECT * FROM samples WHERE window='five_hour' AND ts>?", (now - 28 * 86400,)):
        peaks[s["resets_at"]] = s["pct"]
    out["five_hour_windows"] = len(peaks)
    out["five_hour_high"] = sum(p >= 90 for p in peaks.values())
    if len(done) >= out["needed"]:
        avg = sum(w["pct"] for w in done) / len(done)
        out["average"] = avg
        out["verdict"] = "under" if avg < 50 else "good" if avg < 85 else "near"
        if out["verdict"] == "under" and out["partial"]:
            out["verdict"] = "unclear"  # unseen usage could change the answer
    return out


def set_fee(db, amount):
    amount = float(amount)
    if not 0 < amount <= 100000:
        raise ValueError("Enter a price above 0")
    db.execute("INSERT OR REPLACE INTO settings VALUES('fee', ?)", (json.dumps({"amount": amount}),))
    db.commit()


def get_fee(db):
    row = db.execute("SELECT value FROM settings WHERE key='fee'").fetchone()
    if not row:
        return None
    monthly = json.loads(row["value"])["amount"]
    return {"monthly": monthly, "weekly": monthly * 12 / 52}


def money(history, fee, weekly_rate, tokens_per_dollar=None):
    """Cost figures. Adds app_value and fee_unused to each history row.

    App tokens are never visible, so app value is the weekly percentage at the calibrated rate,
    minus what Claude Code is known to have used."""
    rate = weekly_rate["rate"]
    if rate:  # a whole week can't have cost more per point than the true rate
        rate = max([rate] + [w["value_read"] / w["pct"] for w in history if (w["pct"] or 0) >= 5])
    for w in history:
        known = w["pct"] is not None
        w["app_value"] = max(0.0, rate * w["pct"] - w["value_read"]) if known and rate else None
        w["fee_unused"] = (fee["weekly"] * max(0.0, 1 - w["pct"] / 100)
                           if fee and known and not w["current"] else None)
    completed = [w for w in history if not w["current"]]
    done = [w for w in completed if w["pct"] is not None][-4:]
    month = 52 / 12
    out = {"fee": fee, "rate": rate, "early": weekly_rate["points"] < EARLY_POINTS,
           "points": weekly_rate["points"], "points_needed": MIN_POINTS, "weeks": len(done),
           "partial": sum(w["partial"] for w in done), "provisional": False}

    def mean(values):
        return sum(values) / len(values)

    basis = [(w["pct"], w["value"], w["app_value"]) for w in done]
    this = history[-1]
    if not basis and this["pct"] is not None:  # until a week completes, go by this week's pace
        elapsed = (this["read_at"] - this["start"]) / (this["end"] - this["start"])
        if elapsed >= 0.15:
            app = None if this["app_value"] is None else this["app_value"] / elapsed
            basis = [(min(100, this["pct"] / elapsed), this["value_read"] / elapsed, app)]
            out["provisional"] = True
    if basis:
        unused = mean([max(0.0, 100 - pct) for pct, _, _ in basis])
        out["unused_pct"] = unused
        out["code_month"] = mean([v for _, v, _ in basis]) * month
        if fee:
            out["fee_unused_month"] = fee["monthly"] * unused / 100
        if rate:
            out["app_month"] = mean([a for _, _, a in basis]) * month
            out["extra_month"] = rate * unused * month
            if tokens_per_dollar:
                out["app_tokens_month"] = out["app_month"] * tokens_per_dollar
    elif completed:
        out["code_month"] = mean([w["value"] for w in completed[-4:]]) * month
    if fee and "code_month" in out:
        if out["code_month"] >= fee["monthly"]:
            out["verdict"] = "code"
        elif "app_month" in out:
            total = out["code_month"] + out["app_month"]
            out["verdict"] = "total" if total >= fee["monthly"] else "api"
        else:
            out["verdict"] = "unknown"
    return out


def monthly_totals(db, history, fee, now):
    """Calendar months, newest first. Allowance is the average of weeks ending in the month."""
    values, weeks = defaultdict(float), defaultdict(list)
    for m in db.execute("SELECT * FROM messages WHERE ts>=?", (history[0]["start"],)):
        values[datetime.fromtimestamp(m["ts"]).strftime("%Y-%m")] += value(m)
    for w in history:
        if not w["current"] and w["pct"] is not None:
            weeks[datetime.fromtimestamp(w["end"]).strftime("%Y-%m")].append(w["pct"])
    rows = []
    for month in sorted(set(values) | set(weeks), reverse=True):
        pct = sum(weeks[month]) / len(weeks[month]) if weeks[month] else None
        rows.append({"month": month, "pct": pct, "weeks": len(weeks[month]), "value": values[month],
                     "current": month == datetime.fromtimestamp(now).strftime("%Y-%m"),
                     "fee_unused": fee["monthly"] * max(0.0, 1 - pct / 100) if fee and pct is not None else None})
    return rows


def busy_times(db, since):
    """Claude Code messages by weekday (Monday first) and local hour."""
    grid = [[0] * 24 for _ in range(7)]
    for row in db.execute("SELECT ts FROM messages WHERE ts>=?", (since,)):
        t = datetime.fromtimestamp(row["ts"])
        grid[t.weekday()][t.hour] += 1
    return grid


def export_csv(db, kind, now=None):
    now = now or time.time()
    r = report(db, days=731 if kind == "daily" else 1, now=now, weeks=104)
    out = io.StringIO()
    w = csv.writer(out)

    def num(v, digits=2):
        return "" if v is None else round(v, digits)

    if kind == "daily":
        w.writerow(["day", "weekly_limit_points_used", "claude_code_api_value_usd",
                    "claude_code_tokens", "claude_code_messages"])
        rows = r["days"]
        while len(rows) > 1 and not rows[0]["points"] and not rows[0]["messages"]:
            rows.pop(0)
        for d in rows:
            w.writerow([d["day"], num(d["points"]), num(d["value"], 4), d["tokens"], d["messages"]])
    else:
        w.writerow(["week_start", "week_end", "status", "allowance_used_pct",
                    "claude_code_api_value_usd", "app_api_value_estimate_usd", "subscription_unused_usd"])
        for h in r["history"]:
            status = ("in progress" if h["current"] else "no reading" if h["pct"] is None
                      else "at least" if h["partial"] else "complete")
            w.writerow([datetime.fromtimestamp(h[k]).strftime("%Y-%m-%d %H:%M") for k in ("start", "end")]
                       + [status, num(h["pct"]), num(h["value"], 4), num(h["app_value"]), num(h["fee_unused"])])
    return out.getvalue()


def report(db, days=14, now=None, weeks=12, span=None):
    """span: length in days of the period shown in the history view; overrides weeks."""
    now = now or time.time()
    if span:
        weeks = -(-span // 7)
    scan(db)
    today = datetime.fromtimestamp(now).date()
    labels = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    points = daily_points(db)
    code = {d: {"value": 0.0, "tokens": 0, "messages": 0} for d in labels}
    projects = defaultdict(lambda: {"value": 0.0, "messages": 0})
    models = defaultdict(lambda: {"value": 0.0, "messages": 0})
    costs = []
    all_tokens = 0
    since = now - max(13 * 7, days + 1) * 86400
    for m in db.execute("SELECT * FROM messages WHERE ts>? ORDER BY ts", (since,)):
        v = value(m)
        costs.append((m["ts"], v))
        all_tokens += m["input"] + m["output"] + m["cache_read"] + m["write_5m"] + m["write_1h"]
        day = datetime.fromtimestamp(m["ts"]).strftime("%Y-%m-%d")
        if day not in code:
            continue
        code[day]["value"] += v
        code[day]["tokens"] += (m["input"] + m["output"] + m["cache_read"]
                                + m["write_5m"] + m["write_1h"])
        code[day]["messages"] += 1
        for group, name in ((projects, m["project"]), (models, m["model"])):
            group[name]["value"] += v
            group[name]["messages"] += 1

    def ranked(group):
        return sorted(({"name": k, **v} for k, v in group.items()), key=lambda r: -r["value"])

    first = db.execute("SELECT min(ts) FROM samples").fetchone()[0]
    fee = get_fee(db)
    full = weekly_history(db, now, max(weeks, 53))  # verdicts and months don't depend on the view
    rates = calibrate(db, costs, now - 12 * 7 * 86400)
    spent = sum(v for _, v in costs)
    costs_summary = money(full, fee, rates["seven_day"], all_tokens / spent if spent else None)
    used = utilisation(db, full, now)
    return {
        "now": now,
        "tracking_since": first,
        "limits": [current(db, w, now) for w in WINDOWS],
        "split": split_estimate(db, costs, rates, now),
        "history": full[-weeks:],
        "recent": full[-12:],
        "utilisation": used,
        "money": costs_summary,
        "months": monthly_totals(db, full, fee, now)[:12],
        "busy": busy_times(db, now - (span or weeks * 7) * 86400),
        "days": [{"day": d, "points": points.get(d, 0.0), **code[d]} for d in labels],
        "projects": ranked(projects),
        "models": ranked(models),
    }


# ---------- commands ----------

def ago(seconds):
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return "%dm ago" % (seconds // 60)
    if seconds < 86400:
        return "%dh ago" % (seconds // 3600)
    return "%dd ago" % (seconds // 86400)


def cmd_statusline(_):
    """Called by Claude Code with session JSON on stdin. Must never fail loudly."""
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    parts = [(data.get("model") or {}).get("display_name") or "Claude"]
    limits = data.get("rate_limits") or {}
    try:
        db = connect()
    except (sqlite3.Error, OSError):
        db = None
    for window, short in (("five_hour", "5h"), ("seven_day", "7d")):
        w = limits.get(window) or {}
        pct, reset = w.get("used_percentage"), w.get("resets_at")
        if pct is None:
            continue
        parts.append("%s %.0f%%" % (short, pct))
        if db is not None and reset:
            try:
                record(db, window, float(pct), float(reset), "claude-code")
            except sqlite3.Error:
                pass
    print(" · ".join(parts), flush=True)
    if db is not None:
        try:
            scan_if_due(db)
        except (sqlite3.Error, OSError):
            pass


def cmd_show(args):
    r = report(connect(), args.days)
    if args.json:
        print(json.dumps(r, indent=2))
        return
    print("Plan usage (Claude apps + Claude Code)")
    for l in r["limits"]:
        if l["state"] == "none":
            print("  %-7s no reading yet" % l["label"])
        elif l["state"] == "reset":
            print("  %-7s window has reset; no reading since" % l["label"])
        else:
            filled = int(round(l["pct"] / 5))
            print("  %-7s %s%s %3.0f%%  resets %s  (%s)" % (
                l["label"], "█" * filled, "░" * (20 - filled), l["pct"],
                datetime.fromtimestamp(l["resets_at"]).strftime("%a %H:%M"), ago(r["now"] - l["ts"])))
    for window, s in r["split"].items():
        print("  %s split, estimated: Claude Code %.0f%%, Claude app %.0f%%" % (LABELS[window], s["code"], s["app"]))
    print("\nClaude Code on this computer, last %d days (API-equivalent value, not a bill)" % args.days)
    total = sum(d["value"] for d in r["days"])
    print("  $%.2f across %d messages" % (total, sum(d["messages"] for d in r["days"])))
    for p in r["projects"][:8]:
        print("  $%8.2f  %s" % (p["value"], p["name"]))


VERDICTS = {
    "under": "You're using less than half of your weekly allowance.",
    "good": "You're making good use of your weekly allowance.",
    "near": "You're using most of your weekly allowance.",
    "unclear": "This looks low, but some weeks ended without a recent reading.",
}


def cmd_history(args):
    r = report(connect(), weeks=args.weeks)
    print("Weekly allowance used (Claude apps + Claude Code), and Claude Code value")
    for w in r["history"]:
        name = datetime.fromtimestamp(w["start"]).strftime("%d %b")
        if w["pct"] is None:
            bar, pct = "no reading".ljust(20), "   –"
        else:
            filled = min(20, int(round(w["pct"] / 5)))
            bar, pct = "█" * filled + "░" * (20 - filled), "%3.0f%%" % w["pct"]
        note = "  so far" if w["current"] else "  at least" if w["partial"] else ""
        print("  %s  %s %s  $%8.2f%s" % (name, bar, pct, w["value"], note))
    u = r["utilisation"]
    if "average" in u:
        print("\n%s Average over %d weeks: %.0f%%." % (VERDICTS[u["verdict"]], u["weeks"], u["average"]))
    else:
        print("\nA verdict needs %d completed weeks with readings (%d so far)." % (u["needed"], u["weeks"]))


def cmd_plan(args):
    db = connect()
    if args.price is not None:
        try:
            set_fee(db, args.price)
        except ValueError as e:
            sys.exit(str(e))
    fee = get_fee(db)
    if fee:
        print("Your plan costs $%.2f a month." % fee["monthly"])
    else:
        print("No price saved. Add one with: tracker.py plan --price AMOUNT")


def cmd_export(args):
    sys.stdout.write(export_csv(connect(), args.kind))


def cmd_log(args):
    try:
        log_manual(connect(), args.five, args.week, args.five_resets, args.week_resets)
    except ValueError as e:
        sys.exit(str(e))
    print("Saved.")


def read_settings(path):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except ValueError:
        sys.exit("%s isn't valid JSON; nothing was changed." % path)


def write_settings(path, settings):
    if path.exists():
        shutil.copy2(path, str(path) + ".usage-tracker-backup")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n")


def is_ours(status_line):
    return str(HERE / "tracker.py") in (status_line or {}).get("command", "").replace("'", "")


def cmd_install(_):
    path = CLAUDE_DIR / "settings.json"
    settings = read_settings(path)
    existing = settings.get("statusLine")
    if existing and not is_ours(existing):
        sys.exit("You already have a status line, so nothing was changed:\n  %s" % existing.get("command"))
    command = "%s %s statusline" % (shlex.quote(sys.executable), shlex.quote(str(HERE / "tracker.py")))
    settings["statusLine"] = {"type": "command", "command": command}
    write_settings(path, settings)
    print("Status line added to %s. Readings start with your next Claude Code reply." % path)


def cmd_uninstall(_):
    path = CLAUDE_DIR / "settings.json"
    settings = read_settings(path)
    if not is_ours(settings.get("statusLine")):
        sys.exit("The tracker's status line isn't installed.")
    del settings["statusLine"]
    write_settings(path, settings)
    print("Status line removed. Your history is still in %s." % DATA_DIR)


def cmd_serve(args):
    from server import serve
    serve(args.port, not args.no_open)


def main():
    p = argparse.ArgumentParser(description="Track Claude plan usage across the Claude apps and Claude Code.")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("show", help="print a summary")
    s.add_argument("--days", type=int, default=14)
    s.add_argument("--json", action="store_true")
    s.set_defaults(run=cmd_show)
    s = sub.add_parser("history", help="print week-by-week usage")
    s.add_argument("--weeks", type=int, choices=range(1, 105), default=12, metavar="N")
    s.set_defaults(run=cmd_history)
    s = sub.add_parser("plan", help="show or save your monthly price, in US dollars")
    s.add_argument("--price", type=float)
    s.set_defaults(run=cmd_plan)
    s = sub.add_parser("export", help="print your history as CSV")
    s.add_argument("kind", nargs="?", choices=("weekly", "daily"), default="weekly")
    s.set_defaults(run=cmd_export)
    s = sub.add_parser("serve", help="open the dashboard")
    s.add_argument("--port", type=int, default=8787)
    s.add_argument("--no-open", action="store_true", help="don't open a browser")
    s.set_defaults(run=cmd_serve)
    s = sub.add_parser("log", help="enter the figures from Claude's Settings > Usage")
    s.add_argument("--five", type=float, help="5-hour percentage used")
    s.add_argument("--week", type=float, help="weekly percentage used")
    s.add_argument("--five-resets", metavar="IN", help="time until reset, e.g. '2h 15m'")
    s.add_argument("--week-resets", metavar="IN", help="time until reset, e.g. '3d 4h'")
    s.set_defaults(run=cmd_log)
    sub.add_parser("install", help="record usage from Claude Code's status line").set_defaults(run=cmd_install)
    sub.add_parser("uninstall", help="remove the status line").set_defaults(run=cmd_uninstall)
    sub.add_parser("statusline", help="used by Claude Code").set_defaults(run=cmd_statusline)
    args = p.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
