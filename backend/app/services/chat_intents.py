"""
Intent router ("skills") for the Storage AI chat.

WHY
    On the sandbox CPU the 3B model needs ~73 s just to read the 4k-token
    schema prompt cold, and its free-form SQL over that schema is often wrong
    (wrong table -> SQL error -> a second "fix it" LLM call -> past the 120 s
    ingress timeout). But it is quick and reliable at *picking* one of a few
    known question types. So the common questions are answered by vetted,
    parameterised queries (or the existing analytics code) with templated
    answers, and free-form Text-to-SQL stays only for the long tail.

HOW (route())
    1. Embed the question and compare it with every intent's example
       questions (nomic-embed-text, vectors computed once per process).
         best >= CHAT_INTENT_ACCEPT with a clear margin -> that intent, no LLM
         best >= CHAT_INTENT_CONSIDER                   -> CHAT_INTENT_LLM: "verify" asks the
              LLM yes/no whether the top candidate answers it, "choose" lets it pick among
              the top 3 or "other", "off" skips it (tiny prompt, JSON-schema output, ~2-3 s)
         otherwise                                      -> "other"
    2. Parameters (array, vendor, days, n, %) are extracted deterministically.
    3. answer() runs the vetted query, caches the result briefly and renders a
       templated answer. "other" -> the caller falls back to Text-to-SQL.

Every answer carries a `sql` label ("-- vetted query · intent=... · route=...")
so the UI and logs show which path answered. Measure with
backend/scripts/eval_chat_intents.py.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from app.core.config import get_settings

logger = logging.getLogger("usm.chat.intents")
settings = get_settings()
SCHEMA = settings.db_schema
_TIB = 1099511627776.0

VENDOR_NAMES = {"pure": "Pure", "netapp": "NetApp", "hitachi": "Hitachi", "hpe": "HPE",
                "dell": "Dell", "oracle": "Oracle", "nimble": "Nimble",
                "commvault": "Commvault", "veeam": "Veeam"}
# word-boundary aliases -> vendor code (codes as stored in USM.*.vendor)
_VENDOR_ALIASES = {
    "pure": ("pure", "purestorage", "flasharray", "flash array", "cbs"),
    "netapp": ("netapp", "ontap", "cvo", "cdot"),
    "hitachi": ("hitachi", "vsp", "hds"),
    "hpe": ("hpe", "3par", "primera", "alletra"),
    "dell": ("dell", "emc", "powermax", "vmax", "unity", "powerstore", "powerscale", "isilon"),
    "oracle": ("oracle zfs", "zfs", "oracle storage", "oracle array", "oracle arrays"),
}


# ── Parameters ────────────────────────────────────────────────────────────────

@dataclass
class Params:
    array: Optional[str] = None
    vendor: Optional[str] = None
    days: Optional[int] = None        # None = not stated; intents apply a default
    n: Optional[int] = None
    pct: Optional[float] = None
    text: str = ""                    # lower-cased question

    def key(self) -> tuple:
        return (self.array, self.vendor, self.days, self.n, self.pct)


_NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
              "seven": 7, "eight": 8, "nine": 9, "ten": 10, "twenty": 20}
_UNIT_DAYS = {"day": 1, "week": 7, "month": 30, "quarter": 90, "year": 365}

_names_cache: Dict[str, Any] = {"names": [], "expires": 0.0}


def _array_names() -> List[str]:
    if time.monotonic() > _names_cache["expires"]:
        try:
            from app.db.session import get_db_cursor
            with get_db_cursor() as cur:
                cur.execute(f"SELECT array_name FROM {SCHEMA}.metrics_current WITH (NOLOCK) "
                            f"UNION SELECT array_name FROM {SCHEMA}.managed_arrays WITH (NOLOCK)")
                names = [r[0] for r in cur.fetchall() if r and r[0]]
            _names_cache.update(names=names, expires=time.monotonic() + 600)
        except Exception as e:
            logger.warning("array name list unavailable: %s", type(e).__name__)
            _names_cache["expires"] = time.monotonic() + 60
    return _names_cache["names"]


def _word(term: str, text: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text) is not None


def extract_params(question: str, names: Optional[List[str]] = None) -> Params:
    q = (question or "").lower()
    p = Params(text=q)

    names = _array_names() if names is None else names
    hits = [n for n in names if len(n) >= 3 and _word(n.lower(), q)]
    if hits:
        p.array = max(hits, key=len)

    for code, aliases in _VENDOR_ALIASES.items():
        if any(_word(a, q) for a in aliases):
            p.vendor = code
            break

    m = re.search(r"(\d+)\s*(hour|day|week|month|quarter|year)s?", q)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        p.days = max(1, -(-n // 24)) if unit == "hour" else n * _UNIT_DAYS[unit]
    elif re.search(r"\b(today|yesterday|24 ?h)\b", q):
        p.days = 1
    elif re.search(r"\b(week|weekly)\b", q):
        p.days = 7
    elif re.search(r"\b(month|monthly)\b", q):
        p.days = 30
    elif re.search(r"\bquarter\b", q):
        p.days = 90
    elif re.search(r"\b(year|ytd|annual)\b", q):
        p.days = 365
    if p.days:
        p.days = min(max(p.days, 1), 365)

    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|percent|pct)", q)
    if m:
        p.pct = float(m.group(1))

    m = (re.search(r"\b(?:top|first|biggest|largest)\s+(\d+|" + "|".join(_NUM_WORDS) + r")\b", q)
         or re.search(r"\b(\d+|" + "|".join(_NUM_WORDS) + r")\s+(?:arrays|volumes|systems|boxes|hosts|alerts)\b", q))
    if m:
        v = m.group(1)
        p.n = min(max(int(v) if v.isdigit() else _NUM_WORDS[v], 1), 50)
    return p


# ── DB + formatting helpers ───────────────────────────────────────────────────

def _rows(sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    from app.db.session import get_db_cursor, rows_to_dicts
    with get_db_cursor() as cur:
        cur.execute(sql, params)
        return rows_to_dicts(cur, cur.fetchall())


def _vname(code: Optional[str]) -> str:
    return VENDOR_NAMES.get((code or "").lower(), code or "unknown")


def _tb(b) -> str:
    return f"{(float(b or 0) / _TIB):,.2f} TB"


def _scope(p: Params) -> str:
    return f" {_vname(p.vendor)}" if p.vendor else ""


def _active_join() -> str:
    return (f"LEFT JOIN {SCHEMA}.managed_arrays ma WITH (NOLOCK) ON ma.array_name = mc.array_name "
            f"WHERE ISNULL(ma.enabled, 1) = 1")


@dataclass
class Result:
    answer: str
    rows: int = 0


class NeedsArray(Exception):
    """The intent needs an array name the question didn't contain."""


# ── Handlers ──────────────────────────────────────────────────────────────────

