"""
Capacity history back to 2020, from the storage-ops platform's daily pool capacity.

ORBITS's own history (metrics_history / daily_stats) starts 2026-06-11. The platform
has loaded one row per pool per day since 2020-02-24 into stormart."FactDailyPoolCap"
(keyed by "Array" = DimStorageFinance."DimDeviceCapacityKey"; ActiveRecord = 1 maps
it to ArrayNameKey = managed_arrays.array_name). This module turns that into month-end
usable / used capacity for the arrays ORBITS monitors today.

Calibration, per array. The platform's figures use the vendors' own definitions: for
most arrays they equal ORBITS's TiB, but HPE (CPG vs physical space) and StorageGRID
differ by a steady factor, and a few report used space differently. For each array
the factor is the median of ORBITS / platform over the days both have (last
CALIBRATION_DAYS). The whole platform series is scaled by it, so the history ends at
ORBITS's own numbers and its shape comes from the platform. An array is left out, with
the reason, when the two overlap on fewer than MIN_OVERLAP_DAYS days, the ratio swings
by more than MAX_RATIO_CV, the used and usable factors differ by more than
MAX_FACTOR_SPREAD (used is counted differently, e.g. an offset rather than a ratio), the
factor is implausible, or the scaled history would show more than MAX_OVERFULL used.
Smaller overshoots (an array that was nearly full, scaled by a used factor a little above
its usable factor) are capped at 100 % and flagged `capped`.

Data handling:
  * duplicate pool rows for the same day are counted once; rows dated before 2020 or
    NULL are dropped;
  * a month's value is the array's last day in that month;
  * a gap in the platform's feed of up to MAX_FILL_MONTHS months is bridged by carrying
    the last value forward (flagged `filled`), so a feed outage does not look like
    capacity disappearing;
  * arrays retired before today are not included: this is the history of today's fleet.

Postgres only (the stormart tables exist there). Cached CACHE_TTL_S: the platform
loads once a day.
"""

import logging
import statistics
import threading
import time
from datetime import date, datetime, timezone
from typing import Dict, List, Optional, Tuple

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor
from app.services import capacity_policy

logger = logging.getLogger("usm.long_history")

TIB = 1024 ** 4
CALIBRATION_DAYS = 30
MIN_OVERLAP_DAYS = 7
MAX_RATIO_CV = 0.35
FACTOR_RANGE = (0.25, 8.0)
MAX_FACTOR_SPREAD = 1.5   # k_used / k_usable beyond this (either way): used is measured differently
MAX_OVERFULL = 1.15       # scaled used above this share of usable anywhere: the factor does not hold
MAX_FILL_MONTHS = 6
FIRST_DAY = "2020-01-01"
CACHE_TTL_S = 12 * 3600

_cache: Dict[str, tuple] = {}
_lock = threading.Lock()

_SOURCE = f"""
WITH map AS (
    SELECT DISTINCT lower("ArrayNameKey") AS arr, "DimDeviceCapacityKey" AS k
    FROM stormart."DimStorageFinance" WHERE "ActiveRecord" = 1
), p AS (
    SELECT DISTINCT ON ("Array", COALESCE("PoolID", ''), COALESCE("PoolName", ''), "Date")
           "Array" AS a, "Date" AS d, "TotalCapacity_UsableTB" AS u, "UsedCapacityTB" AS used
    FROM stormart."FactDailyPoolCap"
    WHERE "Date" >= DATE '{FIRST_DAY}' AND "Date" <= CURRENT_DATE
    ORDER BY "Array", COALESCE("PoolID", ''), COALESCE("PoolName", ''), "Date"
), day AS (
    SELECT m.arr, p.d, SUM(p.u) AS u, SUM(p.used) AS used
    FROM p JOIN map m ON m.k = p.a
    GROUP BY 1, 2
)
"""

# Month-end value per array, and the recent days used for calibration.
MONTHLY_SQL = _SOURCE + """
SELECT DISTINCT ON (arr, date_trunc('month', d)) arr, d, u, used
FROM day ORDER BY arr, date_trunc('month', d), d DESC
"""
RECENT_SQL = _SOURCE + f"""
SELECT arr, d, u, used FROM day WHERE d >= CURRENT_DATE - {CALIBRATION_DAYS}
"""


