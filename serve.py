"""Local dashboard for Claude Code token usage.

Serves a single HTML page plus a JSON API over the SQLite database that
ingest.py keeps in step with ~/.claude/projects. Standard library only.

    python3 serve.py            # http://127.0.0.1:7581
"""

import difflib
import hmac
import json
import os
import re
import secrets
import shlex
import sqlite3
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import ingest
import limits as limits_api

BASE = Path(__file__).resolve().parent
CONFIG = json.loads((BASE / "config.json").read_text())
PRICING = json.loads((BASE / "pricing.json").read_text())

# Environment overrides, so the same config.json works on the host and in a
# container where the paths and bind address differ.
CONFIG["claude_dir"] = os.path.expanduser(
    os.environ.get("CLAUDE_DIR", CONFIG["claude_dir"])
)
# The name this machine's own rows are recorded under. It only applies when
# `claude_dir` is a single ~/.claude; when several machines sync into it, each
# one's directory name is its name.
CONFIG["local_host"] = (
    os.environ.get("DASHBOARD_LOCAL_HOST")
    or CONFIG.get("local_host")
    or ingest.local_hostname()
)
CONFIG["limits_host"] = os.environ.get("DASHBOARD_LIMITS_HOST", CONFIG.get("limits_host", ""))
CONFIG["host"] = os.environ.get("DASHBOARD_HOST", CONFIG["host"])
CONFIG["port"] = int(os.environ.get("DASHBOARD_PORT", CONFIG["port"]))
# What a device has to send to read /api/sessions. Empty turns that address off.
DEVICE_TOKEN = os.environ.get("DASHBOARD_DEVICE_TOKEN", "")
# What a machine has to send to ask the device for a permission. Empty turns that off.
HOOK_TOKEN = os.environ.get("DASHBOARD_HOOK_TOKEN", "")
DATA = Path(os.environ.get("DATA_DIR", str(BASE / "data")))

RANGES = {"24h": 1, "7d": 7, "30d": 30, "90d": 90, "all": None}
# Automatic model colours, in the order that keeps each neighbour apart on the
# dark surface under every colour-blindness simulation. Pairs further apart are
# not all safe (orange and red, amber and orange), and in a stacked bar any two
# models can touch; the legend, tooltip and data table name every model.
PALETTE = ["#3987e5", "#e76624", "#00a888", "#c98500", "#d55181", "#008300", "#9887ef", "#eb6263"]
OTHER_COLOR = "#8a8a86"
SESSION_WINDOW = timedelta(hours=5)
WEEK_WINDOW = timedelta(days=7)
LIMITS_MIN_INTERVAL = 120       # floor for the account endpoint, in seconds
LIMITS_MAX_INTERVAL = 900       # ceiling the backoff climbs to after failures
MANUAL_COOLDOWN = 15            # shortest gap between manual refreshes
LIVE_WINDOW = 300               # wrote this recently -> shown as running
OPEN_WINDOW = 900               # wrote this recently -> still listed, marked idle
AGENTS_STALE = 180              # a machine's session list older than this is not trusted
LONG_SESSIONS_LIMIT = 20
DEVICE_STALE = 90               # the same, for a device that shows sessions as current
# What a device shows, the ones that need you first, and for how many seconds. An
# approval and a working session stay as long as they last. "terminal" is an open
# dialog the device cannot answer.
DEVICE_STATUSES = {
    "approval": float("inf"),
    "terminal": float("inf"),
    "error": 12 * 3600,
    "input": 12 * 3600,
    "working": float("inf"),
    "done": 15 * 60,
}
APPROVALS = {"permission prompt", "sandbox request", "worker request"}
LIMITS_STALE = 1800             # limits read longer ago are not shown on a device
MESSAGE_TAIL = 8 * 1024 * 1024  # searched for Claude's last message, a screenshot alone can take 1 MB
NO_MESSAGE = "No response requested."  # Claude Code writes it itself when it resumes a session
REQUEST_SILENT = 10             # a request its machine stopped asking about is dropped
REQUEST_SETTLED = 5             # until a machine's list shows that a dialog is closed
REQUEST_MAX_BYTES = 32 * 1024   # nobody judges more than that on a small display
# Control, format, surrogate, private and unassigned characters and all separators,
# and the ones of other categories that show as nothing.
HIDDEN_CATEGORIES = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"}
HIDDEN = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)
DEFAULT_BRANCHES = "('main', 'master', 'HEAD', '')"
HOME_PREFIX = re.compile(r"^(/home/[^/]+|/Users/[^/]+|/root)(?=/|$)")

_db_lock = threading.Lock()
_state_lock = threading.Lock()
_limits_lock = threading.Lock()
_state = {
    "version": 0,          # bumps whenever the data behind a snapshot changes
    "published": 0,        # the version clients are told about, coalesced
    "published_at": 0.0,
    "limits": {"ok": False, "error": "not fetched yet"},
    "next_limits": 0.0,    # when the account endpoint may be called again
    "limits_interval": 0.0,
    "last_limits_attempt": 0.0,
    "contexts": {},        # tokens in the context of each open session
}

# Permission requests by id. Only ever in memory: a command can hold a secret.
_requests = {}
_settled = {}                   # session id -> when its last request was settled
_devices = 0                    # devices reading the session list right now
_requests_lock = threading.Lock()

DATA.mkdir(parents=True, exist_ok=True)
DB = ingest.connect(str(DATA / "usage.db"), CONFIG["local_host"])


def _restore_limits():
    """Bring back the last good limits payload after a restart.

    The endpoint rate-limits, so a restart can easily land in a window where the
    first call fails. Reset times do not move between polls, so showing the
    stored numbers with their age beats showing nothing.
    """
    try:
        row = DB.execute("SELECT value FROM meta WHERE key = 'limits'").fetchone()
        payload = json.loads(row["value"]) if row else None
    except (sqlite3.Error, ValueError, TypeError):
        return
    if isinstance(payload, dict) and payload.get("ok"):
        _state["limits"] = payload
        # Restarts must not each cost a call. Carry the stored read's age into
        # the schedule so a rebuild inside the polling interval waits its turn.
        fetched_at = payload.get("fetched_at")
        if fetched_at:
            base = max(LIMITS_MIN_INTERVAL, int(CONFIG.get("limits_refresh_seconds", 300)))
            _state["next_limits"] = fetched_at + base


_restore_limits()

TOKEN_SUM = (
    "SUM(input) AS input, SUM(output) AS output, SUM(cache_read) AS cache_read,"
    " SUM(cache_w5m) AS w5m, SUM(cache_w1h) AS w1h,"
    " SUM(input + output + cache_read + cache_w5m + cache_w1h) AS tokens,"
    " COUNT(*) AS requests"
)


# --- helpers ---------------------------------------------------------------


def query(sql, params=()):
    with _db_lock:
        return DB.execute(sql, params).fetchall()


def cost_of(model, input_, output, cache_read, w5m, w1h):
    rates = PRICING["models"].get(model) or PRICING["default"]
    mult = PRICING["cache_multipliers"]
    return (
        input_ * rates["input"]
        + output * rates["output"]
        + cache_read * rates["input"] * mult["read"]
        + w5m * rates["input"] * mult["write_5m"]
        + w1h * rates["input"] * mult["write_1h"]
    ) / 1_000_000


def row_cost(row):
    return cost_of(
        row["model"], row["input"], row["output"], row["cache_read"], row["w5m"], row["w1h"]
    )


def short_path(cwd):
    """/home/you/code/api -> ~/code/api; the home prefix carries no information.

    Matched against the recorded path rather than the running environment: in a
    container there is no home directory to expand, and the paths in the
    transcripts are the host's either way.
    """
    return HOME_PREFIX.sub("~", cwd, count=1) if cwd else ""


def model_label(model):
    name = model.replace("claude-", "")
    parts = name.split("-")
    family = parts[0].capitalize()
    version = ".".join(parts[1:]) if len(parts) > 1 else ""
    return f"{family} {version}".strip()


