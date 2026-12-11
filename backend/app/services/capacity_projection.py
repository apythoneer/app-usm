"""
Shared fleet capacity growth-projection logic.

Extracted from app/api/v1/analytics.py so both the /daily-trend API endpoint
AND the capacity alerting service (app/services/capacity_alerts.py) compute
the exact same projection — one source of truth for "trend" / "days_to_full".
"""

import logging
from datetime import datetime, timedelta
from typing import List, Optional

from app.db.session import get_db_cursor, rows_to_dicts
from app.core.config import get_settings
from app.services import capacity_policy

logger = logging.getLogger("usm.capacity_projection")
settings = get_settings()
SCHEMA = settings.db_schema

# Below this average daily change (TB/day) the fleet is treated as "stable"
# so the projected-full date doesn't flip wildly on near-flat windows.
STABLE_SLOPE_TB_PER_DAY = 0.01

# The forward projection (avg rate, days-to-full, projected-full date) is always
# fit over this trailing window, INDEPENDENT of the chart's selected range. Fitting
# the slope over a tiny 7d/14d window made "Projected Full" swing wildly (a recent
# daily spike would halve the days-to-full), so the number changed every time the
# range button changed. A fixed 90d basis keeps it stable and robust to spikes.
PROJECTION_WINDOW_DAYS = 90


def linreg_slope(ys: List[float]) -> float:
    """Least-squares slope of y over index 0..n-1 -> average units per step (day)."""
    n = len(ys)
    if n < 2:
        return 0.0
    x_mean = (n - 1) / 2.0
    y_mean = sum(ys) / n
    num = den = 0.0
    for i, y in enumerate(ys):
        num += (i - x_mean) * (y - y_mean)
        den += (i - x_mean) * (i - x_mean)
    return num / den if den else 0.0


def _eol_adjustment(days: int) -> dict:
    """Per day ('YYYY-MM-DD'): (free TiB, used TiB) of today's end-of-life arrays
    (services/array_lifecycle). daily_stats stores vendor usable; the trend takes
    these arrays' free space out of every day at read time, so the whole history
    follows the rule and the chart has no step on the day an array is marked."""
    from app.services import fleet_scope
    try:
        names = fleet_scope.load_scope().eol_names(fleet_scope.REPORTING)
        if not names:
            return {}
        ph = ",".join("?" * len(names))
        with get_db_cursor() as cursor:
            cursor.execute(
                f"""SELECT CONVERT(varchar(10), CAST(collected_at AS DATE), 23) AS day, array_name,
                           AVG(CAST(capacity_total AS FLOAT)) AS total, AVG(CAST(capacity_used AS FLOAT)) AS used
                    FROM {SCHEMA}.metrics_history WITH (NOLOCK)
                    WHERE array_name IN ({ph}) AND collected_at >= DATEADD(DAY, -?, GETDATE())
                      AND capacity_total > 0
                    GROUP BY CAST(collected_at AS DATE), array_name""",
                (*names, int(days) + 1))
            rows = cursor.fetchall()
    except Exception as e:  # the trend must not fail over this; it shows vendor usable then
        logger.warning(f"EOL trend adjustment skipped: {type(e).__name__}: {e}")
        return {}
    out: dict = {}
    for day, _name, total, used in rows:
        free, u = out.get(str(day), (0.0, 0.0))
        out[str(day)] = (free + max(float(total or 0) - float(used or 0), 0.0) / _TIB,
                         u + float(used or 0) / _TIB)
    return out