def _growth(p: Params, shrink: bool = False) -> Result:
    from app.api.v1.analytics import _fetch_top_growers
    days, n = p.days or 30, p.n or 5
    rows = _fetch_top_growers(days, 5000)
    if p.vendor:
        rows = [r for r in rows if r["vendor"] == p.vendor]
    rows = [r for r in rows if (r["delta_tb"] < 0 if shrink else r["delta_tb"] > 0)]
    rows.sort(key=lambda r: r["delta_tb"], reverse=not shrink)
    word = "shrinking" if shrink else "growing"
    if not rows:
        return Result(f"No{_scope(p)} array was {word} over the last {days} days.")
    lines = [f"Fastest-{word}{_scope(p)} arrays over the last {days} days (used capacity):"]
    for i, r in enumerate(rows[:n], 1):
        pct = f", {r['delta_pct']:+.1f}%" if r.get("delta_pct") is not None else ""
        util = f", now {r['utilization_pct']:.1f}% full" if r.get("utilization_pct") is not None else ""
        lines.append(f"{i}. {r['array_name']} ({_vname(r['vendor'])}): {r['delta_tb']:+,.2f} TB{pct}{util}")
    return Result("\n".join(lines), len(rows))


def _volume_growth(p: Params) -> Result:
    if not p.array:
        raise NeedsArray()
    from app.api.v1.analytics import _fetch_top_volume_growers
    days, n = p.days or 7, p.n or 5
    rows = [r for r in _fetch_top_volume_growers(days, 5000, p.array) if r["delta_tb"] > 0]
    rows.sort(key=lambda r: r["delta_tb"], reverse=True)
    if not rows:
        return Result(f"No volume on {p.array} grew over the last {days} days.")
    lines = [f"Fastest-growing volumes on {p.array} over the last {days} days:"]
    for i, r in enumerate(rows[:n], 1):
        pct = f", {r['delta_pct']:+.1f}%" if r.get("delta_pct") is not None else ""
        lines.append(f"{i}. {r['volume_name']}: {r['delta_tb'] * 1024:+,.1f} GB{pct} "
                     f"(now {r['current_used_tb']:,.2f} TB used)")
    return Result("\n".join(lines), len(rows))


def _fullest(p: Params) -> Result:
    n = p.n or (50 if p.pct is not None else 5)
    where, args = [], []
    if p.vendor:
        where.append("mc.vendor = ?"); args.append(p.vendor)
    if p.pct is not None:
        where.append("mc.capacity_used_pct >= ?"); args.append(p.pct)
    extra = "".join(f" AND {w}" for w in where)
    rows = _rows(f"""SELECT TOP {int(n)} mc.array_name, mc.vendor, mc.capacity_used_pct,
                            mc.capacity_used, mc.capacity_total
                     FROM {SCHEMA}.metrics_current mc WITH (NOLOCK) {_active_join()}
                       AND mc.capacity_used_pct IS NOT NULL{extra}
                     ORDER BY mc.capacity_used_pct DESC""", tuple(args))
    if not rows:
        cond = f" at or above {p.pct:g}% full" if p.pct is not None else ""
        return Result(f"No{_scope(p)} arrays{cond}.")
    head = (f"{len(rows)}{_scope(p)} array{'s' if len(rows) != 1 else ''} at or above {p.pct:g}% full:"
            if p.pct is not None else f"Fullest{_scope(p)} arrays:")
    lines = [head] + [f"{i}. {r['array_name']} ({_vname(r['vendor'])}): {r['capacity_used_pct']:.1f}% "
                      f"({_tb(r['capacity_used'])} of {_tb(r['capacity_total'])})"
                      for i, r in enumerate(rows[:max(n, 5)], 1)]
    return Result("\n".join(lines), len(rows))


def _most_free(p: Params) -> Result:
    n = p.n or 5
    args = (p.vendor,) if p.vendor else ()
    rows = _rows(f"""SELECT TOP {int(n)} mc.array_name, mc.vendor, mc.capacity_used_pct,
                            mc.capacity_total - mc.capacity_used AS free_bytes, mc.capacity_total
                     FROM {SCHEMA}.metrics_current mc WITH (NOLOCK) {_active_join()}
                       AND mc.capacity_total > 0{' AND mc.vendor = ?' if p.vendor else ''}
                     ORDER BY mc.capacity_total - mc.capacity_used DESC""", args)
    if not rows:
        return Result("No capacity data found.")
    lines = [f"{_vname(p.vendor) + ' arrays' if p.vendor else 'Arrays'} with the most free capacity:"]
    lines += [f"{i}. {r['array_name']} ({_vname(r['vendor'])}): {_tb(r['free_bytes'])} free "
              f"of {_tb(r['capacity_total'])} ({r['capacity_used_pct']:.1f}% used)"
              for i, r in enumerate(rows, 1)]
    return Result("\n".join(lines), len(rows))


def _latency(p: Params) -> Result:
    n = p.n or 5
    col, kind = (("write_latency_us", "write") if "write" in p.text and "read" not in p.text
                 else ("read_latency_us", "read"))
    args = (p.vendor,) if p.vendor else ()
    rows = _rows(f"""SELECT TOP {int(n)} mc.array_name, mc.vendor, mc.{col} AS lat
                     FROM {SCHEMA}.metrics_current mc WITH (NOLOCK) {_active_join()}
                       AND mc.{col} IS NOT NULL{' AND mc.vendor = ?' if p.vendor else ''}
                     ORDER BY mc.{col} DESC""", args)
    if not rows:
        return Result(f"No {kind}-latency data found.")
    lines = [f"Highest current {kind} latency{_scope(p)} (slowest first):"]
    lines += [f"{i}. {r['array_name']} ({_vname(r['vendor'])}): {float(r['lat']) / 1000:,.2f} ms"
              for i, r in enumerate(rows, 1)]
    return Result("\n".join(lines), len(rows))


def _busiest(p: Params) -> Result:
    n = p.n or 5
    args = (p.vendor,) if p.vendor else ()
    rows = _rows(f"""SELECT TOP {int(n)} mc.array_name, mc.vendor, mc.read_iops, mc.write_iops,
                            ISNULL(mc.read_iops, 0) + ISNULL(mc.write_iops, 0) AS iops
                     FROM {SCHEMA}.metrics_current mc WITH (NOLOCK) {_active_join()}
                       {' AND mc.vendor = ?' if p.vendor else ''}
                     ORDER BY ISNULL(mc.read_iops, 0) + ISNULL(mc.write_iops, 0) DESC""", args)
    if not rows:
        return Result("No IOPS data found.")
    lines = [f"Busiest{_scope(p)} arrays right now (total IOPS):"]
    lines += [f"{i}. {r['array_name']} ({_vname(r['vendor'])}): {int(r['iops'] or 0):,} IOPS "
              f"({int(r['read_iops'] or 0):,} read / {int(r['write_iops'] or 0):,} write)"
              for i, r in enumerate(rows, 1)]
    return Result("\n".join(lines), len(rows))