def filter_clauses(project, host):
    """The project and machine filters, as SQL fragments and their parameters.

    Shared so the by-hour baseline is drawn over exactly the rows the rest of the
    page is counting.
    """
    clauses, params = [], []
    if project and project != "all":
        clauses.append("project = ?")
        params.append(project)
    if host and host != "all":
        clauses.append("host = ?")
        params.append(host)
    return clauses, params


def window_totals(start_epoch, end_epoch=None):
    clause = "ts_epoch >= ?"
    params = [start_epoch]
    if end_epoch is not None:
        clause += " AND ts_epoch < ?"
        params.append(end_epoch)
    rows = query(f"SELECT model, {TOKEN_SUM} FROM requests WHERE {clause} GROUP BY model", params)
    tokens = sum(r["tokens"] or 0 for r in rows)
    requests = sum(r["requests"] or 0 for r in rows)
    return {"tokens": tokens, "requests": requests, "cost": sum(row_cost(r) for r in rows)}


def parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def model_colors():
    """{model: colour} for the models that have one; every other model is Other.

    New models ship every few weeks, so a fixed map drifts to grey. Instead the
    most recently used models each hold one palette colour: a model takes a free
    one when it first appears and keeps it until it drops out of that group. It
    is worked out over all requests, never the filtered ones, so a filter never
    repaints a model. The assignment is stored rather than derived from first
    use, because a machine that syncs late adds older rows and would reorder it.
    Pins in `series_colors` win, and their colours leave the automatic palette.
    """
    pins = CONFIG.get("series_colors") or {}
    free = [c for c in PALETTE if c not in pins.values()]
    with _db_lock:
        used = [
            r for r in DB.execute(
                "SELECT model, MIN(ts_epoch) AS first FROM requests"
                " GROUP BY model ORDER BY MAX(ts_epoch) DESC"
            ).fetchall()
            if r["model"] not in pins
        ][:len(free)]
        row = DB.execute("SELECT value FROM meta WHERE key = 'model_colors'").fetchone()
        held = json.loads(row["value"]) if row else {}
        recent = {r["model"] for r in used}
        kept = {m: c for m, c in held.items() if m in recent and c in free}
        spare = [c for c in free if c not in kept.values()]
        newcomers = sorted((r for r in used if r["model"] not in kept), key=lambda r: r["first"])
        colors = {**kept, **{r["model"]: c for r, c in zip(newcomers, spare)}}
        if colors != held:
            DB.execute(
                "INSERT INTO meta VALUES ('model_colors', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(colors),),
            )
            DB.commit()
    return {**colors, **pins}


def build_model_list(totals_by_model, colors):
    """Shape {model: {input, output, cache_read, cache_write, requests}} into the
    rows the page renders, largest first."""
    grand_total = sum(
        v["input"] + v["output"] + v["cache_read"] + v["cache_write"]
        for v in totals_by_model.values()
    )
    rows = []
    for model, v in totals_by_model.items():
        tokens = v["input"] + v["output"] + v["cache_read"] + v["cache_write"]
        rows.append(
            {
                "model": model,
                "label": model_label(model),
                "color": colors.get(model, OTHER_COLOR),
                "mapped": model in colors,
                "tokens": tokens,
                "input": v["input"],
                "output": v["output"],
                "cache_read": v["cache_read"],
                "cache_write": v["cache_write"],
                "requests": v.get("requests", 0),
                "cost": cost_of(
                    model, v["input"], v["output"], v["cache_read"], v["cache_write"], 0
                ),
                "share": tokens / grand_total if grand_total else 0,
            }
        )
    return sorted(rows, key=lambda r: r["tokens"], reverse=True)


def host_scalars():
    """The stats-cache scalars of every machine, keyed by machine."""
    per_host = {}
    for r in query("SELECT host, key, value FROM host_meta"):
        per_host.setdefault(r["host"], {})[r["key"]] = r["value"]
    return per_host


def merged_meta(per_host):
    """Fold the per-machine scalars into the single figure each card shows.

    Sessions and messages sum. The coverage bounds do not: history begins at the
    earliest first session, and the merged picture is only complete through the
    *earliest* last-computed day, because a machine whose cache stopped sooner
    contributes nothing to the months after it.
    """
    firsts = [v["first_session_date"] for v in per_host.values() if v.get("first_session_date")]
    through = [v["last_computed"] for v in per_host.values() if v.get("last_computed")]
    return {
        "first_session_date": min(firsts) if firsts else "",
        "last_computed": min(through) if through else "",
        "total_sessions": sum(int(v.get("total_sessions") or 0) for v in per_host.values()),
        "total_messages": sum(int(v.get("total_messages") or 0) for v in per_host.values()),
    }


def lifetime_models(per_host):
    """Each machine's stats-cache totals through its own last computed day, plus
    every transcript request that machine recorded after it.

    The cutoff has to be applied per machine. The caches stop on different days,
    and one machine's cutoff used against another's transcripts would either
    count the overlap twice or drop the gap entirely.
    """
    combined = {}

    def slot(model):
        return combined.setdefault(
            model, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "requests": 0}
        )

    for r in query("SELECT * FROM lifetime"):
        entry = slot(r["model"])
        entry["input"] += r["input"]
        entry["output"] += r["output"]
        entry["cache_read"] += r["cache_read"]
        entry["cache_write"] += r["cache_write"]

    for host in [r["host"] for r in query("SELECT DISTINCT host FROM requests")]:
        cutoff = (per_host.get(host) or {}).get("last_computed") or "1970-01-01"
        for r in query(
            f"SELECT model, {TOKEN_SUM} FROM requests WHERE host = ?"
            " AND date(ts_epoch, 'unixepoch', 'localtime') > ? GROUP BY model",
            (host, cutoff),
        ):
            entry = slot(r["model"])
            entry["input"] += r["input"] or 0
            entry["output"] += r["output"] or 0
            entry["cache_read"] += r["cache_read"] or 0
            entry["cache_write"] += (r["w5m"] or 0) + (r["w1h"] or 0)
            entry["requests"] += r["requests"] or 0
    return combined


def hourly_series(project, host, days, midnight):
    """Today's hours, and the day you usually have, on one 24-hour axis.

    The baseline is a mean over *active* days — days with any usage at all — so a
    week away does not quietly flatten it toward zero. It is a mean over the whole
    day count rather than per hour, which is what makes the hours you are normally
    asleep read as quiet instead of being averaged away.

    Two things are deliberately left out of it. Today, because at 10:00 it
    contributes nothing to the evening hours and would drag the baseline below the
    day it is being compared against. And partial days at the far end: the short
    ranges are rolling timestamps, so bounding by one would cut the oldest day off
    mid-morning and understate those hours. Every day counted here is a whole one.
    """
    clauses, scope_args = filter_clauses(project, host)
    scope = "".join(f" AND {c}" for c in clauses)
    hours = {h: {"hour": h, "tokens": 0, "requests": 0, "typical": 0, "typical_requests": 0.0}
             for h in range(24)}

    for r in query(
        "SELECT CAST(strftime('%H', ts_epoch, 'unixepoch', 'localtime') AS INTEGER) AS hour,"
        " SUM(input + output + cache_read + cache_w5m + cache_w1h) AS tokens,"
        " COUNT(*) AS requests FROM requests"
        f" WHERE ts_epoch >= ?{scope} GROUP BY hour",
        [midnight.timestamp()] + scope_args,
    ):
        hours[r["hour"]]["tokens"] = r["tokens"] or 0
        hours[r["hour"]]["requests"] = r["requests"] or 0

    window = "date(ts_epoch, 'unixepoch', 'localtime') < ?"
    window_args = [midnight.date().isoformat()]
    if days is not None:
        window += " AND date(ts_epoch, 'unixepoch', 'localtime') >= ?"
        window_args.append((midnight.date() - timedelta(days=days)).isoformat())

    rows = query(
        "SELECT date(ts_epoch, 'unixepoch', 'localtime') AS day,"
        " CAST(strftime('%H', ts_epoch, 'unixepoch', 'localtime') AS INTEGER) AS hour,"
        " SUM(input + output + cache_read + cache_w5m + cache_w1h) AS tokens,"
        " COUNT(*) AS requests FROM requests"
        f" WHERE {window}{scope} GROUP BY day, hour",
        window_args + scope_args,
    )
    active = {r["day"] for r in rows}
    if active:
        summed = {h: [0, 0] for h in range(24)}
        for r in rows:
            summed[r["hour"]][0] += r["tokens"] or 0
            summed[r["hour"]][1] += r["requests"] or 0
        for h, (tokens, requests) in summed.items():
            hours[h]["typical"] = round(tokens / len(active))
            hours[h]["typical_requests"] = round(requests / len(active), 1)

    return {"hours": [hours[h] for h in range(24)], "days": len(active)}