def compute_daily_trend(days: int) -> dict:
    """
    Fleet capacity over time, ascending by date, plus a server-authoritative
    growth projection (net change, avg rate, headroom, projected-full date,
    trend classification) and the latest collected_at for freshness checks.

    Reads pre-aggregated daily_stats (cheap — one row per day).

    `data` covers the requested `days` (for the chart). The `projection` is fit over
    a fixed PROJECTION_WINDOW_DAYS trailing window regardless of `days`, so the
    forward-looking numbers stay stable when the caller changes the chart range.
    """
    # Fetch enough rows for both the chart window and the projection window in one
    # round-trip (daily_stats is one row/day, so this is tiny).
    fetch_n = max(days, PROJECTION_WINDOW_DAYS)
    with get_db_cursor() as cursor:
        cursor.execute(
            f"""SELECT TOP {fetch_n}
                stat_date,
                total_arrays,
                total_capacity_tb,
                total_used_tb,
                avg_utilization_pct,
                avg_data_reduction,
                collected_at
            FROM {SCHEMA}.daily_stats WITH (NOLOCK)
            ORDER BY stat_date DESC""",
        )
        rows = rows_to_dicts(cursor, cursor.fetchall())

    full: List[dict] = []
    last_collected = None
    for r in reversed(rows):  # ascending by date
        if r.get("collected_at") is not None:
            last_collected = r.get("collected_at")
        full.append({
            "date": str(r.get("stat_date")),
            "total_capacity_tb": round(float(r.get("total_capacity_tb") or 0), 2),
            "total_used_tb": round(float(r.get("total_used_tb") or 0), 2),
            "avg_utilization_pct": round(float(r.get("avg_utilization_pct") or 0), 1),
            "avg_data_reduction": round(float(r.get("avg_data_reduction") or 0), 2),
            "total_arrays": int(r.get("total_arrays") or 0),
        })
    # End-of-life arrays count used only (services/array_lifecycle): take their
    # free space out of each day's vendor usable; their used part has no reserve.
    adj = _eol_adjustment(fetch_n)
    for p in full:
        free, eol_used = adj.get(p["date"], (0.0, 0.0))
        p["vendor_capacity_tb"] = p["total_capacity_tb"]
        p["total_capacity_tb"] = round(max(p["total_capacity_tb"] - free, 0.0), 2)
        p["eol_used_tb"] = round(eol_used, 2)
        if free and p["total_capacity_tb"] > 0:
            p["avg_utilization_pct"] = round(p["total_used_tb"] / p["total_capacity_tb"] * 100, 1)
    # Capacity policy, derived at read time (daily_stats stores vendor usable):
    # effective usable = usable less the reserve; utilisation against it.
    for p in full:
        eff_pct = capacity_policy.effective_util_pct(p["total_used_tb"], p["total_capacity_tb"], p["eol_used_tb"])
        p["effective_capacity_tb"] = round(capacity_policy.effective_usable(p["total_capacity_tb"], p["eol_used_tb"]), 2)
        p["effective_utilization_pct"] = round(eff_pct, 1) if eff_pct is not None else None

    # Chart data = the requested window (most recent `days` points).
    out = full[-days:] if days < len(full) else full
    # Projection basis = the most recent PROJECTION_WINDOW_DAYS points (stable).
    proj_points = full[-PROJECTION_WINDOW_DAYS:]
    proj_used = [p["total_used_tb"] for p in proj_points]

    projection = {
        "span_days": max(len(proj_points) - 1, 0),
        "window_days": max(len(proj_points) - 1, 0),  # basis for the forward projection
        "net_change_tb": 0.0,
        "net_change_pct": None,
        "avg_rate_tb_per_day": 0.0,
        "headroom_tb": 0.0,
        "usable_tb": full[-1]["total_capacity_tb"] if full else 0.0,
        "days_to_full": None,
        "projected_full_date": None,
        "trend": "stable",  # growing | declining | stable
        # Same projection against EFFECTIVE usable (usable less the reserve) —
        # what the Capacity page shows. The fields above stay vendor-usable based
        # (the fleet projected-full capacity alert reads them).
        "capacity_reserve_pct": capacity_policy.reserve_pct(),
        "effective_usable_tb": full[-1]["effective_capacity_tb"] if full else 0.0,
        # end-of-life arrays: free space left out of usable_tb (latest day)
        "eol_excluded_tb": round(full[-1]["vendor_capacity_tb"] - full[-1]["total_capacity_tb"], 2) if full else 0.0,
        "eol_used_tb": full[-1]["eol_used_tb"] if full else 0.0,
        "effective_headroom_tb": 0.0,
        "effective_days_to_full": None,
        "effective_projected_full_date": None,
    }
    if len(proj_points) >= 2:
        first_used = proj_used[0]
        last_used = proj_used[-1]
        delta = round(last_used - first_used, 2)
        slope = linreg_slope(proj_used)  # TB/day, fit over the stable window
        usable = full[-1]["total_capacity_tb"]
        headroom = max(usable - last_used, 0.0)

        projection["net_change_tb"] = delta
        projection["net_change_pct"] = (
            round(delta / first_used * 100, 1) if first_used > 0 else None
        )
        projection["avg_rate_tb_per_day"] = round(slope, 3)
        projection["headroom_tb"] = round(headroom, 2)
        projection["usable_tb"] = round(usable, 2)

        if slope > STABLE_SLOPE_TB_PER_DAY:
            projection["trend"] = "growing"
            days_to_full = int(round(headroom / slope)) if slope > 0 else None
            projection["days_to_full"] = days_to_full
            if days_to_full is not None:
                full_dt = datetime.now() + timedelta(days=days_to_full)
                projection["projected_full_date"] = full_dt.strftime("%Y-%m-%d")
        elif slope < -STABLE_SLOPE_TB_PER_DAY:
            projection["trend"] = "declining"
        else:
            projection["trend"] = "stable"
        projection.update(capacity_policy.effective_projection(
            last_used, usable, slope, STABLE_SLOPE_TB_PER_DAY, full[-1]["eol_used_tb"]))

    return {
        "data": out,
        "last_collected": str(last_collected) if last_collected else None,
        "projection": projection,
    }