def _capacity_rows(vendor: Optional[str] = None) -> List[Dict[str, Any]]:
    """Per-array usable / used with the end-of-life rule applied (services/
    array_lifecycle): an EOL array adds only its used capacity, like the Dashboard."""
    from app.services import array_lifecycle, fleet_scope
    scope = fleet_scope.load_scope()
    args = (vendor,) if vendor else ()
    rows = _rows(f"""SELECT mc.array_name, mc.vendor, CAST(mc.capacity_total AS FLOAT) AS total,
                            CAST(mc.capacity_used AS FLOAT) AS used
                     FROM {SCHEMA}.metrics_current mc WITH (NOLOCK) {_active_join()}
                       AND mc.capacity_total > 0{' AND mc.vendor = ?' if vendor else ''}""", args)
    for r in rows:
        r["eol"] = scope.eol(r["array_name"])
        r["vendor_total"] = float(r["total"] or 0)
        r["used"] = float(r["used"] or 0)
        r["total"] = array_lifecycle.counted_usable(r["vendor_total"], r["used"], r["eol"])
    return rows


def _eol_note(rows: List[Dict[str, Any]]) -> str:
    eol = [r for r in rows if r["eol"]]
    if not eol:
        return ""
    left_out = sum(r["vendor_total"] - r["total"] for r in eol)
    return (f" {len(eol)} end-of-life array{'s' if len(eol) != 1 else ''} count only their used capacity, "
            f"so {_tb(left_out)} of their free space is left out.")


def _fleet_capacity(p: Params) -> Result:
    rows = _capacity_rows(p.vendor)
    if not rows:
        return Result(f"No{_scope(p)} capacity data found.")
    total, used = sum(r["total"] for r in rows), sum(r["used"] for r in rows)
    pct = used / total * 100 if total else 0
    return Result(f"Across {len(rows)}{_scope(p)} arrays reporting capacity, {_tb(used)} of {_tb(total)} "
                  f"is used ({pct:.1f}%), leaving {_tb(total - used)} free.{_eol_note(rows)}", len(rows))


def _capacity_by_vendor(p: Params) -> Result:
    rows = _capacity_rows()
    if not rows:
        return Result("No capacity data found.")
    by: Dict[str, Dict[str, float]] = {}
    for r in rows:
        b = by.setdefault(r["vendor"], {"arrays": 0, "total": 0.0, "used": 0.0})
        b["arrays"] += 1
        b["total"] += r["total"]
        b["used"] += r["used"]
    grand = sum(b["total"] for b in by.values())
    lines = ["Capacity by vendor (used of total, share of fleet capacity):"]
    for vendor, b in sorted(by.items(), key=lambda kv: -kv[1]["total"]):
        total, used = b["total"], b["used"]
        lines.append(f"• {_vname(vendor)}: {_tb(used)} of {_tb(total)} ({used / total * 100 if total else 0:.1f}% used) "
                     f"across {b['arrays']} arrays, {total / grand * 100 if grand else 0:.1f}% of capacity")
    note = _eol_note(rows)
    if note:
        lines.append(note.strip())
    return Result("\n".join(lines), len(by))


def _peak_iops(p: Params) -> Result:
    days, n = min(p.days or 1, 90), p.n or 5
    where, args = ["collected_at >= DATEADD(DAY, -?, GETDATE())"], [days]
    if p.array:
        where.append("array_name = ?"); args.append(p.array)
    if p.vendor:
        where.append("vendor = ?"); args.append(p.vendor)
    rows = _rows(f"""SELECT TOP {int(n)} array_name, vendor,
                            MAX(ISNULL(read_iops, 0) + ISNULL(write_iops, 0)) AS peak,
                            AVG(ISNULL(read_iops, 0) + ISNULL(write_iops, 0)) AS avg_iops
                     FROM {SCHEMA}.metrics_history WITH (NOLOCK) WHERE {' AND '.join(where)}
                     GROUP BY array_name, vendor
                     ORDER BY MAX(ISNULL(read_iops, 0) + ISNULL(write_iops, 0)) DESC""", tuple(args))
    span = "24 hours" if days == 1 else f"{days} days"
    rows = [r for r in rows if (r["peak"] or 0) > 0]
    if not rows:
        return Result(f"No IOPS samples{' for ' + p.array if p.array else _scope(p)} in the last {span}"
                      f"{' (this platform may not report performance)' if p.array else ''}.")
    if p.array:
        r = rows[0]
        return Result(f"{p.array} peaked at {int(r['peak']):,} IOPS in the last {span} "
                      f"(average {int(r['avg_iops'] or 0):,}).", 1)
    lines = [f"Highest peak IOPS{_scope(p)} in the last {span}:"]
    lines += [f"{i}. {r['array_name']} ({_vname(r['vendor'])}): peak {int(r['peak']):,} IOPS, "
              f"average {int(r['avg_iops'] or 0):,}" for i, r in enumerate(rows, 1)]
    return Result("\n".join(lines), len(rows))


def _uptime(p: Params) -> Result:
    n = p.n or 10
    where, args = "", ()
    if p.array:
        where, args = " AND mc.array_name = ?", (p.array,)
    elif p.vendor:
        where, args = " AND mc.vendor = ?", (p.vendor,)
    rows = _rows(f"""SELECT mc.array_name, mc.vendor, mc.uptime_seconds, mc.last_reboot
                     FROM {SCHEMA}.metrics_current mc WITH (NOLOCK) {_active_join()}{where}
                     ORDER BY CASE WHEN mc.uptime_seconds > 0 THEN 0 ELSE 1 END, mc.uptime_seconds""", args)
    have = [r for r in rows if (r["uptime_seconds"] or 0) > 0]
    if not have:
        return Result(f"No uptime is reported{' for ' + p.array if p.array else _scope(p)} — today only Pure "
                      f"and NetApp collectors report uptime.")

    def fmt(s):
        d, rem = divmod(int(s), 86400)
        return f"{d}d {rem // 3600}h"

    if p.array:
        r = have[0]
        reboot = f", last reboot {r['last_reboot']}" if r.get("last_reboot") else ""
        return Result(f"{p.array} has been up {fmt(r['uptime_seconds'])}{reboot}.", 1)
    lines = [f"Uptime for {len(have)} of {len(rows)}{_scope(p)} arrays (only Pure and NetApp report it). "
             f"Most recently restarted first:"]
    lines += [f"• {r['array_name']} ({_vname(r['vendor'])}): up {fmt(r['uptime_seconds'])}"
              f"{', last reboot ' + str(r['last_reboot'])[:16] if r.get('last_reboot') else ''}" for r in have[:n]]
    if len(have) > n:
        longest = have[-1]
        lines.append(f"…longest running: {longest['array_name']} at {fmt(longest['uptime_seconds'])}.")
    return Result("\n".join(lines), len(have))