def next_month(ym):
    year, month = int(ym[:4]), int(ym[5:7])
    return f"{year + 1:04d}-01" if month == 12 else f"{year:04d}-{month + 1:02d}"


def monthly_series(meta):
    """Workload by month, counted in sessions and messages rather than tokens.

    Claude Code's own daily activity counts are the only source that reaches past
    the transcript window — they start at the first session ever, where the
    transcripts hold about a month. They are never added to anything from the
    requests table: measured against transcript request counts on the same days,
    the ratio swings from 0.5x to 14x, because the two count different events.
    That is also why this card is activity and every other card is tokens.

    Coverage is bounded at both ends, and a bar short for either reason would
    otherwise read as a quiet month, so both are flagged: history begins at the
    first session, and the cache stops at the last day it computed — which trails
    the present by days, so the current month is usually missing entirely. With
    several machines merged, the stop is the earliest of their caches: past that
    day a bar is missing whatever the machines that stopped first would have
    added.
    """
    first = (meta.get("first_session_date") or "")[:10]
    through = (meta.get("last_computed") or "")[:10]
    # One row per machine per day, so the days are counted distinctly: a day two
    # machines worked is one active day, not two.
    rows = {
        r["month"]: r
        for r in query(
            "SELECT substr(date, 1, 7) AS month, SUM(messages) AS messages,"
            " SUM(sessions) AS sessions, SUM(tool_calls) AS tool_calls,"
            " COUNT(DISTINCT date) AS active_days FROM daily_activity GROUP BY month"
        )
    }
    if not rows:
        return {"months": [], "through": through}

    # The month the cache stopped in is only partial if it stopped before the
    # month ended; the month history starts in, only if it started after the 1st.
    end = parse_iso(through)
    open_tail = through[:7] if end and (end + timedelta(days=1)).month == end.month else None
    open_head = first[:7] if first and not first.endswith("-01") else None

    months, cursor, stop = [], min(rows), max(rows)
    while cursor <= stop:
        r = rows.get(cursor)
        months.append(
            {
                "month": cursor,
                "messages": (r["messages"] or 0) if r else 0,
                "sessions": (r["sessions"] or 0) if r else 0,
                "tool_calls": (r["tool_calls"] or 0) if r else 0,
                # Quiet months are filled in so a gap in the run of bars reads as
                # a gap in the work, not as missing data.
                "active_days": (r["active_days"] or 0) if r else 0,
                "partial": cursor in (open_head, open_tail),
            }
        )
        cursor = next_month(cursor)
    return {"months": months, "through": through}


# --- snapshot --------------------------------------------------------------


def build_snapshot(range_key, project, host):
    now = datetime.now(timezone.utc)
    with _state_lock:
        limits = dict(_state["limits"])
        limits["next_attempt_in"] = max(0, round(_state["next_limits"] - time.time()))
        version = _state["version"]

    days = RANGES.get(range_key, 30)
    range_start = None if days is None else (now - timedelta(days=days)).timestamp()

    filters, filter_params = filter_clauses(project, host)
    where = ["1=1"]
    params = []
    if range_start is not None:
        where.append("ts_epoch >= ?")
        params.append(range_start)
    where.extend(filters)
    params.extend(filter_params)
    scope = " AND ".join(where)

    colors = model_colors()

    # Per-model totals for the selected range.
    models = build_model_list(
        {
            r["model"]: {
                "input": r["input"] or 0,
                "output": r["output"] or 0,
                "cache_read": r["cache_read"] or 0,
                "cache_write": (r["w5m"] or 0) + (r["w1h"] or 0),
                "requests": r["requests"] or 0,
            }
            for r in query(
                f"SELECT model, {TOKEN_SUM} FROM requests WHERE {scope} GROUP BY model", params
            )
        },
        colors,
    )

    totals_row = query(f"SELECT {TOKEN_SUM} FROM requests WHERE {scope}", params)[0]
    sessions_in_range = query(
        f"SELECT COUNT(DISTINCT session_id) AS n FROM requests WHERE {scope}", params
    )[0]["n"]
    sidechain = query(
        f"SELECT SUM(input + output + cache_read + cache_w5m + cache_w1h) AS tokens"
        f" FROM requests WHERE {scope} AND sidechain = 1",
        params,
    )[0]["tokens"] or 0

    cache_read_total = totals_row["cache_read"] or 0
    fresh_input = (totals_row["input"] or 0) + (totals_row["w5m"] or 0) + (totals_row["w1h"] or 0)
    range_stats = {
        "tokens": totals_row["tokens"] or 0,
        "input": totals_row["input"] or 0,
        "output": totals_row["output"] or 0,
        "cache_read": cache_read_total,
        "cache_write": (totals_row["w5m"] or 0) + (totals_row["w1h"] or 0),
        "requests": totals_row["requests"] or 0,
        "sessions": sessions_in_range or 0,
        "cost": sum(m["cost"] for m in models),
        "sidechain_tokens": sidechain,
        "cache_hit_rate": cache_read_total / (cache_read_total + fresh_input)
        if (cache_read_total + fresh_input)
        else 0,
    }

    # Lifetime figures come from the stats cache plus the transcripts that
    # postdate it; the transcript window alone is barely a month.
    per_host = host_scalars()
    meta = merged_meta(per_host)
    lifetime = lifetime_models(per_host)
    lifetime_list = build_model_list(lifetime, colors)
    transcript_first = query("SELECT MIN(ts_epoch) AS e FROM requests")[0]["e"]
    totals = {
        "tokens": sum(m["tokens"] for m in lifetime_list),
        "cost": sum(m["cost"] for m in lifetime_list),
        "requests": query("SELECT COUNT(*) AS n FROM requests")[0]["n"] or 0,
        "sessions": int(meta.get("total_sessions") or 0)
        or (query("SELECT COUNT(DISTINCT session_id) AS n FROM requests")[0]["n"] or 0),
        "messages": int(meta.get("total_messages") or 0),
        "first_day": meta.get("first_session_date") or "",
        "lifetime_through": meta.get("last_computed") or "",
        "transcript_first_day": datetime.fromtimestamp(transcript_first).strftime("%Y-%m-%d")
        if transcript_first
        else "",
    }

    # "All" reports the lifetime picture; the shorter ranges are transcript-only,
    # where every request is individually accounted for.
    if range_key == "all" and not filters:
        models = lifetime_list
        range_stats.update(
            {
                "tokens": totals["tokens"],
                "input": sum(m["input"] for m in models),
                "output": sum(m["output"] for m in models),
                "cache_read": sum(m["cache_read"] for m in models),
                "cache_write": sum(m["cache_write"] for m in models),
                "cost": totals["cost"],
                "sessions": totals["sessions"],
                "requests_partial": True,
            }
        )
        cached = range_stats["cache_read"]
        fresh = range_stats["input"] + range_stats["cache_write"]
        range_stats["cache_hit_rate"] = cached / (cached + fresh) if (cached + fresh) else 0

    # Rolling windows. When the account endpoint answers, its reset times define
    # the exact window the percentages refer to, so the token counts line up with
    # the gauges instead of approximating them.
    session_reset = parse_iso((limits.get("five_hour") or {}).get("resets_at"))
    week_reset = parse_iso((limits.get("seven_day") or {}).get("resets_at"))
    session_start = (session_reset - SESSION_WINDOW) if session_reset else (now - SESSION_WINDOW)
    week_start = (week_reset - WEEK_WINDOW) if week_reset else (now - WEEK_WINDOW)
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)

    windows = {
        "session": {
            **window_totals(session_start.timestamp()),
            "start": session_start.isoformat(),
            "anchored": session_reset is not None,
        },
        "week": {
            **window_totals(week_start.timestamp()),
            "start": week_start.isoformat(),
            "anchored": week_reset is not None,
        },
        "today": {**window_totals(midnight.timestamp()), "start": midnight.isoformat()},
    }

    # Daily series — transcripts only, so every day is measured the same way.
    daily_map = {}
    for r in query(
        f"SELECT date(ts_epoch, 'unixepoch', 'localtime') AS day, model,"
        f" SUM(input + output + cache_read + cache_w5m + cache_w1h) AS tokens"
        f" FROM requests WHERE {scope} GROUP BY day, model ORDER BY day",
        params,
    ):
        day = daily_map.setdefault(r["day"], {"date": r["day"], "by_model": {}})
        day["by_model"][r["model"]] = day["by_model"].get(r["model"], 0) + (r["tokens"] or 0)

    # Fill the quiet days so the x-axis measures elapsed time rather than
    # activity — a gap in usage should look like a gap.
    if daily_map:
        first = datetime.strptime(min(daily_map), "%Y-%m-%d").date()
        if range_start is not None:
            first = max(first, datetime.fromtimestamp(range_start).date())
        last = datetime.now().date()
        cursor = first
        while cursor <= last:
            daily_map.setdefault(cursor.isoformat(), {"date": cursor.isoformat(), "by_model": {}})
            cursor += timedelta(days=1)

    daily = sorted(daily_map.values(), key=lambda d: d["date"])
    for day in daily:
        day["total"] = sum(day["by_model"].values())

    # The usual day, on the same rule as the by-hour baseline: days you actually
    # worked, and never today, which is still being written.
    worked = [d for d in daily if d["date"] < midnight.date().isoformat() and d["total"] > 0]
    daily_usual = {
        "tokens": round(sum(d["total"] for d in worked) / len(worked)) if worked else 0,
        "days": len(worked),
    }

    projects = [
        {**p, "project": p["project"] or "(none)"} for p in breakdown("project", scope, params, 15)
    ]
    hosts = breakdown("host", scope, params)

    # The closest the transcripts come to "what did this feature cost": every
    # request records its branch, where PR links exist only for GitHub. The
    # default branches and a detached HEAD are not one piece of work, so they are
    # totalled for the card's note rather than listed.
    on_default = f"COALESCE(branch, '') IN {DEFAULT_BRANCHES}"
    branches = breakdown("branch", f"{scope} AND NOT {on_default}", params, 15)
    default_branch_tokens = query(
        "SELECT SUM(input + output + cache_read + cache_w5m + cache_w1h) AS t"
        f" FROM requests WHERE {scope} AND {on_default}",
        params,
    )[0]["t"] or 0

    return {
        "version": version,
        "generated_at": now.isoformat(),
        "range": range_key,
        "project": project or "all",
        "project_options": [
            r["project"]
            for r in query(
                "SELECT project, SUM(input + output + cache_read + cache_w5m + cache_w1h) AS t"
                " FROM requests WHERE project != '' GROUP BY project ORDER BY t DESC"
            )
        ],
        "host": host or "all",
        "host_options": [
            r["host"]
            for r in query(
                "SELECT host, SUM(input + output + cache_read + cache_w5m + cache_w1h) AS t"
                " FROM requests WHERE host != '' GROUP BY host ORDER BY t DESC"
            )
        ],
        "limits": limits,
        "totals": totals,
        "range_stats": range_stats,
        "windows": windows,
        "models": models,
        "daily": daily,
        "daily_usual": daily_usual,
        "hourly": hourly_series(project, host, days, midnight),
        "monthly": monthly_series(meta),
        "projects": projects,
        "hosts": hosts,
        "branches": branches,
        "default_branch_tokens": default_branch_tokens,
        "context_mark": context_mark(),
        "sessions": recent_sessions(scope, params),
        "live_sessions": live_sessions(),
        "long_sessions": long_sessions(scope, params, machine_agents()),
        "automated_recent": automated_recent(),
        "cost_enabled": bool(CONFIG.get("show_cost", True)),
        "other_color": OTHER_COLOR,
    }