def _orbits_daily_sql() -> str:
    from app.db.pg_compat import physical_name, physical_schema
    return (f'SELECT lower(array_name), CAST(collected_at AS date), max(capacity_total), max(capacity_used) '
            f'FROM "{physical_schema()}"."{physical_name("metrics_history")}" '
            f"WHERE collected_at >= CURRENT_DATE - {CALIBRATION_DAYS} GROUP BY 1, 2")


def _month(d) -> date:
    return date(d.year, d.month, 1)


def _add_months(m: date, n: int) -> date:
    y, mo = divmod(m.month - 1 + n, 12)
    return date(m.year + y, mo + 1, 1)


def _months_between(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + (b.month - a.month)


def _factor(pairs: List[Tuple[float, float]]) -> Tuple[Optional[float], Optional[float], int]:
    """Median and coefficient of variation of orbits/platform over days both are > 0."""
    ratios = [o / s for o, s in pairs if s and o and s > 0 and o > 0]
    if not ratios:
        return None, None, 0
    med = statistics.median(ratios)
    mean = statistics.fmean(ratios)
    cv = statistics.pstdev(ratios) / mean if len(ratios) > 1 and mean else 0.0
    return med, cv, len(ratios)


def calibrate(name: str, src_recent: Dict[date, tuple], orbits: Dict[date, tuple]) -> dict:
    """Factors for one array, or the reason it is left out.
    src_recent: day -> (usable TiB, used TiB); orbits: day -> (total bytes, used bytes)."""
    if not orbits:
        return {"ok": False, "reason": "no ORBITS data in the last 30 days"}
    if not src_recent:
        return {"ok": False, "reason": "not in the platform's recent capacity data"}
    days = sorted(set(src_recent) & set(orbits))
    ku, cvu, nu = _factor([(float(orbits[d][0] or 0) / TIB, float(src_recent[d][0] or 0)) for d in days])
    kd, cvd, nd = _factor([(float(orbits[d][1] or 0) / TIB, float(src_recent[d][1] or 0)) for d in days])
    if nu < MIN_OVERLAP_DAYS:
        return {"ok": False, "reason": f"only {nu} day(s) overlap with ORBITS data"}
    if nd < MIN_OVERLAP_DAYS:
        return {"ok": False, "reason": "the platform reports no used capacity for it"}
    lo, hi = FACTOR_RANGE
    for label, k, cv in (("usable", ku, cvu), ("used", kd, cvd)):
        if not (lo <= k <= hi):
            return {"ok": False, "reason": f"{label} differs from ORBITS by a factor of {k:.2f}"}
        if cv > MAX_RATIO_CV:
            return {"ok": False, "reason": f"{label} does not track ORBITS (ratio varies {cv * 100:.0f}%)"}
    spread = kd / ku
    if not (1 / MAX_FACTOR_SPREAD <= spread <= MAX_FACTOR_SPREAD):
        return {"ok": False, "reason": f"used space is counted differently from ORBITS (factor {kd:.2f} vs "
                                       f"{ku:.2f} for usable), so its history cannot be scaled"}
    return {"ok": True, "k_usable": round(ku, 4), "k_used": round(kd, 4), "overlap_days": min(nu, nd),
            "cv_usable": round(cvu, 3), "cv_used": round(cvd, 3)}


def month_series(rows: List[tuple], k_usable: float, k_used: float, through: date) -> List[dict]:
    """Month-end points from the array's first month to `through`, gaps of up to
    MAX_FILL_MONTHS bridged with the last value (flagged)."""
    by_month = {}
    for d, u, used in rows:
        by_month[_month(d)] = (float(u or 0), float(used or 0), d)
    if not by_month:
        return []
    months = sorted(by_month)
    out, last, last_m = [], None, None
    m = months[0]
    while m <= through:
        if m in by_month:
            u, used, d = by_month[m]
            last, last_m = (u, used, d), m
            out.append({"month": m.isoformat(), "usable_tb": round(u * k_usable, 2),
                        "used_tb": round(used * k_used, 2), "day": d.isoformat(), "filled": False})
        elif last is not None and _months_between(last_m, m) <= MAX_FILL_MONTHS:
            u, used, _ = last
            out.append({"month": m.isoformat(), "usable_tb": round(u * k_usable, 2),
                        "used_tb": round(used * k_used, 2), "day": None, "filled": True})
        m = _add_months(m, 1)
    return out


def yearly(series: Dict[str, List[dict]]) -> List[dict]:
    """Used capacity per calendar year, from one year-end (December, or the latest
    month) to the next. `growth_tb` is like for like: arrays with a value at both
    ends. Arrays that first appear in the platform's data during the year are
    counted separately (`joined_tb`) so onboarding does not read as growth."""
    idx = {n: {p["month"]: p for p in pts} for n, pts in series.items()}
    months = sorted({m for d in idx.values() for m in d})
    if not months:
        return []
    first_year, last = int(months[0][:4]), months[-1]
    out, start_m = [], months[0]
    for y in range(first_year, int(last[:4]) + 1):
        end_m = min(f"{y}-12-01", last)
        used_start = used_end = usable_end = like = base = joined = 0.0
        n_joined = 0
        for d in idx.values():
            a, b = d.get(start_m), d.get(end_m)
            used_start += a["used_tb"] if a else 0
            if b:
                used_end += b["used_tb"]
                usable_end += b["usable_tb"]
            if a and b:
                like += b["used_tb"] - a["used_tb"]
                base += a["used_tb"]
            elif b:
                joined += b["used_tb"]
                n_joined += 1
        out.append({"year": y, "from_month": start_m, "to_month": end_m,
                    "used_start_tb": round(used_start, 2), "used_end_tb": round(used_end, 2),
                    "usable_end_tb": round(usable_end, 2), "growth_tb": round(like, 2),
                    "growth_pct": round(like / base * 100, 1) if base else None,
                    "joined_tb": round(joined, 2), "joined_arrays": n_joined,
                    "partial": y == first_year or end_m != f"{y}-12-01"})
        start_m = end_m
    return out


def _collect() -> dict:
    now = datetime.now(timezone.utc)
    st = get_settings()
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, vendor, enabled FROM {st.db_schema}.managed_arrays")
        managed = {str(n).lower(): (n, v) for n, v, en in cur.fetchall() if en}

    def native(sql: str):
        with get_db_cursor() as cur:
            cur.execute_native(sql)
            return cur.fetchall()

    monthly: Dict[str, List[tuple]] = {}
    for arr, d, u, used in native(MONTHLY_SQL):
        monthly.setdefault(arr, []).append((d, u, used))
    recent: Dict[str, Dict[date, tuple]] = {}
    for arr, d, u, used in native(RECENT_SQL):
        recent.setdefault(arr, {})[d] = (u, used)
    orbits: Dict[str, Dict[date, tuple]] = {}
    for arr, d, total, used in native(_orbits_daily_sql()):
        orbits.setdefault(arr, {})[d] = (total, used)

    through = _month(now.date())
    arrays, excluded = {}, []
    for key, (name, vendor) in sorted(managed.items()):
        if key not in monthly:
            excluded.append({"array_name": name, "vendor": vendor, "reason": "not in the platform's capacity history"})
            continue
        cal = calibrate(name, recent.get(key, {}), orbits.get(key, {}))
        if not cal["ok"]:
            excluded.append({"array_name": name, "vendor": vendor, "reason": cal["reason"]})
            continue
        pts = month_series(monthly[key], cal["k_usable"], cal["k_used"], through)
        worst = max((p["used_tb"] / p["usable_tb"] for p in pts if p["usable_tb"] > 0), default=0.0)
        if worst > MAX_OVERFULL:
            excluded.append({"array_name": name, "vendor": vendor,
                             "reason": f"scaled to ORBITS, its history would show up to {worst * 100:.0f}% used"})
            continue
        for p in pts:
            p["capped"] = p["used_tb"] > p["usable_tb"]
            if p["capped"]:
                p["used_tb"] = p["usable_tb"]
        arrays[name] = {"array_name": name, "vendor": vendor, "first_month": pts[0]["month"] if pts else None,
                        **{k: cal[k] for k in ("k_usable", "k_used", "overlap_days")}, "points": pts}

    reserve = capacity_policy.reserve_pct()
    fleet: Dict[str, dict] = {}
    for a in arrays.values():
        for p in a["points"]:
            f = fleet.setdefault(p["month"], {"month": p["month"], "usable_tb": 0.0, "used_tb": 0.0, "arrays": 0, "filled": 0, "capped": 0})
            f["usable_tb"] += p["usable_tb"]
            f["used_tb"] += p["used_tb"]
            f["arrays"] += 1
            f["filled"] += int(p["filled"])
            f["capped"] += int(p["capped"])
    fleet_points = []
    for m in sorted(fleet):
        f = fleet[m]
        f["usable_tb"], f["used_tb"] = round(f["usable_tb"], 2), round(f["used_tb"], 2)
        f["effective_usable_tb"] = round(capacity_policy.effective_usable(f["usable_tb"]), 2)
        fleet_points.append(f)

    return {
        "generated_at": iso_utc(now),
        "source": 'stormart."FactDailyPoolCap" (storage-ops platform, daily per pool)',
        "first_month": fleet_points[0]["month"] if fleet_points else None,
        "capacity_reserve_pct": reserve,
        "rules": {"calibration_days": CALIBRATION_DAYS, "min_overlap_days": MIN_OVERLAP_DAYS,
                  "max_ratio_cv": MAX_RATIO_CV, "max_factor_spread": MAX_FACTOR_SPREAD, "max_overfull": MAX_OVERFULL, "max_fill_months": MAX_FILL_MONTHS},
        "fleet": fleet_points,
        "yearly": yearly({n: a["points"] for n, a in arrays.items()}),
        "arrays": arrays,
        "excluded": excluded,
    }


def get(force: bool = False) -> dict:
    """The whole history, cached; one computation at a time."""
    now = time.monotonic()
    hit = _cache.get("all")
    if hit and not force and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    with _lock:
        hit = _cache.get("all")
        if hit and not force and time.monotonic() - hit[0] < CACHE_TTL_S:
            return hit[1]
        t0 = time.monotonic()
        data = _collect()
        logger.info("long history: %d arrays, %d excluded, %.1fs",
                    len(data["arrays"]), len(data["excluded"]), time.monotonic() - t0)
        _cache["all"] = (time.monotonic(), data)
        return data


def view(array_name: Optional[str] = None) -> dict:
    """The fleet view (no per-array points), or one array's history."""
    data = get()
    base = {k: data[k] for k in ("generated_at", "source", "first_month", "capacity_reserve_pct", "rules")}
    if not array_name:
        return {**base, "scope": "fleet", "points": data["fleet"], "yearly": data["yearly"],
                "arrays": sorted(({k: a[k] for k in ("array_name", "vendor", "first_month", "k_usable", "k_used")}
                                  for a in data["arrays"].values()), key=lambda a: a["array_name"].lower()),
                "excluded": data["excluded"]}
    match = next((a for n, a in data["arrays"].items() if n.lower() == array_name.lower()), None)
    if match is None:
        why = next((e["reason"] for e in data["excluded"] if e["array_name"].lower() == array_name.lower()),
                   "not an enabled ORBITS array")
        return {**base, "scope": "array", "array_name": array_name, "available": False, "reason": why,
                "points": [], "yearly": []}
    pts = [{**p, "effective_usable_tb": round(capacity_policy.effective_usable(p["usable_tb"]), 2)}
           for p in match["points"]]
    return {**base, "scope": "array", "array_name": match["array_name"], "vendor": match["vendor"],
            "available": True, "k_usable": match["k_usable"], "k_used": match["k_used"],
            "overlap_days": match["overlap_days"], "points": pts, "yearly": yearly({match["array_name"]: pts})}