def _eosl(p: Params) -> Result:
    upcoming = bool(re.search(r"\b(next|upcoming|coming|soon|will|this year|going|due|approaching)\b", p.text))
    args: list = []
    vend = ""
    if p.vendor:
        vend, args = " AND vendor = ?", [p.vendor]
    if upcoming:
        days = p.days or 365
        cond = "eosl_date >= CAST(GETDATE() AS DATE) AND eosl_date < DATEADD(DAY, ?, CAST(GETDATE() AS DATE))"
        args = [days] + args
    else:
        cond = "eosl_date < CAST(GETDATE() AS DATE)"
    rows = _rows(f"""SELECT array_name, vendor, model, site, eosl_date
                     FROM {SCHEMA}.managed_arrays WITH (NOLOCK)
                     WHERE disposition = 'Current' AND {cond}{vend}
                     ORDER BY eosl_date""", tuple(args))
    what = f"reach end of service life in the next {p.days or 365} days" if upcoming else "are past end of service life"
    if not rows:
        return Result(f"No active{_scope(p)} arrays {what}.")
    n = p.n or 15
    lines = [f"{len(rows)} active{_scope(p)} array{'s' if len(rows) != 1 else ''} {what}:"]
    lines += [f"• {r['array_name']} ({_vname(r['vendor'])}{', ' + r['model'] if r.get('model') else ''}"
              f"{', ' + r['site'] if r.get('site') else ''}): EOSL {r['eosl_date']}" for r in rows[:n]]
    if len(rows) > n:
        lines.append(f"…and {len(rows) - n} more.")
    return Result("\n".join(lines), len(rows))


def _open_alerts(p: Params) -> Result:
    # Count open problems the way the Dashboard and Alerts page do: one per array +
    # event + component (repeat firings collapsed), leaving out disabled arrays and
    # duplicate identities of one cluster.
    from app.services import fleet_scope
    inner, inner_args = [], []
    if p.array:
        inner.append("m0.array_name = ?"); inner_args.append(p.array)
    if p.vendor:
        inner.append("m0.vendor = ?"); inner_args.append(p.vendor)
    if not p.array:
        excluded = sorted({n.lower() for n in fleet_scope.load_scope().excluded if n})
        if excluded:
            inner.append(f"LOWER(m0.array_name) NOT IN ({', '.join('?' * len(excluded))})")
            inner_args.extend(excluded)
    outer, outer_args = "", []
    for sev in ("critical", "warning", "info"):
        if _word(sev, p.text):
            outer, outer_args = " WHERE a.severity = ?", [sev]
            break
    counts = _rows(f"SELECT a.severity AS severity, COUNT(*) AS n "
                   f"FROM {fleet_scope.open_alert_groups_sql(' AND '.join(inner))} a{outer} "
                   f"GROUP BY a.severity ORDER BY COUNT(*) DESC", tuple(inner_args + outer_args))
    total = sum(int(c["n"]) for c in counts)
    where_txt = f" on {p.array}" if p.array else _scope(p)
    if not total:
        return Result(f"No open alerts{where_txt}.")
    n = p.n or 8
    top = _rows(f"SELECT TOP {int(n)} a.severity AS severity, a.event AS event, COUNT(*) AS n, "
                f"COUNT(DISTINCT a.array_name) AS arrays, MAX(a.opened) AS latest "
                f"FROM {fleet_scope.open_alert_groups_sql(' AND '.join(inner))} a{outer} "
                f"GROUP BY a.severity, a.event ORDER BY COUNT(*) DESC", tuple(inner_args + outer_args))
    by = ", ".join(f"{c['n']:,} {c['severity']}" for c in counts)
    lines = [f"{total:,} open alert{'s' if total != 1 else ''}{where_txt} ({by}). Most frequent:"]
    lines += [f"• [{r['severity']}] {r['event']}: {r['n']:,} open on {r['arrays']} array"
              f"{'s' if r['arrays'] != 1 else ''} (latest {str(r['latest'])[:16]})" for r in top]
    return Result("\n".join(lines), total)


def _unhealthy(p: Params) -> Result:
    args = (p.vendor,) if p.vendor else ()
    rows = _rows(f"""SELECT mc.array_name, mc.vendor, mc.array_status, mc.health_detail
                     FROM {SCHEMA}.metrics_current mc WITH (NOLOCK) {_active_join()}
                       AND LOWER(mc.array_status) IN ('warning', 'critical'){' AND mc.vendor = ?' if p.vendor else ''}
                     ORDER BY CASE LOWER(mc.array_status) WHEN 'critical' THEN 0 ELSE 1 END, mc.array_name""", args)
    if not rows:
        return Result(f"All{_scope(p)} reporting arrays are healthy (no warning or critical status).")
    crit = sum(1 for r in rows if (r["array_status"] or "").lower() == "critical")
    lines = [f"{len(rows)}{_scope(p)} array{'s' if len(rows) != 1 else ''} need attention "
             f"({crit} critical, {len(rows) - crit} warning):"]
    n = p.n or 15
    lines += [f"• {r['array_name']} ({_vname(r['vendor'])}): {r['array_status']}"
              f"{' — ' + r['health_detail'] if r.get('health_detail') else ''}" for r in rows[:n]]
    if len(rows) > n:
        lines.append(f"…and {len(rows) - n} more.")
    return Result("\n".join(lines), len(rows))


def _hosts_on_array(p: Params) -> Result:
    if not p.array:
        raise NeedsArray()
    rows = _rows(f"SELECT host_name, host_group FROM {SCHEMA}.hosts_cache WITH (NOLOCK) "
                 f"WHERE array_name = ? ORDER BY host_name", (p.array,))
    if not rows:
        return Result(f"No hosts are recorded on {p.array}.")
    n = p.n or 25
    shown = ", ".join(r["host_name"] for r in rows[:n])
    more = f", …and {len(rows) - n} more" if len(rows) > n else ""
    return Result(f"{p.array} has {len(rows)} host{'s' if len(rows) != 1 else ''}: {shown}{more}.", len(rows))


_ENV_WORDS = (("PRODUCTION", r"prod|production"), ("TEST", r"test|testing|qa|uat"),
              ("DEVELOPMENT", r"dev|development"), ("DECOM-SOAK", r"decom|decommission(?:ed|ing)?|soak"))
_env_counts_cache: Dict[tuple, Tuple[float, dict]] = {}


def _env_label(env: Optional[str]) -> str:
    return (env or "(no environment)").replace("_", " ").title()