def breakdown(column, where, params, limit=-1):
    """Tokens, sessions, requests and API-equivalent cost per value of `column`,
    largest first. Cost is summed per model, since each model has its own rates."""
    cost = {}
    for r in query(
        f"SELECT {column} AS value, model, {TOKEN_SUM} FROM requests"
        f" WHERE {where} GROUP BY value, model",
        params,
    ):
        cost[r["value"]] = cost.get(r["value"], 0) + row_cost(r)
    return [
        {
            column: r["value"],
            "tokens": r["tokens"] or 0,
            "requests": r["requests"] or 0,
            "sessions": r["sessions"] or 0,
            "cost": cost.get(r["value"], 0.0),
        }
        for r in query(
            f"SELECT {column} AS value, COUNT(DISTINCT session_id) AS sessions, {TOKEN_SUM}"
            f" FROM requests WHERE {where} GROUP BY value ORDER BY tokens DESC LIMIT ?",
            [*params, limit],
        )
    ]


def session_costs(session_ids):
    if not session_ids:
        return {}
    marks = ",".join("?" * len(session_ids))
    rows = query(
        f"SELECT session_id, model, {TOKEN_SUM} FROM requests"
        f" WHERE session_id IN ({marks}) GROUP BY session_id, model",
        session_ids,
    )
    costs = {}
    for r in rows:
        costs[r["session_id"]] = costs.get(r["session_id"], 0) + row_cost(r)
    return costs


def _session_rows(sql, params):
    rows = query(sql, params)
    costs = session_costs([r["session_id"] for r in rows if r["session_id"]])
    return [
        {
            "id": r["session_id"],
            "title": r["title"] or "",
            "host": r["host"] or "",
            "project": r["project"] or "",
            # The project label is only the last path segment, so a session run
            # in a subdirectory reads as "release" rather than the repo it is in.
            # Carry the working directory too, shortened for display.
            "path": short_path(r["cwd"] or ""),
            "branch": r["branch"] or "",
            "automated": (r["entrypoint"] or "cli") != "cli",
            "models": sorted({model_label(m) for m in (r["models"] or "").split(",") if m}),
            "turns": r["requests"] or 0,
            "tokens": r["tokens"] or 0,
            "cost": costs.get(r["session_id"], 0.0),
            "start": datetime.fromtimestamp(r["start"], timezone.utc).isoformat(),
            "end": datetime.fromtimestamp(r["end"], timezone.utc).isoformat(),
        }
        for r in rows
    ]


SESSION_SELECT = (
    "SELECT r.session_id AS session_id, MIN(ts_epoch) AS start, MAX(ts_epoch) AS end,"
    " MAX(r.host) AS host, MAX(project) AS project, MAX(cwd) AS cwd, MAX(branch) AS branch,"
    # A name the session was given (`--name`, `/rename`) is what `/resume` and
    # `claude attach` show, so it wins over the title Claude Code generated.
    " GROUP_CONCAT(DISTINCT model) AS models, COALESCE(i.name, t.title) AS title,"
    " MAX(s.entrypoint) AS entrypoint,"
    f" {TOKEN_SUM}"
    " FROM requests r"
    " LEFT JOIN titles t ON t.session_id = r.session_id"
    " LEFT JOIN session_info i ON i.session_id = r.session_id"
    " LEFT JOIN sessions s ON s.session_id = r.session_id"
)

# Sessions Claude Code opened programmatically — plugin hooks such as the
# security reviewer start one per run. Real usage, but not a window you opened,
# so they are counted rather than listed as "running". Unknown means old rows
# ingested before entrypoints were recorded; treat those as interactive.
INTERACTIVE_ONLY = "(s.entrypoint IS NULL OR s.entrypoint = 'cli')"