# ── Forward forecasting ("how full will X be by <date>") ──────────────────────

_TIB = 1_099_511_627_776  # bytes per TB (as used across the app)


def _daily_used_series_for_array(array_name: str, window_days: int) -> List[dict]:
    """Daily-resampled (used_tb, usable_tb) for one array over the trailing window,
    ascending by date. One point per day (day-average) smooths the ~5-min samples."""
    with get_db_cursor() as cursor:
        cursor.execute(
            f"""SELECT CAST(collected_at AS DATE) AS d,
                       AVG(CAST(capacity_used  AS FLOAT)) AS used,
                       AVG(CAST(capacity_total AS FLOAT)) AS total
                FROM {SCHEMA}.metrics_history WITH (NOLOCK)
                WHERE array_name = ?
                  AND collected_at >= DATEADD(DAY, -?, GETDATE())
                GROUP BY CAST(collected_at AS DATE)
                ORDER BY d ASC""",
            (array_name, window_days),
        )
        rows = rows_to_dicts(cursor, cursor.fetchall())
    return [
        {"date": str(r["d"]),
         "used_tb": round((r["used"] or 0) / _TIB, 3),
         "usable_tb": round((r["total"] or 0) / _TIB, 3)}
        for r in rows
    ]


def _caveat(data_points: int, span_days: int) -> Optional[str]:
    """Short confidence note. History began mid-2026 and includes fleet onboarding,
    so short/steep windows should be read as rough."""
    if data_points < 2:
        return "not enough history to project"
    if data_points < 14 or span_days < 14:
        return "limited history — treat as a rough estimate"
    return "linear trend; early history may include onboarding"