def _env_counts(array: Optional[str], vendor: Optional[str]) -> dict:
    """CMDB servers with storage on ORBITS arrays, counted once each by CMDB environment."""
    hit = _env_counts_cache.get((array, vendor))
    if hit and time.monotonic() - hit[0] < 600:
        return hit[1]
    from app.services import cmdb
    where, args = [], []
    if array:
        where.append("array_name = ?"); args.append(array)
    if vendor:
        where.append("vendor = ?"); args.append(vendor)
    rows = _rows(f"SELECT host_name FROM {SCHEMA}.hosts_cache WITH (NOLOCK)"
                 f"{' WHERE ' + ' AND '.join(where) if where else ''}", tuple(args))
    profiles = cmdb.profiles({k for r in rows for k in cmdb.host_keys(r["host_name"])})
    servers: Dict[str, dict] = {}
    unmatched = 0
    for r in rows:
        pr = cmdb.profile_for(r["host_name"], profiles)
        if pr:
            servers[pr["cmdb_name"]] = pr
        else:
            unmatched += 1
    envs: Dict[str, List[int]] = {}   # env -> [servers, of which hypervisors]
    for name, pr in servers.items():
        e = envs.setdefault(pr.get("environment") or "", [0, 0])
        e[0] += 1
        e[1] += 1 if cmdb.is_hypervisor(name, pr) else 0
    out = {"servers": len(servers), "host_entries": len(rows), "unmatched": unmatched, "envs": envs}
    _env_counts_cache[(array, vendor)] = (time.monotonic(), out)
    return out


def _hosts_by_environment(p: Params) -> Result:
    from app.db.session import is_postgres
    if not is_postgres():
        return Result("Host environments come from the CMDB, which this ORBITS instance can't read.")
    c = _env_counts(p.array, p.vendor)
    where = f" on {p.array}" if p.array else f" on{_scope(p)} arrays" if p.vendor else " in the fleet"
    if not c["host_entries"]:
        return Result(f"No hosts are recorded{where}.")
    if not c["servers"]:
        return Result(f"None of the {c['host_entries']:,} host entries{where} match a CMDB server, "
                      f"so their environment is unknown.")
    envs = sorted(c["envs"].items(), key=lambda kv: -kv[1][0])

    def part(env: str, n: List[int]) -> str:
        hyp = f" ({n[1]:,} of them ESX / VMware hypervisors)" if n[1] else ""
        return f"{_env_label(env)} {n[0]:,}{hyp}"

    found = [(m.start(), env) for env, pat in _ENV_WORDS
             for m in [re.search(rf"\b(?:{pat})\b", p.text)] if m]
    asked = [env for _, env in sorted(found)]          # in the order the question names them
    lines = []
    if len(asked) >= 2:
        lines.append(" vs ".join(f"{_env_label(e)}: {c['envs'].get(e, [0])[0]:,}" for e in asked)
                     + " servers, by CMDB environment.")
    elif len(asked) == 1:
        lines.append(f"{_env_label(asked[0])}: {c['envs'].get(asked[0], [0])[0]:,} servers, by CMDB environment.")
    lines.append(f"The {c['servers']:,} CMDB servers with storage{where}, by environment: "
                 + ", ".join(part(e, n) for e, n in envs) + ".")
    if c["unmatched"]:
        lines.append(f"Another {c['unmatched']:,} of the {c['host_entries']:,} host entries have no CMDB match, "
                     f"so their environment is unknown.")
    lines.append("Each server counts once even if it has storage on several arrays.")
    return Result("\n".join(lines), len(envs))


def _volumes_on_array(p: Params) -> Result:
    if not p.array:
        raise NeedsArray()
    rows = _rows(f"SELECT volume_name, size, used FROM {SCHEMA}.volumes_cache WITH (NOLOCK) "
                 f"WHERE array_name = ? ORDER BY used DESC", (p.array,))
    if not rows:
        return Result(f"No volumes are recorded on {p.array}.")
    n = p.n or 5
    total_used = sum(float(r["used"] or 0) for r in rows)
    lines = [f"{p.array} has {len(rows)} volume{'s' if len(rows) != 1 else ''} using {_tb(total_used)} in total. "
             f"Largest by space used:"]
    lines += [f"{i}. {r['volume_name']}: {_tb(r['used'])} used of {_tb(r['size'])} provisioned"
              for i, r in enumerate(rows[:n], 1)]
    return Result("\n".join(lines), len(rows))


def _data_reduction(p: Params) -> Result:
    if p.array:
        rows = _rows(f"SELECT array_name, vendor, data_reduction, total_reduction FROM {SCHEMA}.metrics_current "
                     f"WITH (NOLOCK) WHERE array_name = ?", (p.array,))
        if not rows or rows[0].get("data_reduction") is None:
            return Result(f"No data-reduction figure is reported for {p.array}.")
        r = rows[0]
        tot = f"; total reduction incl. thin/snapshots {r['total_reduction']:.1f}:1" if r.get("total_reduction") else ""
        return Result(f"{p.array} ({_vname(r['vendor'])}) data reduction is {r['data_reduction']:.1f}:1{tot}.", 1)
    args = (p.vendor,) if p.vendor else ()
    rows = _rows(f"""SELECT mc.vendor, COUNT(*) AS arrays, AVG(mc.data_reduction) AS avg_dr,
                            MAX(mc.data_reduction) AS max_dr
                     FROM {SCHEMA}.metrics_current mc WITH (NOLOCK) {_active_join()}
                       AND mc.data_reduction > 0{' AND mc.vendor = ?' if p.vendor else ''}
                     GROUP BY mc.vendor ORDER BY AVG(mc.data_reduction) DESC""", args)
    if not rows:
        return Result("No data-reduction figures are reported.")
    lines = ["Average data reduction (dedup + compression) by vendor:"]
    lines += [f"• {_vname(r['vendor'])}: {r['avg_dr']:.1f}:1 across {r['arrays']} arrays (best {r['max_dr']:.1f}:1)"
              for r in rows]
    return Result("\n".join(lines), len(rows))


def _array_count(p: Params) -> Result:
    args = (p.vendor,) if p.vendor else ()
    rows = _rows(f"SELECT vendor, COUNT(*) AS n FROM {SCHEMA}.managed_arrays WITH (NOLOCK) "
                 f"WHERE disposition = 'Current'{' AND vendor = ?' if p.vendor else ''} "
                 f"GROUP BY vendor ORDER BY COUNT(*) DESC", args)
    total = sum(int(r["n"]) for r in rows)
    if p.vendor:
        return Result(f"We have {total} active {_vname(p.vendor)} array{'s' if total != 1 else ''}.", total)
    by = ", ".join(f"{_vname(r['vendor'])} {r['n']}" for r in rows)
    return Result(f"We have {total} active systems in the inventory: {by}.", total)