def recent_sessions(scope, params):
    return _session_rows(
        f"{SESSION_SELECT} WHERE {scope} GROUP BY r.session_id ORDER BY end DESC LIMIT 20", params
    )


def live_sessions(limit=8):
    """The Claude Code windows you have open, most recently active first.

    Several commonly run at once — one per project — and each appends to its own
    transcript, so picking the single most recent request made the panel flip
    between them. Sessions opened programmatically are excluded here and counted
    separately. When nothing is running, the most recent session stands in so the
    panel is never empty.
    """
    cutoff = time.time() - OPEN_WINDOW
    rows = _session_rows(
        f"{SESSION_SELECT} WHERE {INTERACTIVE_ONLY} GROUP BY r.session_id"
        " HAVING MAX(ts_epoch) >= ? ORDER BY end DESC LIMIT ?",
        (cutoff, limit),
    )
    if not rows:
        rows = _session_rows(
            f"{SESSION_SELECT} WHERE {INTERACTIVE_ONLY} GROUP BY r.session_id"
            " ORDER BY end DESC LIMIT 1",
            (),
        )
    ids = [r["id"] for r in rows if r["id"]]
    if not ids:
        return []

    marks = ",".join("?" * len(ids))
    detail = {
        d["session_id"]: d
        for d in query(
            f"SELECT session_id, {TOKEN_SUM} FROM requests"
            f" WHERE session_id IN ({marks}) GROUP BY session_id",
            ids,
        )
    }
    progress = session_progress(ids)
    now = time.time()
    for row in rows:
        row["context"] = progress[row["id"]]["context"] if row["id"] else 0
        d = detail.get(row["id"])
        if d:
            row.update(
                {
                    "input": d["input"] or 0,
                    "output": d["output"] or 0,
                    "cache_read": d["cache_read"] or 0,
                    "cache_write": (d["w5m"] or 0) + (d["w1h"] or 0),
                }
            )
        row["active"] = (now - datetime.fromisoformat(row["end"]).timestamp()) < LIVE_WINDOW
    return rows


def session_progress(ids):
    """Per session: its newest main-thread request, its compactions oldest first,
    and the context it carries now.

    Shared by both session lists, so a session on each shows the same context.
    It is the sum the handoff hook measures: the last request's prompt, input
    plus cache read and writes.
    """
    marks = ",".join("?" * len(ids))
    # With a single max() SQLite takes the bare columns from the row holding the
    # maximum, so this is one pass, not one per session.
    latest = {r["session_id"]: r for r in query(
        "SELECT session_id, MAX(ts_epoch) AS ts_epoch, cwd, branch,"
        " input + cache_read + cache_w5m + cache_w1h AS context FROM requests"
        f" WHERE sidechain = 0 AND session_id IN ({marks}) GROUP BY session_id",
        ids,
    )}
    compactions = {}
    for c in query(
        f"SELECT * FROM compactions WHERE session_id IN ({marks}) ORDER BY ts_epoch", ids
    ):
        compactions.setdefault(c["session_id"], []).append(c)

    progress = {}
    for sid in ids:
        last, done = latest.get(sid), compactions.get(sid, [])
        compacted = done[-1] if done else None
        # A compaction newer than the last request is what the next request will
        # start from; otherwise the last request's prompt is the context.
        if compacted and (not last or compacted["ts_epoch"] > last["ts_epoch"]):
            context = compacted["post_tokens"] or 0
        else:
            context = last["context"] if last else 0
        progress[sid] = {"last": last, "compactions": done, "context": context}
    return progress


def session_prs(ids):
    """{session id: the pull requests it opened, oldest first}"""
    prs = {}
    for p in query(
        f"SELECT * FROM session_prs WHERE session_id IN ({','.join('?' * len(ids))}) ORDER BY ts_epoch", ids
    ):
        label = f"{(p['repo'] or '').rsplit('/', 1)[-1]}#{p['number']}" if p["number"] else p["url"]
        prs.setdefault(p["session_id"], []).append({"url": p["url"], "label": label})
    return prs


def context_mark():
    """What a session's context is measured against: the handoff mark when one is
    set, otherwise the model's context window."""
    handoff = int(CONFIG.get("handoff_tokens") or 0)
    return {"tokens": handoff or int(CONFIG.get("context_window", 1_000_000)), "handoff": bool(handoff)}


def machine_agents(stale=AGENTS_STALE):
    """Each machine's open sessions, from the `agents.json` its sync uploads.

    {machine: {session id: entry}}, where an entry is one row of that machine's
    `claude agents --json`. A machine whose list is missing or older than `stale`
    seconds is left out, so its sessions read as unknown rather than ended.
    The age is the file's mtime on this server — the sync uploads it without
    preserving times — so the two machines' clocks are never compared.
    """
    machines = {}
    now = time.time()
    for host, directory in ingest.host_dirs(CONFIG["claude_dir"], CONFIG["local_host"]):
        path = directory / "agents.json"
        try:
            if now - path.stat().st_mtime > stale:
                continue
            entries = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(entries, list):
            machines[host] = {
                e["sessionId"]: e for e in entries if isinstance(e, dict) and e.get("sessionId")
            }
    return machines


def visible(text):
    """The text with characters that show as nothing, or reorder it, spelled out."""
    def hidden(c):
        return c not in " \n\t" and (unicodedata.category(c) in HIDDEN_CATEGORIES or HIDDEN.match(c))

    return "".join(f"\\u{{{ord(c):x}}}" if hidden(c) else c for c in text)


def line_diff(old, new):
    """Both texts in full, every line marked as removed, added or in both."""
    old, new = old.split("\n"), new.split("\n")
    lines = []
    for tag, i, j, k, l in difflib.SequenceMatcher(None, old, new).get_opcodes():
        if tag == "equal":
            lines += [f"  {line}" for line in old[i:j]]
        else:
            lines += [f"- {line}" for line in old[i:j]] + [f"+ {line}" for line in new[k:l]]
    return "\n".join(lines)


def describe_input(tool, fields):
    """Everything a tool call would do: the command, the plan or all fields, and a note on the first two."""
    fields = dict(fields)
    if tool == "Edit" and all(isinstance(fields.get(key), str) for key in ("old_string", "new_string")):
        diff = line_diff(visible(fields.pop("old_string")), visible(fields.pop("new_string")))
        return f"{describe_input('', fields)[0]}\n{diff}", ""
    main = fields.pop({"Bash": "command", "ExitPlanMode": "plan"}.get(tool), "")
    # Indented, a further line of a value cannot pass for the next field.
    lines = "\n".join(
        f"{key}: {value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}"
        .replace("\n", "\n    ")
        for key, value in fields.items()
    )
    return (visible(main), visible(lines)) if main else (visible(lines), "")


def read_questions(fields):
    """What AskUserQuestion asks. ValueError when the device could not show or answer it."""
    try:
        questions = [
            {
                "question": visible(q["question"]),
                "multiple": q.get("multiSelect") is True,
                "options": [
                    {"label": visible(o["label"]), "description": visible(o["description"])}
                    for o in q["options"]
                ],
            }
            for q in fields["questions"]
        ]
    except (AttributeError, KeyError, TypeError):
        raise ValueError from None
    if not questions or not all(q["options"] for q in questions):
        raise ValueError
    return questions


def choices_fit(choices, questions):
    """Whether every question has its list of chosen options: one, or with "multiple" at least one."""
    return isinstance(choices, list) and len(choices) == len(questions) and all(
        isinstance(chosen, list)
        and all(type(i) is int and 0 <= i < len(q["options"]) for i in chosen)
        and len(set(chosen)) == len(chosen)
        and (len(chosen) >= 1 if q["multiple"] else len(chosen) == 1)
        for chosen, q in zip(choices, questions)
    )