def forecast_capacity(array_name: Optional[str] = None,
                      target_date: Optional[str] = None,
                      window_days: int = PROJECTION_WINDOW_DAYS) -> dict:
    """Project used capacity forward for one array (from metrics_history) or the
    whole fleet (array_name=None, from daily_stats).

    Returns current + projected used/pct at target_date (if given), the fitted
    rate, days-to-full, the basis window, and a plain-language caveat. Deterministic
    — the LLM only narrates this, it does not invent numbers.
    """
    # Build the daily series + current usable capacity.
    if array_name:
        series = _daily_used_series_for_array(array_name, window_days)
        used = [p["used_tb"] for p in series]
        usable = series[-1]["usable_tb"] if series else 0.0
        exempt = 0.0
        scope = array_name
    else:
        trend = compute_daily_trend(window_days)
        series = [{"date": p["date"], "used_tb": p["total_used_tb"],
                   "usable_tb": p["total_capacity_tb"]} for p in trend["data"]]
        used = [p["used_tb"] for p in series]
        usable = trend["projection"]["usable_tb"]
        exempt = trend["projection"].get("eol_used_tb") or 0.0   # end-of-life arrays' used: no reserve
        scope = "fleet"

    result = {
        "scope": scope,
        "array_name": array_name,
        "window_days": max(len(series) - 1, 0),
        "data_points": len(series),
        "current_used_tb": round(used[-1], 2) if used else 0.0,
        "usable_tb": round(usable, 2),
        "current_pct": round(used[-1] / usable * 100, 1) if used and usable > 0 else None,
        "rate_tb_per_day": 0.0,
        "trend": "stable",
        "days_to_full": None,
        "projected_full_date": None,
        "target_date": target_date,
        "projected_used_tb": None,
        "projected_pct": None,
        "projected_change_tb": None,
        "caveat": _caveat(len(series), max(len(series) - 1, 0)),
        "error": None,
        # The same forecast against EFFECTIVE usable (usable less the reserve,
        # services/capacity_policy); the UI shows these.
        "capacity_reserve_pct": capacity_policy.reserve_pct(),
        "effective_usable_tb": round(capacity_policy.effective_usable(usable, exempt), 2),
        "effective_current_pct": (
            round(capacity_policy.effective_util_pct(used[-1], usable, exempt), 1)
            if used and usable > 0 else None),
        "effective_headroom_tb": None,
        "effective_days_to_full": None,
        "effective_projected_full_date": None,
        "effective_projected_pct": None,
    }
    if len(used) < 2:
        result["error"] = f"No usable history for {scope} yet to project from."
        return result

    slope = linreg_slope(used)  # TB/day
    cur_used = used[-1]
    headroom = max(usable - cur_used, 0.0)
    result["rate_tb_per_day"] = round(slope, 3)
    result["trend"] = ("growing" if slope > STABLE_SLOPE_TB_PER_DAY
                       else "declining" if slope < -STABLE_SLOPE_TB_PER_DAY else "stable")

    if slope > STABLE_SLOPE_TB_PER_DAY:
        d2f = int(round(headroom / slope))
        result["days_to_full"] = d2f
        result["projected_full_date"] = (datetime.now() + timedelta(days=d2f)).strftime("%Y-%m-%d")
    if usable > 0:
        eff = capacity_policy.effective_projection(cur_used, usable, slope, STABLE_SLOPE_TB_PER_DAY, exempt)
        for k in ("effective_headroom_tb", "effective_days_to_full", "effective_projected_full_date"):
            result[k] = eff[k]

    if target_date:
        try:
            tgt = datetime.strptime(target_date[:10], "%Y-%m-%d")
        except ValueError:
            result["error"] = f"Could not parse target_date '{target_date}' (use YYYY-MM-DD)."
            return result
        days_ahead = (tgt - datetime.now()).days
        proj_used = cur_used + slope * days_ahead
        proj_used = max(proj_used, 0.0)
        result["projected_used_tb"] = round(proj_used, 2)
        result["projected_change_tb"] = round(proj_used - cur_used, 2)
        result["projected_pct"] = round(min(proj_used / usable * 100, 999), 1) if usable > 0 else None
        eff_pct = capacity_policy.effective_util_pct(proj_used, usable, exempt) if usable > 0 else None
        result["effective_projected_pct"] = round(min(eff_pct, 999), 1) if eff_pct is not None else None

    return result