def _by_site(p: Params) -> Result:
    args = (p.vendor,) if p.vendor else ()
    rows = _rows(f"SELECT ISNULL(NULLIF(site, ''), '(no site)') AS site, COUNT(*) AS n "
                 f"FROM {SCHEMA}.managed_arrays WITH (NOLOCK) WHERE disposition = 'Current'"
                 f"{' AND vendor = ?' if p.vendor else ''} "
                 f"GROUP BY ISNULL(NULLIF(site, ''), '(no site)') ORDER BY COUNT(*) DESC, 1", args)
    if not rows:
        return Result("No site information found.")
    n = p.n or 10
    lines = [f"Active{_scope(p)} arrays by site ({len(rows)} sites):"]
    lines += [f"• {r['site']}: {r['n']}" for r in rows[:n]]
    if len(rows) > n:
        lines.append(f"…and {len(rows) - n} more sites.")
    return Result("\n".join(lines), len(rows))


def _array_summary(p: Params) -> Result:
    if not p.array:
        raise NeedsArray()
    m = _rows(f"SELECT TOP 1 * FROM {SCHEMA}.metrics_current WITH (NOLOCK) WHERE array_name = ?", (p.array,))
    a = _rows(f"SELECT TOP 1 vendor, model, site, disposition, eosl_date, monitoring_status "
              f"FROM {SCHEMA}.managed_arrays WITH (NOLOCK) WHERE array_name = ?", (p.array,))
    if not m and not a:
        return Result(f"I have no data for {p.array}.")
    m0, a0 = (m[0] if m else {}), (a[0] if a else {})
    bits = [f"{p.array} ({_vname(a0.get('vendor') or m0.get('vendor'))}"
            f"{', ' + a0['model'] if a0.get('model') else ''}{', ' + a0['site'] if a0.get('site') else ''})"]
    if m0.get("capacity_used_pct") is not None:
        bits.append(f"is {m0['capacity_used_pct']:.1f}% full ({_tb(m0.get('capacity_used'))} of "
                    f"{_tb(m0.get('capacity_total'))})")
    if m0.get("array_status"):
        bits.append(f"health {m0['array_status']}{' (' + m0['health_detail'] + ')' if m0.get('health_detail') else ''}")
    iops = (m0.get("read_iops") or 0) + (m0.get("write_iops") or 0)
    if m0.get("read_latency_us") or iops:  # some vendors don't report performance
        bits.append(f"read latency {float(m0.get('read_latency_us') or 0) / 1000:.2f} ms, {int(iops):,} IOPS")
    if m0.get("data_reduction"):
        bits.append(f"data reduction {m0['data_reduction']:.1f}:1")
    if a0.get("eosl_date"):
        bits.append(f"EOSL {a0['eosl_date']}")
    return Result(bits[0] + ": " + "; ".join(bits[1:]) + "." if len(bits) > 1 else bits[0] + ".", 1)


# ── Registry ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Intent:
    name: str
    description: str                  # shown to the LLM chooser
    examples: Tuple[str, ...]         # embedded for nearest-neighbour routing
    handler: Callable[[Params], Result] = field(compare=False)
    ttl: int = 120                    # result-cache seconds
    array_hint: str = ""              # clarification when NeedsArray


INTENTS: List[Intent] = [
    Intent("top_growth", "Arrays whose used capacity grew the most over a period (fastest growing).",
           ("which array is growing the most", "fastest growing arrays", "top 5 arrays by capacity growth this month",
            "which arrays grew the most in the last 30 days", "where is storage consumption increasing fastest",
            "biggest capacity growth by array this quarter", "which pure arrays are growing fastest"),
           _growth, ttl=900),
    Intent("top_shrink", "Arrays whose used capacity dropped the most over a period (shrinking / freed space).",
           ("which arrays are shrinking", "which array freed up the most space this month",
            "biggest decrease in used capacity", "which arrays lost the most data in the last 30 days"),
           lambda p: _growth(p, shrink=True), ttl=900),
    Intent("volume_growth", "Volumes on one array that grew the most over a period.",
           ("which volumes grew the most on 2bja", "fastest growing volumes on array 09rw this week",
            "what volume is growing on usodcpure07", "top growing luns on this array last 7 days"),
           _volume_growth, ttl=900, array_hint="which volumes grew most on 2bja this week"),
    Intent("fullest", "Arrays with the highest percent of capacity used, or above a given % full.",
           ("which arrays are the fullest", "most utilized arrays", "arrays over 90% full",
            "which arrays are above 80 percent utilization", "top 10 arrays by capacity used percent",
            "which arrays are almost full", "which netapp arrays are over 85% used"),
           _fullest),
    Intent("most_free", "Arrays with the most free / available capacity left.",
           ("which arrays have the most free space", "where do we have the most available capacity",
            "arrays with the most headroom", "which array has the most unused capacity"),
           _most_free),
    Intent("latency", "Arrays with the highest current read or write latency (slowest).",
           ("which arrays have the highest latency", "slowest arrays right now", "top read latency by array",
            "which arrays have the worst write latency", "show arrays with high response time"),
           _latency, ttl=60),
    Intent("busiest", "Arrays with the most current IOPS (busiest / highest load).",
           ("which arrays are the busiest", "highest iops arrays right now", "top arrays by io load",
            "which arrays are doing the most operations"),
           _busiest, ttl=60),
    Intent("fleet_capacity", "Total capacity used / free across all arrays (or a vendor), as TB and percent.",
           ("how much total storage capacity is being utilized", "what is our total capacity and how much is used",
            "fleet wide used capacity", "how much free space do we have overall", "total tb used across all arrays"),
           _fleet_capacity, ttl=300),
    Intent("capacity_by_vendor", "Used and total capacity broken down by vendor.",
           ("show me capacity breakdown by vendor", "capacity per vendor", "how much storage does each vendor have",
            "used vs total capacity by platform"),
           _capacity_by_vendor, ttl=300),
    Intent("peak_iops", "Highest (peak) IOPS over a recent period, fleet-wide or for one array.",
           ("which array had the highest iops in the last 24 hours", "peak iops this week",
            "peak iops on array 09rw last week", "highest io load in the last 7 days",
            "max iops by array over the past month"),
           _peak_iops, ttl=300),
    Intent("uptime", "How long arrays have been up since their last reboot (uptime), fleet-wide or one array.",
           ("show me uptime for all arrays", "which arrays rebooted recently", "how long has 2bja been up",
            "when was the last reboot of the arrays", "array uptime"),
           _uptime, ttl=300),
    Intent("eosl", "Active arrays past, or coming up on, end of service life (EOSL / out of support).",
           ("which arrays are past eosl", "arrays out of support", "what goes end of life this year",
            "which arrays reach eosl in the next 6 months", "list arrays past end of service life",
            "which pure arrays are end of support"),
           _eosl, ttl=3600),
    Intent("open_alerts", "Open (unresolved, unsuppressed) alerts, optionally for one array or severity.",
           ("show open alerts", "any active critical alerts", "what alerts are open on 2bja",
            "how many unresolved alerts do we have", "list current warnings", "open alerts for netapp"),
           _open_alerts, ttl=60),
    Intent("unhealthy", "Arrays whose hardware health is warning or critical, with the reason.",
           ("which arrays are unhealthy", "which arrays have a critical status", "show arrays in warning state",
            "any arrays with failed drives or controllers", "what arrays have health problems"),
           _unhealthy, ttl=60),
    Intent("hosts_on_array", "Hosts (initiators) connected to one named array.",
           ("what hosts are on 2bja", "list hosts connected to array 09rw", "how many hosts does usodcpure07 have",
            "which servers are attached to this array"),
           _hosts_on_array, array_hint="what hosts are on 2bja"),
    Intent("hosts_by_environment",
           "How many hosts / servers are production, test, development or decom, by CMDB environment.",
           ("how many production hosts do we have", "how many test servers vs production servers",
            "hosts by environment", "count of dev and test hosts in the fleet",
            "how many non-production servers use our storage", "break down hosts by prod test dev",
            "what environments are the hosts on 2bja", "how many hosts are in decom soak"),
           _hosts_by_environment, ttl=0),
    Intent("volumes_on_array", "Volumes on one named array, largest first.",
           ("what volumes are on 2bja", "largest volumes on array 09rw", "how many volumes does usodcpure07 have",
            "list luns on this array"),
           _volumes_on_array, array_hint="what volumes are on 2bja"),
    Intent("data_reduction", "Data-reduction (dedup + compression) ratio by vendor or for one array.",
           ("what is our data reduction ratio", "average dedup ratio by vendor", "data reduction on 2bja",
            "how good is compression across the fleet"),
           _data_reduction, ttl=600),
    Intent("array_count", "How many active arrays we have, overall or for a vendor.",
           ("how many arrays do we have", "how many pure storage arrays do we have", "count of netapp arrays",
            "total number of storage arrays by vendor"),
           _array_count, ttl=3600),
    Intent("by_site", "How many active arrays are at each site / datacenter.",
           ("how many arrays per site", "arrays by datacenter", "which site has the most arrays",
            "where are our arrays located"),
           _by_site, ttl=3600),
    Intent("array_summary", "Overview of one named array: fullness, health, latency, IOPS, model, site, EOSL.",
           ("tell me about 2bja", "how full is 09rw", "status of array usodcpure07", "give me a summary of 2bja",
            "what is the utilization of array 09rw"),
           _array_summary, array_hint="tell me about 2bja"),
]
_BY_NAME = {i.name: i for i in INTENTS}
INTENT_NAMES = frozenset(_BY_NAME)
_CURRENT_ONLY = frozenset({"busiest", "latency", "fullest", "most_free", "unhealthy",
                           "data_reduction", "array_summary"})