def add_request(body):
    """Keep a machine's request until it is answered, and return its id.

    ValueError when it asks something that the device could not show.
    """
    if body["tool"] == "ExitPlanMode" and not body["input"].get("plan"):
        raise ValueError
    text, note = describe_input(body["tool"], body["input"])
    questions = read_questions(body["input"]) if body["tool"] == "AskUserQuestion" else []
    folder = visible(f"folder: {short_path(body['cwd'])}".replace("\n", "\n    "))
    now = time.time()
    rid = secrets.token_urlsafe(16)
    with _requests_lock:
        _drop_silent_requests()
        _requests[rid] = {
            "id": rid,
            "session": body["session"],
            "machine": body["machine"],
            "project": visible(project_name(body["cwd"])),
            "tool": visible(body["tool"]),
            "text": text,
            "note": f"{folder}\n{note}".rstrip("\n"),
            "questions": questions,
            "since": int(now * 1000),
            "seen": now,
            "answer": None,
            "choices": None,
        }
    return rid


def _drop_request(rid):
    """Forget a request. Call it with the lock held."""
    request = _requests.pop(rid, None)
    if request:
        _settled[request["session"]] = time.time()
    return request


def _drop_silent_requests():
    """Forget the requests nobody asks about any more. Call it with the lock held."""
    now = time.time()
    for rid in [r["id"] for r in _requests.values() if now - r["seen"] > REQUEST_SILENT]:
        _drop_request(rid)


def poll_request(rid):
    """What the machine that asked gets to know, None once the request is over.

    An answer is handed over once, and not to a machine that was silent for a while:
    after hours asleep it would run something allowed long ago.
    """
    with _requests_lock:
        _drop_silent_requests()
        request = _requests.get(rid)
        if not request:
            return None
        if request["answer"]:
            _drop_request(rid)
        request["seen"] = time.time()
        return {"id": rid, "answer": request["answer"], "choices": request["choices"]}


def withdraw_request(rid):
    with _requests_lock:
        return _drop_request(rid)


def answer_request(rid, answer, choices=None):
    """Whether the answer counted: only the first one to a request still open does.

    ValueError when it allows a question without saying what was chosen.
    """
    with _requests_lock:
        _drop_silent_requests()
        request = _requests.get(rid)
        if not request or request["answer"]:
            return False
        if request["questions"] and answer == "allow":
            if not choices_fit(choices, request["questions"]):
                raise ValueError
            request["choices"] = choices
        request["answer"] = answer
        _settled[request["session"]] = time.time()
        return True


def open_requests():
    """The requests without an answer, the longest wait first."""
    now = time.time()
    with _requests_lock:
        _drop_silent_requests()
        for sid in [sid for sid, at in _settled.items() if now - at > REQUEST_SETTLED]:
            del _settled[sid]
        return [
            {key: value for key, value in r.items() if key not in ("seen", "answer", "choices")}
            for r in _requests.values() if not r["answer"]
        ]


def project_name(cwd):
    """~/Projects/api/.claude/worktrees/fix -> api"""
    return short_path(cwd).split("/")[:3][-1]


def device_status(entry):
    """One of DEVICE_STATUSES for a running session's entry."""
    if entry.get("error") or entry.get("state") == "failed":
        return "error"
    if entry.get("status") == "waiting":
        return "approval" if entry.get("waitingFor") in APPROVALS else "input"
    if entry.get("status") == "idle":
        # Only a background session says whether its turn ended with a question.
        return {"blocked": "input", "working": "working"}.get(entry.get("state"), "done")
    return "working"


def device_sessions():
    """What a small display shows: the running sessions, their permission requests, and
    the machines that went silent."""
    now = time.time()
    machines = machine_agents(DEVICE_STALE)
    requests = open_requests()
    for request in requests:
        entry = machines.get(request["machine"], {}).get(request["session"], {})
        request["title"] = visible(entry.get("name") or "")
    asking = {r["session"] for r in requests}
    # Read from memory: the database is locked while transcripts are read, and the device waits for this.
    contexts, mark = _state["contexts"], context_mark()
    rows = []
    for machine, entries in machines.items():
        for sid, entry in entries.items():
            # Without a process it was stopped, however long ago.
            if not entry.get("pid") or entry.get("unused"):
                continue
            status = device_status(entry)
            since = entry.get("since") or entry["startedAt"]
            if sid in asking:
                status = "approval"
            elif now - since / 1000 > DEVICE_STATUSES[status]:
                continue
            elif entry.get("status") == "waiting":
                status = "working" if sid in _settled else "terminal"
            rows.append({
                "id": sid,
                "machine": machine,
                "project": project_name(entry["cwd"]),
                "title": entry.get("name") or "",
                "status": status,
                "since": since,
                "over_mark": contexts[sid] if contexts.get(sid, 0) >= mark["tokens"] else None,
            })
    order = list(DEVICE_STATUSES)
    rows.sort(key=lambda r: (order.index(r["status"]), r["since"]))
    silent = [
        host for host, directory in ingest.host_dirs(CONFIG["claude_dir"], CONFIG["local_host"])
        if host not in machines and (directory / "agents.json").exists()
    ]
    return {"sessions": rows, "requests": requests, "silent": silent, "limits": device_limits()}


def device_limits():
    """How much of the plan is used, for the windows that are known and still running."""
    limits = _state["limits"]
    now = time.time()
    if now - limits.get("fetched_at", 0) > LIMITS_STALE:
        return []
    rows = []
    for window, key in (("week", "seven_day"), ("session", "five_hour")):
        gauge = limits.get(key)
        resets = parse_iso(gauge["resets_at"]) if gauge else None
        # Past its reset the number is about a window that is over.
        if gauge and not (resets and resets.timestamp() <= now):
            rows.append({
                "window": window,
                "percent": round(gauge["utilization"]),
                "resets": int(resets.timestamp() * 1000) if resets else None,
            })
    return rows


def last_message(machine, sid):
    """The last thing Claude said in a session, and when. The transcripts arrive once a minute."""
    directory = dict(ingest.host_dirs(CONFIG["claude_dir"], CONFIG["local_host"]))[machine]
    # `claude remote-control` keeps its own in a folder below, empty until it is used.
    for place in (f"{sid}.jsonl", f"{sid}/remote-control/{sid}.jsonl"):
        for path in directory.glob(f"projects/*/{place}"):
            with path.open("rb") as f:
                f.seek(max(0, path.stat().st_size - MESSAGE_TAIL))
                lines = f.read().splitlines()
            for line in reversed(lines):
                try:
                    record = json.loads(line)
                except ValueError:  # cut off at the start of the tail, or still being written
                    continue
                if record.get("type") != "assistant" or record.get("isSidechain"):
                    continue
                parts = [b["text"] for b in record["message"]["content"] if b.get("type") == "text"]
                text = "\n\n".join(parts).strip()
                if text and text != NO_MESSAGE:
                    return {"text": text, "at": int(parse_iso(record["timestamp"]).timestamp() * 1000)}
    return None


def session_details(sid):
    """What a device shows about one of the sessions in its list, None for any other."""
    session = next((s for s in device_sessions()["sessions"] if s["id"] == sid), None)
    if not session:
        return None
    progress = session_progress([sid])[sid]
    return {
        "message": last_message(session["machine"], sid),
        "branch": (progress["last"]["branch"] if progress["last"] else None) or "",
        "prs": [pr["label"] for pr in session_prs([sid]).get(sid, [])],
        "context": progress["context"],
        "mark": context_mark()["tokens"],
    }


# Background sessions, sessions started from a handoff, and anything compacted:
# the ones that run long and are hard to find again.
LONG_SESSION = (
    "(i.kind = 'bg' OR i.handoff IS NOT NULL OR i.name LIKE 'handoff-%'"
    " OR EXISTS (SELECT 1 FROM compactions c WHERE c.session_id = r.session_id))"
)


def _resume_command(session_id, cwd):
    """`cd <dir> && claude --resume <id>`, with the home prefix left unquoted so it expands."""
    path = short_path(cwd)
    if path.startswith("~/"):
        where = "~/" + shlex.quote(path[2:])
    else:
        where = shlex.quote(path or ".")
    return f"cd {where} && claude --resume {session_id}"