# ── Routing ───────────────────────────────────────────────────────────────────

_EX_KEY = hashlib.sha1("|".join(f"{i.name}:{'/'.join(i.examples)}" for i in INTENTS).encode()).hexdigest()
_ex_vecs: Dict[str, Any] = {"key": None, "vecs": None, "owners": None}
_embed_state = {"down_until": 0.0}


# A learned negative example this close to the question blocks that intent.
_NEG_BLOCK = 0.92
_vec_cache: Dict[Tuple[str, str], List[float]] = {}   # (model, text) -> vector, learned examples


def _vectors(texts: List[str]) -> List[List[float]]:
    from app.services.embeddings import embed
    model = settings.ollama_embed_model
    missing = [t for t in dict.fromkeys(texts) if (model, t) not in _vec_cache]
    if missing:
        for t, v in zip(missing, embed(missing)):
            _vec_cache[(model, t)] = v
    return [_vec_cache[(model, t)] for t in texts]


def _learned() -> List[Dict[str, Any]]:
    try:
        from app.services.chat_feedback import learned_examples
        return [r for r in learned_examples() if r["intent"] in _BY_NAME]
    except Exception:
        return []


def _example_scores(question: str) -> Optional[List[Tuple[str, float]]]:
    """Best cosine per intent (desc), or None if embeddings are unavailable.

    Built-in examples plus phrasings learned from 👍/👎 (chat_feedback). An intent
    with a learned negative example >= _NEG_BLOCK similar to the question is dropped.
    """
    if time.monotonic() < _embed_state["down_until"]:
        return None
    try:
        from app.services.embeddings import cosine, embed, query_prefix
        key = (_EX_KEY, settings.ollama_embed_model)
        if _ex_vecs["key"] != key:
            texts, owners = [], []
            for it in INTENTS:
                for ex in it.examples:
                    texts.append(query_prefix() + ex); owners.append(it.name)
            _ex_vecs.update(key=key, vecs=embed(texts), owners=owners)
            logger.info("intent examples embedded: %d", len(texts))
        learned = _learned()
        l_vecs = _vectors([query_prefix() + r["question"] for r in learned]) if learned else []
        # Examples are lower-case and the embedding is case-sensitive: "past EOSL"
        # scored 0.76 vs 0.95 for "past eosl", so normalise before comparing.
        q = embed([query_prefix() + " ".join(question.lower().split())])[0]
        best: Dict[str, float] = {}
        blocked: set = set()
        pairs = list(zip(_ex_vecs["owners"], _ex_vecs["vecs"], [1] * len(_ex_vecs["owners"])))
        pairs += [(r["intent"], v, r["polarity"]) for r, v in zip(learned, l_vecs)]
        for owner, v, polarity in pairs:
            s = cosine(q, v)
            if polarity < 0:
                if s >= _NEG_BLOCK:
                    blocked.add(owner)
            elif s > best.get(owner, -1):
                best[owner] = s
        return sorted(((n, s) for n, s in best.items() if n not in blocked), key=lambda kv: kv[1], reverse=True)
    except Exception as e:
        _embed_state["down_until"] = time.monotonic() + 300
        logger.warning("intent embeddings unavailable (%s); routing to text-to-sql for 300s", type(e).__name__)
        return None


def _llm_json(svc, system: str, user: str, schema: dict) -> dict:
    import json as _json
    resp = requests.post(
        f"{svc.base_url}/api/chat",
        json={"model": svc.model, "stream": False, "format": schema,
              "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
              "options": {"temperature": 0, "num_predict": 24}},
        headers=svc.headers, timeout=45, allow_redirects=False,
    )
    resp.raise_for_status()
    return _json.loads(resp.json().get("message", {}).get("content") or "{}")


_NOT_COVERED = ("a value at a past time or averaged over a period (yesterday, peak, average over 7 days), "
                "a different metric, a specific host or volume, applications, owners, firmware, snapshots, "
                "replication, or a comparison")


def _llm_choose(question: str, candidates: List[str], svc) -> str:
    """CHAT_INTENT_LLM=choose: pick one candidate intent or 'other'."""
    options = "\n".join(f"- {c}: {_BY_NAME[c].description}" for c in candidates)
    system = ("You route questions for a storage-monitoring assistant. Choose the ONE option that "
              "directly answers the question. Choose \"other\" if none fits exactly (for example the "
              "question needs different data, a different grouping, or a comparison the option does "
              f"not provide).\nOptions:\n{options}\n- other: none of the above")
    schema = {"type": "object", "properties": {"intent": {"type": "string", "enum": candidates + ["other"]}},
              "required": ["intent"]}
    choice = _llm_json(svc, system, question, schema).get("intent", "other")
    return choice if choice in candidates else "other"


def _llm_verify(question: str, intent: str, svc) -> str:
    """CHAT_INTENT_LLM=verify: yes/no — does the top candidate's report answer the question?"""
    it = _BY_NAME[intent]
    system = ("You check whether a ready-made report answers a user's question about storage arrays. "
              "Users say \"systems\", \"boxes\" or \"storage\" for arrays and \"LUNs\" for volumes. "
              "Answer yes if the report gives the user what they asked for. Answer no if the question "
              f"asks for something the report does not show, such as {_NOT_COVERED}.")
    user = (f"Question: {question}\nReport: {it.description} "
            f"(answers questions like \"{it.examples[0]}\" or \"{it.examples[1]}\")\n"
            "Does the report answer the question?")
    schema = {"type": "object", "properties": {"answer": {"type": "string", "enum": ["yes", "no"]}},
              "required": ["answer"]}
    return intent if _llm_json(svc, system, user, schema).get("answer") == "yes" else "other"


@dataclass
class Route:
    intent: str                       # intent name or "other"
    how: str                          # embedding | llm-verify | llm-choose | none
    score: float = 0.0
    candidates: List[str] = field(default_factory=list)


def _apply_period_rule(question: str, r: "Route") -> "Route":
    """Current-value intents don't answer questions about a past period
    ("this week", "yesterday"): busiest -> peak_iops over that period; the rest
    have no history answer here, so they fall through to Text-to-SQL."""
    if r.intent not in _CURRENT_ONLY or not extract_params(question).days:
        return r
    if r.intent == "busiest":
        return Route("peak_iops", r.how + "+period", r.score, r.candidates)
    logger.info("intent: %s is current-only but the question names a period -> text-to-sql", r.intent)
    return Route("other", r.how + "+period", r.score, r.candidates)


_ENV_RX = re.compile(r"\b(prod|production|non-?prod(uction)?|test|testing|qa|uat|dev|development|decom\w*"
                     r"|soak|environments?|envs?)\b")
_HOSTISH_RX = re.compile(r"\b(hosts?|servers?|machines?|initiators?)\b")
_COUNTISH_RX = re.compile(r"\b(how many|count|number of|split|break ?down|breakdown|by env\w*|vs|versus|compare"
                          r"|totals?)\b")
# Questions about something other than the environment split itself.
_ENV_OFFTOPIC_RX = re.compile(r"\b(backups?|backed|wwns?|iqns?|nqns?|volumes?|luns?|capacity|latency|iops"
                              r"|alerts?|snapshots?|owns?|owners?|who|apps?|applications?)\b")


def _apply_env_rule(question: str, r: "Route") -> "Route":
    """Host questions that name an environment (prod / test / dev / decom) belong to
    hosts_by_environment, and only those: the embeddings alone put "how many dev
    hosts are on 2bja" next to hosts_on_array, which would list every host."""
    q = (question or "").lower()
    env, host, off = _ENV_RX.search(q), _HOSTISH_RX.search(q), _ENV_OFFTOPIC_RX.search(q)
    if r.intent == "hosts_by_environment":
        if env and not off:
            return r
        logger.info("intent: hosts_by_environment without an environment word (or off topic) -> text-to-sql")
        return Route("other", r.how + "+env", r.score, r.candidates)
    if env and host and not off and (
            r.intent == "hosts_on_array"
            or (r.intent == "other" and "hosts_by_environment" in r.candidates and _COUNTISH_RX.search(q))):
        return Route("hosts_by_environment", r.how + "+env", r.score, r.candidates)
    return r


def route(question: str, svc=None) -> Route:
    return _apply_env_rule(question, _apply_period_rule(question, _route(question, svc)))


def _route(question: str, svc=None) -> Route:
    scores = _example_scores(question)
    if not scores:  # no embeddings (or every intent blocked) -> Text-to-SQL
        return Route("other", "none")
    accept, consider = settings.chat_intent_accept, settings.chat_intent_consider
    mode = (settings.chat_intent_llm or "verify").lower()
    (top, s1), s2 = scores[0], (scores[1][1] if len(scores) > 1 else 0.0)
    if s1 >= accept and s1 - s2 >= settings.chat_intent_margin:
        return Route(top, "embedding", s1, [top])
    cands = [n for n, s in scores[:3] if s >= consider]
    if cands and svc is not None and mode in ("verify", "choose"):
        try:
            pick = _llm_verify(question, top, svc) if mode == "verify" else _llm_choose(question, cands, svc)
            return Route(pick, f"llm-{mode}", s1, cands)
        except Exception as e:
            logger.warning("intent LLM routing failed: %s", type(e).__name__)
    return Route("other", "none", s1, [n for n, _ in scores[:3]])


_result_cache: Dict[tuple, Tuple[float, Result]] = {}


def answer(question: str, svc=None) -> Dict[str, Any]:
    """Route and answer. Returns {"handled": False, route info} when the caller
    should use Text-to-SQL, else a chat result dict with "handled": True."""
    r = route(question, svc)
    info = {"route_how": r.how, "route_score": round(r.score, 3) if r.score else None}
    if r.intent == "other":
        logger.info("intent: other (best %.2f, %s) -> text-to-sql", r.score, ",".join(r.candidates[:3]))
        return {"handled": False, **info}
    it = _BY_NAME[r.intent]
    p = extract_params(question)
    label = (f"-- vetted query · intent={it.name} · route={r.how}"
             f"{f'({r.score:.2f})' if r.score else ''}"
             + "".join(f" · {k}={v}" for k, v in (("array", p.array), ("vendor", p.vendor),
                                                 ("days", p.days), ("n", p.n), ("pct", p.pct)) if v is not None))
    key = (it.name, p.key(), "write" in p.text, bool(re.search(r"\b(next|upcoming|coming|soon|will|due)\b", p.text)))
    hit = _result_cache.get(key)
    base = {"handled": True, "route": it.name, **info, "sql": label, "error": None}
    try:
        if hit and time.monotonic() - hit[0] < it.ttl:
            res = hit[1]
            base["sql"] = label + " · cached"
        else:
            res = it.handler(p)
            _result_cache[key] = (time.monotonic(), res)
    except NeedsArray:
        return {**base, "answer": f"Which array do you mean? Include its name, e.g. \"{it.array_hint}\".",
                "rows": 0}
    logger.info("intent: %s via %s (%.2f) rows=%d", it.name, r.how, r.score, res.rows)
    return {**base, "answer": res.answer, "rows": res.rows}