def long_sessions(scope, params, agents):
    """Long-running sessions for the section of that name, open ones first.

    The page's filters choose which sessions appear, but a session a machine
    reports open is listed whatever the range — those are the ones to get back
    into. The figures on each card cover the whole session, not the range.
    """
    open_ids = [sid for entries in agents.values() for sid in entries]
    marks = ",".join("?" * len(open_ids))
    # Open ones rank first, so the limit can never cut a session that is idle but
    # still running. Only with something open: SQLite folds an empty IN () to the
    # literal 0, which ORDER BY would read as a column number.
    open_first = f"r.session_id IN ({marks}) DESC, " if open_ids else ""
    ids = [
        r["session_id"]
        for r in query(
            "SELECT r.session_id FROM requests r"
            " LEFT JOIN session_info i ON i.session_id = r.session_id"
            f" WHERE {LONG_SESSION} AND (({scope}) OR r.session_id IN ({marks}))"
            f" GROUP BY r.session_id ORDER BY {open_first}MAX(r.ts_epoch) DESC LIMIT ?",
            [*params, *open_ids, *open_ids, LONG_SESSIONS_LIMIT],
        )
    ]
    if not ids:
        return []

    marks = ",".join("?" * len(ids))
    rows = _session_rows(
        f"{SESSION_SELECT} WHERE r.session_id IN ({marks}) GROUP BY r.session_id", ids
    )
    info = {r["session_id"]: dict(r) for r in query(
        f"SELECT * FROM session_info WHERE session_id IN ({marks})", ids
    )}
    progress = session_progress(ids)
    prs = session_prs(ids)

    for row in rows:
        sid = row["id"]
        meta = info.get(sid, {})
        last, done = progress[sid]["last"], progress[sid]["compactions"]
        compacted = done[-1] if done else None
        if last:
            row["path"] = short_path(last["cwd"] or "")
            row["branch"] = last["branch"] or ""

        entries = agents.get(row["host"])
        entry = (entries or {}).get(sid)
        if entries is None:
            status = "unknown"
        elif entry:
            # The CLI's own words: "busy", "idle", or a state such as "blocked".
            status = entry.get("state") or entry.get("status") or "open"
        else:
            status = "ended"

        if entry and entry.get("kind") == "background":
            command = f"claude attach {entry.get('id') or sid[:8]}"
        elif entry:
            command = None  # open in a terminal on that machine
        else:
            command = _resume_command(sid, last["cwd"] if last else "")

        row.update(
            {
                "background": meta.get("kind") == "bg",
                "status": status,
                "open": entry is not None,
                "context": progress[sid]["context"],
                "compactions": len(done),
                "last_compaction": {
                    "at": datetime.fromtimestamp(compacted["ts_epoch"], timezone.utc).isoformat(),
                    "trigger": compacted["trigger"] or "",
                    "before": compacted["pre_tokens"] or 0,
                    "after": compacted["post_tokens"] or 0,
                } if compacted else None,
                "summary": meta.get("summary"),
                "summary_at": datetime.fromtimestamp(meta["summary_at"], timezone.utc).isoformat()
                if meta.get("summary_at") else None,
                "handoff": short_path(meta["handoff"]) if meta.get("handoff") else None,
                "remote_url": meta.get("remote_url") if status != "ended" else None,
                "prs": prs.get(sid, []),
                "command": command,
            }
        )
    rows.sort(key=lambda r: (not r["open"], -datetime.fromisoformat(r["end"]).timestamp()))
    return rows


def automated_recent():
    """Plugin-spawned sessions in the same window — counted, not listed."""
    row = query(
        "SELECT COUNT(DISTINCT r.session_id) AS sessions,"
        " SUM(input + output + cache_read + cache_w5m + cache_w1h) AS tokens"
        " FROM requests r JOIN sessions s ON s.session_id = r.session_id"
        " WHERE s.entrypoint IS NOT NULL AND s.entrypoint != 'cli' AND r.ts_epoch >= ?",
        (time.time() - OPEN_WINDOW,),
    )[0]
    return {"sessions": row["sessions"] or 0, "tokens": row["tokens"] or 0}


# --- background refresh ----------------------------------------------------


def base_limits_interval():
    return max(LIMITS_MIN_INTERVAL, int(CONFIG.get("limits_refresh_seconds", 300)))


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return -1


def credentials_path():
    """The .credentials.json to read the account token from.

    One account across every machine, so any machine's token answers for all of
    them. Claude Code rotates the token in place, and each machine syncs its own
    copy, so the most recently written file is the one least likely to have
    expired — a machine idle for a week carries a token that no longer works.
    Set `limits_host` to pin a specific machine instead. Resolved per call, not
    once at startup, so a fresher token is picked up without a restart.
    """
    directories = dict(ingest.host_dirs(CONFIG["claude_dir"], CONFIG["local_host"]))
    pinned = CONFIG.get("limits_host")
    if pinned and pinned in directories:
        return str(directories[pinned] / ".credentials.json")

    found = [d / ".credentials.json" for d in directories.values()]
    found = [path for path in found if path.is_file()]
    if not found:
        # Nothing to read; name a plausible path so the error says where it looked.
        return str(Path(CONFIG["claude_dir"]) / ".credentials.json")
    return str(max(found, key=_mtime))


def refresh_limits(manual=False):
    """Call the account endpoint, fold the result into state, reschedule.

    Shared by the background loop and the manual refresh button, so both take the
    same backoff and persistence path. A manual call is allowed during a backoff
    — the point of the button is to ask again now — but is rate-limited itself so
    the endpoint cannot be hammered from the page.
    """
    with _limits_lock:
        with _state_lock:
            waited = time.time() - _state["last_limits_attempt"]
            if manual and waited < MANUAL_COOLDOWN:
                return {"ok": False, "cooldown": max(1, round(MANUAL_COOLDOWN - waited))}
            _state["last_limits_attempt"] = time.time()

        result = limits_api.fetch(credentials_path())
        persist = None
        with _state_lock:
            previous = _state["limits"]
            interval = _state["limits_interval"] or base_limits_interval()
            if result.get("ok"):
                interval = base_limits_interval()
                current = persist = {**result, "fetched_at": time.time()}
                _state["next_limits"] = time.time() + interval
            else:
                # A failed poll keeps the last good numbers on screen, marked
                # stale, rather than blanking the gauges over a transient 429.
                current = (
                    {**previous, "stale_error": result["error"]}
                    if previous.get("ok")
                    else result
                )
                if manual:
                    # Pressing the button must not stretch the automatic
                    # schedule; only honour an explicit Retry-After.
                    if result.get("retry_after"):
                        _state["next_limits"] = max(
                            _state["next_limits"], time.time() + result["retry_after"]
                        )
                else:
                    interval = min(
                        LIMITS_MAX_INTERVAL, result.get("retry_after") or interval * 2
                    )
                    _state["next_limits"] = time.time() + interval
                    print(f"limits: {result['error']} — next attempt in {interval}s")
            _state["limits_interval"] = interval
            if current != previous:
                _state["limits"] = current
                _state["version"] += 1

        if persist:
            try:
                with _db_lock:
                    DB.execute(
                        "INSERT INTO meta VALUES ('limits', ?)"
                        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (json.dumps(persist),),
                    )
                    DB.commit()
            except (sqlite3.Error, TypeError):
                pass
        return result


def stats_signature(local_host):
    """The mtime of every machine's stats-cache.json.

    Claude Code rewrites the cache as it recomputes, and a synced-in machine's
    copy lands whenever its sync runs. The server outlives both by weeks, so the
    file is watched rather than read once at startup — otherwise the lifetime
    and by-month cards freeze on whatever had arrived when the process started.
    """
    return tuple(
        (host, _mtime(directory / "stats-cache.json"))
        for host, directory in ingest.host_dirs(CONFIG["claude_dir"], local_host)
    )


def refresher():
    """Watch the transcripts continuously; poll the account endpoint sparingly.

    Transcript polling is local file I/O and costs nothing, so it stays on a
    few-second loop. Clients are notified at most once per `notify_seconds`,
    because an active Claude session appends every few seconds and a redraw per
    append reads as the page reloading itself.
    """
    poll = max(1, int(CONFIG.get("poll_seconds", 3)))
    notify_every = max(1, int(CONFIG.get("notify_seconds", 10)))

    local_host = CONFIG["local_host"]
    with _db_lock:
        ingest.import_lifetime(DB, CONFIG["claude_dir"], local_host)
        ingest.ingest(DB, CONFIG["claude_dir"], local_host)
    stats_seen = stats_signature(local_host)
    agents_seen = machine_agents()

    while True:
        # Compared by content: every machine re-uploads its list each minute, and
        # only a session starting, stopping or changing state is news. A list
        # going stale changes this too, which is what turns its sessions unknown.
        agents = machine_agents()
        if agents != agents_seen:
            agents_seen = agents
            with _state_lock:
                _state["version"] += 1

        try:
            with _db_lock:
                if ingest.ingest(DB, CONFIG["claude_dir"], local_host):
                    with _state_lock:
                        _state["version"] += 1

            signature = stats_signature(local_host)
            if signature != stats_seen:
                stats_seen = signature
                with _db_lock:
                    ingest.import_lifetime(DB, CONFIG["claude_dir"], local_host)
                with _state_lock:
                    _state["version"] += 1

            progress = session_progress([sid for entries in agents.values() for sid in entries])
            _state["contexts"] = {sid: p["context"] for sid, p in progress.items()}
        except sqlite3.Error as exc:
            print(f"ingest error: {exc}")

        with _state_lock:
            due = time.time() >= _state["next_limits"]
        if due:
            refresh_limits()

        # Coalesce: publish the newest version, never more often than the
        # interval, and never drop the last change.
        with _state_lock:
            pending = _state["version"] != _state["published"]
            if pending and time.time() - _state["published_at"] >= notify_every:
                _state["published"] = _state["version"]
                _state["published_at"] = time.time()
        time.sleep(poll)


# --- http ------------------------------------------------------------------


PERMISSIONS = "/api/permissions"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    unread_body = False

    def parse_request(self):
        parsed = super().parse_request()
        if parsed:
            self.unread_body = "Content-Length" in self.headers or "Transfer-Encoding" in self.headers
        return parsed

    def log_message(self, *_args):
        pass

    def _send(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # A body that was not read would be taken for the next request on the line.
        if self.close_connection or self.unread_body:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        params = parse_qs(url.query)

        if url.path in ("/", "/index.html"):
            page = (BASE / "index.html").read_bytes()
            return self._send(200, page, "text/html; charset=utf-8")

        if url.path == "/api/snapshot":
            range_key = params.get("range", [CONFIG.get("default_range", "30d")])[0]
            if range_key not in RANGES:
                range_key = "30d"
            project = params.get("project", ["all"])[0]
            host = params.get("host", ["all"])[0]
            payload = json.dumps(build_snapshot(range_key, project, host)).encode()
            return self._send(200, payload, "application/json")

        if url.path == "/api/stream":
            return self.stream()

        if url.path == "/api/sessions" and DEVICE_TOKEN:
            if self._has_token(DEVICE_TOKEN):
                self.device_stream()
            return None

        if url.path.startswith("/api/sessions/") and DEVICE_TOKEN:
            if self._has_token(DEVICE_TOKEN):
                details = session_details(url.path.removeprefix("/api/sessions/"))
                self._send_json(200 if details else 404, details or {})
            return None

        if url.path.startswith(PERMISSIONS + "/") and HOOK_TOKEN:
            if self._has_token(HOOK_TOKEN):
                reply = poll_request(url.path.removeprefix(PERMISSIONS + "/"))
                self._send_json(200 if reply else 404, reply or {})
            return None

        return self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_DELETE(self):
        path = urlparse(self.path).path
        if not path.startswith(PERMISSIONS + "/") or not HOOK_TOKEN:
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        if self._has_token(HOOK_TOKEN):
            withdraw_request(path.removeprefix(PERMISSIONS + "/"))
            self._send_json(200, {})
        return None

    def _has_token(self, token):
        """Whether the request carries this token. If not, it is refused here."""
        sent = self.headers.get("Authorization", "").encode()
        if hmac.compare_digest(sent, f"Bearer {token}".encode()):
            return True
        self._send(401, b"wrong token", "text/plain; charset=utf-8")
        return False

    def _send_json(self, status, value):
        self._send(status, json.dumps(value).encode(), "application/json")

    def _read_json(self):
        """The request's body as an object, or None when it is too long or not one."""
        try:
            length = int(self.headers.get("Content-Length", ""))
            if not 0 < length <= REQUEST_MAX_BYTES:
                raise ValueError
            text = self.rfile.read(length)
            self.unread_body = False
            body = json.loads(text)
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def ask_permission(self):
        """A machine's hook asks whether a tool call may run."""
        body = self._read_json() or {}
        fits = isinstance(body.get("input"), dict) and all(
            isinstance(body.get(key), str) for key in ("machine", "session", "cwd", "tool")
        )
        if not fits:
            return self._send_json(400, {})
        try:
            rid = add_request(body)
        except ValueError:
            return self._send_json(400, {})
        # Without a device the answer can only come later, and not every session can wait.
        return self._send_json(200, {"id": rid, "device": _devices > 0})

    def answer_permission(self):
        """The device answers a request."""
        body = self._read_json() or {}
        if body.get("answer") not in ("allow", "deny"):
            return self._send_json(400, {})
        try:
            counted = answer_request(str(body.get("id")), body["answer"], body.get("choices"))
        except ValueError:
            return self._send_json(400, {})
        return self._send_json(200 if counted else 409, {})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == PERMISSIONS and HOOK_TOKEN:
            return self.ask_permission() if self._has_token(HOOK_TOKEN) else None
        if path == "/api/answer" and DEVICE_TOKEN:
            return self.answer_permission() if self._has_token(DEVICE_TOKEN) else None
        if path != "/api/refresh":
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        result = refresh_limits(manual=True)
        with _state_lock:
            limits = dict(_state["limits"])
            next_in = max(0, round(_state["next_limits"] - time.time()))
        payload = json.dumps(
            {
                "ok": bool(result.get("ok")),
                "cooldown": result.get("cooldown"),
                "error": result.get("error"),
                "limits": limits,
                "next_automatic_in": next_in,
            }
        ).encode()
        return self._send(200, payload, "application/json")

    def _start_stream(self):
        # No Content-Length, so the body is framed by the connection closing —
        # EventSource reads until EOF and reconnects on its own.
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

    def device_stream(self):
        """Every open session, sent whole on each change.

        The comment in between tells the device that the line is still up, so it can
        stop showing sessions soon after it goes down.
        """
        global _devices
        self._start_stream()
        with _requests_lock:
            _devices += 1
        sent = None
        beat = time.time()
        try:
            while True:
                sessions = json.dumps(device_sessions())
                if sessions != sent:
                    sent, beat = sessions, time.time()
                    self.wfile.write(f"data: {sessions}\n\n".encode())
                elif time.time() - beat > 5:
                    beat = time.time()
                    self.wfile.write(b": keep-alive\n\n")
                time.sleep(1)
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            with _requests_lock:
                _devices -= 1

    def stream(self):
        self._start_stream()
        sent = -1
        beat = time.time()
        try:
            while True:
                with _state_lock:
                    version = _state["published"]
                if version != sent:
                    sent = version
                    self.wfile.write(f"event: update\ndata: {version}\n\n".encode())
                    self.wfile.flush()
                elif time.time() - beat > 15:
                    beat = time.time()
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError):
            return


def main():
    threading.Thread(target=refresher, daemon=True).start()
    server = ThreadingHTTPServer((CONFIG["host"], int(CONFIG["port"])), Handler)
    server.daemon_threads = True
    print(f"claude-dashboard → http://{CONFIG['host']}:{CONFIG['port']}  (ctrl-c to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
