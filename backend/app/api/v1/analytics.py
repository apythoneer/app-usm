"""
Analytics API — time-series metrics history.
"""

import io
from datetime import datetime, timedelta
from typing import List, Optional
from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from app.db.session import get_db_cursor, is_postgres, pg_online_index_ready, rows_to_dicts, savepoint
from app.core.config import get_settings
from app.services.capacity_projection import compute_daily_trend, forecast_capacity
from app.services import array_lifecycle, capacity_policy, fleet_scope
from app.core.timefmt import iso_utc


router = APIRouter(prefix="/analytics", tags=["analytics"])
settings = get_settings()
SCHEMA = settings.db_schema



def _fetch_history(array_name: str, hours: int, limit: int) -> List[dict]:
    # The MOST RECENT `limit` samples (TOP ... DESC), returned oldest-first for
    # charting. `TOP N ... ORDER BY ASC` returned the OLDEST N, so a long window
    # stopped days before "now".
    with get_db_cursor() as cursor:
        cursor.execute(
            f"""SELECT TOP {int(limit)}
                array_name, collected_at,
                read_iops, write_iops,
                read_latency_us, write_latency_us,
                read_bandwidth, write_bandwidth,
                capacity_total, capacity_used, capacity_used_pct, data_reduction
            FROM {SCHEMA}.metrics_history
            WHERE array_name=?
              AND collected_at >= DATEADD(HOUR, -?, GETDATE())
            ORDER BY collected_at DESC""",
            (array_name, hours),
        )
        rows = rows_to_dicts(cursor, cursor.fetchall())
    rows.reverse()
    return rows


def _fetch_daily_stats(days: int) -> List[dict]:
    with get_db_cursor() as cursor:
        cursor.execute(
            f"""SELECT TOP {days} * FROM {SCHEMA}.daily_stats
            ORDER BY stat_date DESC""",
        )
        return rows_to_dicts(cursor, cursor.fetchall())


@router.get("/history/{array_name}")
async def get_array_history(
    array_name: str,
    hours: int = Query(default=24, ge=1, le=720),
    limit: int = Query(default=1440, ge=1, le=10000),
):
    """Time-series metrics for a single array (default last 24h)."""
    rows = await run_in_threadpool(_fetch_history, array_name, hours, limit)
    return {"array_name": array_name, "hours": hours, "data_points": len(rows), "data": rows}


@router.get("/daily")
async def get_daily_stats(days: int = Query(default=30, ge=1, le=365)):
    """Daily aggregated stats across all arrays."""
    rows = await run_in_threadpool(_fetch_daily_stats, days)
    return {"days": days, "data": rows}


@router.get("/capacity-policy")
async def get_capacity_policy():
    """The capacity policy the UI labels and colours with: the operating reserve
    (CAPACITY_RESERVE_PCT — effective usable = usable less it) and the
    utilisation thresholds (% of effective usable) for amber / red."""
    return capacity_policy.policy()


@router.get("/daily-trend")
async def get_daily_trend(days: int = Query(default=90, ge=1, le=365)):
    """
    Fleet capacity time-series for charting: total usable/used TB and average
    utilization per day, ascending by date. Backed by the daily_stats table.

    Includes a server-computed `projection` (net change, avg rate, headroom,
    projected-full date, trend classification) plus `last_collected` so the UI
    can render a single consistent growth summary and a freshness badge.

    The projection math lives in app/services/capacity_projection.py so it's
    shared with the capacity alerting scheduler job (single source of truth).
    """
    result = await run_in_threadpool(compute_daily_trend, days)
    return {
        "days": days,
        "data_points": len(result["data"]),
        "data": result["data"],
        "last_collected": result["last_collected"],
        "projection": result["projection"],
    }




@router.get("/fleet-history")
async def get_fleet_history(
    hours: int = Query(default=24, ge=1, le=720),
    limit: int = Query(default=5000, ge=1, le=20000),
):
    """Time-series metrics for ALL arrays in a single query. When raw samples for
    the whole window wouldn't fit in `limit` rows, they are averaged into time
    buckets (`bucket_min`) so the window still covers all `hours`."""
    rows, bucket = await run_in_threadpool(_fetch_fleet_history, hours, limit)
    arrays = list({r["array_name"] for r in rows})
    return {"hours": hours, "bucket_min": bucket, "arrays": arrays, "data_points": len(rows), "data": rows}


_FLEET_HISTORY_COLS = (
    "read_iops", "write_iops",
    "read_latency_us", "write_latency_us",
    "read_bandwidth", "write_bandwidth",
    "controller_load", "queue_depth", "nic_util_pct", "san_latency_us", "queue_latency_us",
    "capacity_used_pct",
)
_SAMPLE_MINUTES = 5  # collector metrics interval
_BUCKET_CHOICES = (10, 15, 30, 60, 120, 180, 360, 720, 1440)


def _fleet_history_bucket(hours: int, n_arrays: int, limit: int) -> int:
    """Minutes per bucket so arrays x buckets fits in `limit` (0 = raw samples fit)."""
    need = hours * 60 * max(1, n_arrays) / max(1, limit)
    if need <= _SAMPLE_MINUTES:
        return 0
    return next((b for b in _BUCKET_CHOICES if b >= need), _BUCKET_CHOICES[-1])


def _fetch_fleet_history(hours: int, limit: int) -> tuple:
    with get_db_cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) FROM {SCHEMA}.metrics_current WITH (NOLOCK)")
        bucket = _fleet_history_bucket(hours, cursor.fetchone()[0] or 1, limit)
        if bucket:
            # The raw-row cap used to keep only the newest `limit` rows, i.e. a few
            # hours of a 24h window. Bucketed like fleet-trend (bucket inlined as an
            # int literal: SQL Server matches SELECT and GROUP BY expressions as text).
            bucket_expr = f"DATEADD(MINUTE, (DATEDIFF(MINUTE, 0, collected_at) / {bucket}) * {bucket}, 0)"
            avg_cols = ", ".join(f"AVG(CAST({c} AS FLOAT)) AS {c}" for c in _FLEET_HISTORY_COLS)
            cursor.execute(
                f"""SELECT array_name, {bucket_expr} AS collected_at, {avg_cols}
                    FROM {SCHEMA}.metrics_history WITH (NOLOCK)
                    WHERE collected_at >= DATEADD(HOUR, -?, GETDATE())
                    GROUP BY array_name, {bucket_expr}
                    ORDER BY collected_at ASC""",
                (hours,),
            )
            return _round_floats(rows_to_dicts(cursor, cursor.fetchall())), bucket
        # Take the TOP N by collected_at DESC (the MOST RECENT rows), then re-sort
        # ASC for charting. The old `TOP N ... ORDER BY ASC` returned the OLDEST N
        # and silently dropped "now": ~90 arrays over 24h is ~26k rows > the 5000
        # cap, so the charts showed only the oldest few hours.
        cursor.execute(
            f"""SELECT array_name, collected_at,
                       read_iops, write_iops,
                       read_latency_us, write_latency_us,
                       read_bandwidth, write_bandwidth,
                       controller_load, queue_depth, nic_util_pct, san_latency_us, queue_latency_us,
                       capacity_used_pct
                FROM (
                    SELECT TOP {limit}
                        array_name, collected_at,
                        read_iops, write_iops,
                        read_latency_us, write_latency_us,
                        read_bandwidth, write_bandwidth,
                        controller_load, queue_depth, nic_util_pct, san_latency_us, queue_latency_us,
                        capacity_used_pct
                    FROM {SCHEMA}.metrics_history
                    WHERE collected_at >= DATEADD(HOUR, -?, GETDATE())
                    ORDER BY collected_at DESC
                ) t
                ORDER BY collected_at ASC""",
            (hours,),
        )
        return rows_to_dicts(cursor, cursor.fetchall()), 0


# ---------------------------------------------------------------------------
# Fleet TREND — server-side time-bucketed aggregate for the interactive
# Analytics chart. GROUP BY a floored time bucket per array (same streaming
# GROUP-BY pattern as capacity-history) so we avoid the two problems the old
# raw fleet-history had for charting:
#   1. The TOP-N row cap silently truncated 24h/7d "all arrays" to the last few
#      hours (~90 arrays * 288 samples/day > cap).
#   2. Each array collected at slightly different timestamps, so a client pivot
#      keyed on exact collected_at produced one-array-per-row (all others NULL)
#      and the lines never connected.
# Bucketing on the server aligns every array onto a shared time grid AND shrinks
# the payload to (arrays * buckets) aggregated rows.
# ---------------------------------------------------------------------------
def _bucket_minutes_for(hours: int) -> int:
    if hours <= 6:
        return 5
    if hours <= 24:
        return 15
    if hours <= 48:
        return 30
    if hours <= 72:
        return 60
    # Long windows: ~85-120 points per array. 7d at 1 h was ~4 MB and 30d at 3 h
    # ~7 MB of JSON for ~100 arrays.
    if hours <= 168:
        return 120
    if hours <= 336:
        return 180
    return 360


def _round_floats(rows: List[dict], digits: int = 2) -> List[dict]:
    """Trim AVG() noise (1234.5678912345) off chart payloads; ~25% smaller JSON."""
    for r in rows:
        for k, v in r.items():
            if isinstance(v, float):
                r[k] = round(v, digits)
    return rows


_TREND_METRIC_COLS = (
    "read_iops", "write_iops",
    "read_latency_us", "write_latency_us",
    "read_bandwidth", "write_bandwidth",
    "controller_load", "nic_util_pct",
    "san_latency_us", "queue_latency_us",
    "capacity_used_pct",
)

_fleet_trend_cache: dict = {}
_FLEET_TREND_TTL = 60


@router.get("/fleet-trend")
async def get_fleet_trend(
    hours: int = Query(default=24, ge=1, le=720),
    bucket_min: int = Query(default=0, ge=0, le=1440),
):
    """Time-bucketed fleet metrics for the interactive Analytics chart. One AVG
    aggregate per array per bucket, across every metric family. Cached 60s per
    (hours, bucket)."""
    bucket = bucket_min or _bucket_minutes_for(hours)
    key = (hours, bucket)
    hit = _fleet_trend_cache.get(key)
    if hit and (_time.time() - hit[0]) < _FLEET_TREND_TTL:
        return hit[1]
    rows = await run_in_threadpool(_fetch_fleet_trend, hours, bucket)
    arrays = sorted({r["array_name"] for r in rows})
    payload = {
        "hours": hours,
        "bucket_min": bucket,
        "arrays": arrays,
        "metrics": list(_TREND_METRIC_COLS),
        "data_points": len(rows),
        "data": rows,
    }
    _fleet_trend_cache[key] = (_time.time(), payload)
    return payload


def _fetch_fleet_trend(hours: int, bucket: int) -> List[dict]:
    # Floor collected_at to `bucket`-minute boundaries: minutes-since-datetime0
    # integer-divided by bucket, times bucket, added back onto datetime 0.
    #
    # `bucket` is INLINED as an int literal (not a parameter). SQL Server matches
    # the SELECT bucket expression to the GROUP BY one textually; two positional
    # `?` markers aren't considered the same expression, so a parameterized bucket
    # trips "collected_at is invalid in the select list". `bucket` is a bounded
    # int from a range-checked Query / our own table, so inlining is injection-safe.
    bucket = max(1, int(bucket))
    bucket_expr = (
        f"DATEADD(MINUTE, (DATEDIFF(MINUTE, 0, collected_at) / {bucket}) * {bucket}, 0)"
    )
    avg_cols = ", ".join(
        f"AVG(CAST({c} AS FLOAT)) AS {c}" for c in _TREND_METRIC_COLS
    )
    with get_db_cursor() as cursor:
        cursor.execute(
            f"""SELECT array_name,
                       {bucket_expr} AS bucket,
                       {avg_cols}
                FROM {SCHEMA}.metrics_history WITH (NOLOCK)
                WHERE collected_at >= DATEADD(HOUR, -?, GETDATE())
                GROUP BY array_name, {bucket_expr}
                ORDER BY bucket ASC""",
            (hours,),
        )
        return _round_floats(rows_to_dicts(cursor, cursor.fetchall()))


# Small in-memory TTL cache: the Capacity page auto-fetches this and react-query
# refetches on focus/remount across users, so without a cache the (heavy) query
# runs many times concurrently. Cache per `days` for 5 min.
import time as _time
_caphist_cache: dict = {}
_CAPHIST_TTL = 300


@router.get("/capacity-history")
async def get_capacity_history(days: int = Query(default=90, ge=1, le=400)):
    """Per-array DAILY capacity history + array metadata, for the slicer-driven
    capacity view. One fetch; the frontend filters (vendor/group/model) and
    re-aggregates the trends client-side. Excludes disabled arrays. Cached 5 min."""
    hit = _caphist_cache.get(days)
    if hit and (_time.monotonic() - hit[0]) < _CAPHIST_TTL:
        return hit[1]
    result = await run_in_threadpool(_fetch_capacity_history, days)
    _caphist_cache[days] = (_time.monotonic(), result)
    return result


def _fetch_capacity_history(days: int) -> dict:
    with get_db_cursor() as cursor:
        # array metadata (vendor / group / model), disabled arrays excluded, joined
        # to metrics_current so we only list arrays we actually collect capacity for.
        cursor.execute(
            f"""SELECT mc.array_name,
                       COALESCE(ma.vendor, mc.vendor, 'unknown')          AS vendor,
                       COALESCE(NULLIF(ma.group_label, ''), 'Unassigned') AS grp,
                       COALESCE(ma.model, '')                             AS model
                FROM {SCHEMA}.metrics_current mc WITH (NOLOCK)
                LEFT JOIN {SCHEMA}.managed_arrays ma WITH (NOLOCK) ON ma.array_name = mc.array_name
                WHERE mc.array_name NOT IN (
                    SELECT array_name FROM {SCHEMA}.managed_arrays WITH (NOLOCK) WHERE enabled=0)"""
        )
        scope = fleet_scope.load_scope()
        # eol: end-of-life reason (services/array_lifecycle); such an array's points
        # below carry total_tb = used_tb, so every client-side sum counts used only
        arrays = [
            {"array_name": r[0], "vendor": r[1], "group": r[2], "model": r[3], "eol": scope.eol(r[0])}
            for r in cursor.fetchall()
        ]
        # One daily point per array via a GROUP BY aggregate (AVG over the day —
        # capacity moves slowly, so the daily mean is a faithful trend value). This
        # replaced a ROW_NUMBER window over the full ~1.3M-row 90-day set, which
        # cost ~5s and — fired concurrently by the auto-loading Capacity page —
        # blew past the query timeout and wedged the worker. GROUP BY streams the
        # scan straight to ~one row per array/day with no giant sorted intermediate.
        cursor.execute(
            f"""SELECT array_name, CONVERT(varchar(10), CAST(collected_at AS DATE), 23) AS day,
                       AVG(CAST(capacity_used AS FLOAT))  AS used,
                       AVG(CAST(capacity_total AS FLOAT)) AS total,
                       AVG(capacity_used_pct)             AS pct
                FROM {SCHEMA}.metrics_history WITH (NOLOCK)
                WHERE collected_at >= DATEADD(DAY, -?, GETDATE())
                  AND capacity_total > 0
                GROUP BY array_name, CAST(collected_at AS DATE)
                ORDER BY day, array_name""",
            (days,),
        )
        daily = cursor.fetchall()
    bucket_days = _capacity_bucket_days(days)
    eol = {a["array_name"] for a in arrays if a["eol"]}
    points = []
    for arr, day, used, total, pct in _bucket_daily(daily, bucket_days):
        points.append({
            "d": day,
            "a": arr,
            "used_tb": round((used or 0) / _TIB, 2),
            "total_tb": round(((used if arr in eol else total) or 0) / _TIB, 2),
            "used_pct": round(float(pct or 0), 2),
        })
    # Points stay compact (vendor usable); effective usable = total_tb less this %.
    return {"days": days, "bucket_days": bucket_days, "arrays": arrays, "points": points,
            "capacity_reserve_pct": capacity_policy.reserve_pct()}


def _capacity_bucket_days(days: int) -> int:
    """Points per array: daily up to 90 days; longer windows in multi-day buckets
    (a year of daily points for ~100 arrays was ~3 MB)."""
    if days <= 90:
        return 1
    return 3 if days <= 180 else 7


def _bucket_daily(daily: list, n: int) -> list:
    """Average (array, day, used, total, pct) rows into n-day buckets ending on the
    newest day, each labelled with its last day; ordered by day, array like the
    daily rows. Buckets end on the newest day so the last point per array (the
    page's "current" KPIs) covers the most recent days."""
    if n <= 1 or not daily:
        return daily
    from datetime import date
    newest = max(date.fromisoformat(r[1]) for r in daily)
    acc: dict = {}
    for arr, day, used, total, pct in daily:
        k = (newest - date.fromisoformat(day)).days // n
        label = (newest - timedelta(days=k * n)).isoformat()
        s = acc.setdefault((label, arr), [0.0, 0.0, 0.0, 0])
        s[0] += float(used or 0)
        s[1] += float(total or 0)
        s[2] += float(pct or 0)
        s[3] += 1
    return [(arr, label, s[0] / s[3], s[1] / s[3], s[2] / s[3])
            for (label, arr), s in sorted(acc.items())]


# ── Capacity breakdown (by vendor / cloud / vendor×cloud) ─────────────────────

_TIB = 1099511627776.0  # bytes per TiB


def _fetch_capacity_breakdown() -> dict:
    """
    Aggregate usable/used/free capacity across the fleet, grouped by
    vendor, by cloud/group, and by the vendor×cloud pivot. Sizes in TiB.

    Joins live metrics (metrics_current) with the managed_arrays inventory
    so each array is attributed to its vendor and its cloud/site group.

    Counts the same arrays as /arrays/fleet-stats (services/fleet_scope): only
    arrays reported within FLEET_FRESHNESS_HOURS, never a disabled array or a
    duplicate NetApp cluster identity. Utilisation is used / usable.
    """
    # LEFT JOIN so arrays present in metrics_current but missing from
    # managed_arrays still appear (group falls back to 'Unassigned').
    base_sql = f"""
        SELECT
            mc.array_name,
            COALESCE(ma.vendor, mc.vendor, 'unknown')              AS vendor,
            COALESCE(NULLIF(ma.group_label, ''), 'Unassigned')     AS cloud,
            CAST(mc.capacity_total AS FLOAT)                       AS capacity_total,
            CAST(mc.capacity_used  AS FLOAT)                       AS capacity_used,
            mc.collected_at
        FROM {SCHEMA}.metrics_current mc WITH (NOLOCK)
        LEFT JOIN {SCHEMA}.managed_arrays ma WITH (NOLOCK)
            ON ma.array_name = mc.array_name
    """

    scope = fleet_scope.load_scope()
    with get_db_cursor() as cursor:
        cursor.execute(base_sql)
        rows = rows_to_dicts(cursor, cursor.fetchall())
    rows = [r for r in rows
            if scope.row_status(r.get("array_name"), r.get("collected_at")) == fleet_scope.REPORTING]

    def _blank() -> dict:
        # usable_bytes = counted usable (end-of-life arrays: their used only);
        # exempt_bytes = that EOL used part (no reserve taken off it)
        return {"arrays": 0, "usable_bytes": 0.0, "used_bytes": 0.0, "exempt_bytes": 0.0,
                "vendor_usable_bytes": 0.0, "eol_arrays": 0}

    by_vendor: dict = {}
    by_cloud: dict = {}
    pivot: dict = {}  # key = "vendor||cloud"
    fleet = _blank()

    def _add(b: dict, vendor_total: float, used: float, eol: Optional[str]) -> None:
        b["arrays"] += 1
        b["vendor_usable_bytes"] += vendor_total
        b["usable_bytes"] += array_lifecycle.counted_usable(vendor_total, used, eol)
        b["used_bytes"] += used
        if eol:
            b["exempt_bytes"] += used
            b["eol_arrays"] += 1

    for r in rows:
        vendor = (r.get("vendor") or "unknown").lower()
        cloud = r.get("cloud") or "Unassigned"
        total = float(r.get("capacity_total") or 0)
        used = float(r.get("capacity_used") or 0)
        eol = scope.eol(r.get("array_name"))

        for bucket, key in ((by_vendor, vendor), (by_cloud, cloud)):
            _add(bucket.setdefault(key, _blank()), total, used, eol)
        pk = f"{vendor}||{cloud}"
        _add(pivot.setdefault(pk, {"vendor": vendor, "cloud": cloud, **_blank()}), total, used, eol)
        _add(fleet, total, used, eol)

    def _finalize(b: dict) -> dict:
        usable = b["usable_bytes"]
        used = b["used_bytes"]
        free = max(usable - used, 0.0)
        eff = capacity_policy.effective_usable(usable, b["exempt_bytes"])
        eff_pct = capacity_policy.effective_util_pct(used, usable, b["exempt_bytes"])
        return {
            "arrays": b["arrays"],
            "usable_tb": round(usable / _TIB, 2),
            "used_tb": round(used / _TIB, 2),
            "free_tb": round(free / _TIB, 2),
            "allocated_tb": round(usable / _TIB, 2),
            "utilization_pct": round((used / usable * 100), 1) if usable > 0 else 0.0,
            # capacity policy: usable less the reserve, free and used against it
            "effective_usable_tb": round(eff / _TIB, 2),
            "effective_free_tb": round(max(eff - used, 0.0) / _TIB, 2),
            "effective_utilization_pct": round(eff_pct, 1) if eff_pct is not None else 0.0,
            # end-of-life arrays here count used only: how many, and the free space left out
            "eol_arrays": b["eol_arrays"],
            "eol_excluded_tb": round(max(b["vendor_usable_bytes"] - usable, 0.0) / _TIB, 2),
            "eol_used_tb": round(b["exempt_bytes"] / _TIB, 2),
        }

    counts = scope.counts()
    return {
        "fleet": {
            **_finalize(fleet),
            # arrays left out of the totals above (listed elsewhere, flagged)
            "stale_arrays": counts[fleet_scope.STALE],
            "never_collected_arrays": counts[fleet_scope.NEVER],
            "freshness_hours": settings.fleet_freshness_hours,
            "capacity_reserve_pct": capacity_policy.reserve_pct(),
            "eol_array_names": sorted({r["array_name"] for r in rows if scope.eol(r.get("array_name"))},
                                      key=str.lower),
        },
        "by_vendor": [
            {"vendor": k, **_finalize(v)}
            for k, v in sorted(by_vendor.items(), key=lambda x: -x[1]["usable_bytes"])
        ],
        "by_cloud": [
            {"cloud": k, **_finalize(v)}
            for k, v in sorted(by_cloud.items(), key=lambda x: -x[1]["usable_bytes"])
        ],
        "by_vendor_cloud": [
            {"vendor": v["vendor"], "cloud": v["cloud"], **_finalize(v)}
            for v in sorted(pivot.values(), key=lambda x: -x["usable_bytes"])
        ],
    }


@router.get("/capacity-breakdown")
async def get_capacity_breakdown():
    """
    Usable / used / allocated capacity broken down by platform (vendor),
    by cloud (group_label), and as a vendor×cloud pivot. All sizes in TiB
    (bytes / 2^40), like every *_tb field the API returns.
    """
    return await run_in_threadpool(_fetch_capacity_breakdown)


# ── Per-array YTD / trailing growth ───────────────────────────────────────────

def _fetch_array_growth(array_name: str, months: int) -> dict:
    """
    Capacity growth for a single array:
      - YTD growth (earliest sample on/after Jan 1 of current year vs latest)
      - Trailing-N-month trend (monthly capacity_used / capacity_total samples)

    Reads from metrics_history. Requires history retention >= the requested
    window (see ANALYTICS_HISTORY_RETENTION_DAYS / cleanup_old_history).
    """
    with get_db_cursor() as cursor:
        # Monthly trend: first sample of each month within the window.
        cursor.execute(
            f"""
            WITH ranked AS (
                SELECT
                    collected_at,
                    capacity_total,
                    capacity_used,
                    capacity_used_pct,
                    ROW_NUMBER() OVER (
                        PARTITION BY YEAR(collected_at), MONTH(collected_at)
                        ORDER BY collected_at ASC
                    ) AS rn
                FROM {SCHEMA}.metrics_history WITH (NOLOCK)
                WHERE array_name = ?
                  AND collected_at >= DATEADD(MONTH, -?, GETDATE())
            )
            SELECT collected_at, capacity_total, capacity_used, capacity_used_pct
            FROM ranked
            WHERE rn = 1
            ORDER BY collected_at ASC
            """,
            (array_name, months),
        )
        trend = rows_to_dicts(cursor, cursor.fetchall())

        # Earliest YTD sample (on/after Jan 1 this year).
        cursor.execute(
            f"""
            SELECT TOP 1 collected_at, capacity_total, capacity_used
            FROM {SCHEMA}.metrics_history WITH (NOLOCK)
            WHERE array_name = ?
              AND collected_at >= DATEFROMPARTS(YEAR(GETDATE()), 1, 1)
            ORDER BY collected_at ASC
            """,
            (array_name,),
        )
        ytd_start = row = cursor.fetchone()
        ytd_start = dict(zip([c[0] for c in cursor.description], row)) if row else None

    # Current values come from metrics_current (always present, freshest).
    with get_db_cursor() as cursor:
        cursor.execute(
            f"""SELECT capacity_total, capacity_used, capacity_used_pct, collected_at
                FROM {SCHEMA}.metrics_current WITH (NOLOCK) WHERE array_name = ?""",
            (array_name,),
        )
        crow = cursor.fetchone()
        current = (
            dict(zip([c[0] for c in cursor.description], crow)) if crow else None
        )

    def _to_tb(v) -> float:
        return round(float(v or 0) / _TIB, 2)

    def _eff_tb(v) -> float:
        return round(capacity_policy.effective_usable(float(v or 0)) / _TIB, 2)

    def _eff_pct(row: Optional[dict]) -> Optional[float]:
        if not row:
            return None
        pct = capacity_policy.array_effective_util_pct(
            row.get("capacity_used"), row.get("capacity_total"), row.get("capacity_used_pct"))
        return round(pct, 1) if pct is not None else None

    ytd = None
    if ytd_start and current:
        start_used = float(ytd_start.get("capacity_used") or 0)
        cur_used = float(current.get("capacity_used") or 0)
        delta = cur_used - start_used
        ytd = {
            "start_date": iso_utc(ytd_start.get("collected_at")),
            "start_used_tb": _to_tb(start_used),
            "current_used_tb": _to_tb(cur_used),
            "growth_tb": round(delta / _TIB, 2),
            "growth_pct": round((delta / start_used * 100), 1) if start_used > 0 else None,
        }

    return {
        "array_name": array_name,
        "months": months,
        "current": {
            "usable_tb": _to_tb(current.get("capacity_total")) if current else None,
            "used_tb": _to_tb(current.get("capacity_used")) if current else None,
            "used_pct": current.get("capacity_used_pct") if current else None,
            "effective_usable_tb": _eff_tb(current.get("capacity_total")) if current else None,
            "effective_util_pct": _eff_pct(current),
            "collected_at": iso_utc(current.get("collected_at")) if current else None,
        },
        "capacity_reserve_pct": capacity_policy.reserve_pct(),
        "ytd": ytd,
        "trend": [
            {
                "date": iso_utc(t.get("collected_at")),
                "usable_tb": _to_tb(t.get("capacity_total")),
                "effective_usable_tb": _eff_tb(t.get("capacity_total")),
                "used_tb": _to_tb(t.get("capacity_used")),
                "used_pct": t.get("capacity_used_pct"),
                "effective_util_pct": _eff_pct(t),
            }
            for t in trend
        ],
    }


@router.get("/array-growth/{array_name}")
async def get_array_growth(
    array_name: str,
    months: int = Query(default=12, ge=1, le=24),
):
    """
    Per-array capacity growth: YTD growth + trailing-N-month monthly trend.
    Depends on metrics_history retention (default extended to 365 days).
    """
    return await run_in_threadpool(_fetch_array_growth, array_name, months)


@router.get("/forecast")
async def get_forecast(
    array: Optional[str] = Query(default=None, description="array_name; omit for fleet-wide"),
    target_date: Optional[str] = Query(default=None, description="YYYY-MM-DD"),
    window: int = Query(default=90, ge=7, le=365, description="trailing days to fit the trend"),
):
    """Project used capacity forward for an array (or the whole fleet) to an
    optional target date, using its historical trend. Deterministic; the chat
    narrates this result rather than inventing numbers."""
    return await run_in_threadpool(forecast_capacity, array, target_date, window)


def _round1(v: Optional[float]) -> Optional[float]:
    return round(v, 1) if v is not None else None


def _fetch_top_growers(days: int, limit: int) -> List[dict]:
    """
    Rank every array by capacity-used delta over the trailing window.

    For each array we compare the earliest sample within the window
    (from metrics_history) to its current value (metrics_current),
    yielding growth (positive) or decline (negative) in TB and %.
    """
    start_by_array = {r["array_name"]: r for r in _top_growers_start_rows(days)}

    with get_db_cursor() as cursor:
        cursor.execute(
            f"""
            SELECT
                mc.array_name,
                COALESCE(ma.vendor, mc.vendor, 'unknown') AS vendor,
                CAST(mc.capacity_total AS FLOAT)          AS capacity_total,
                CAST(mc.capacity_used  AS FLOAT)          AS capacity_used,
                mc.capacity_used_pct
            FROM {SCHEMA}.metrics_current mc WITH (NOLOCK)
            LEFT JOIN {SCHEMA}.managed_arrays ma WITH (NOLOCK)
                ON ma.array_name = mc.array_name
            WHERE ISNULL(ma.enabled, 1) = 1
            """,
        )
        current_rows = rows_to_dicts(cursor, cursor.fetchall())

    out: List[dict] = []
    for cur in current_rows:
        name = cur["array_name"]
        start = start_by_array.get(name)
        if not start:
            continue  # no history sample in window — skip
        start_used = float(start.get("capacity_used") or 0)
        cur_used = float(cur.get("capacity_used") or 0)
        delta = cur_used - start_used
        total = float(cur.get("capacity_total") or 0)
        out.append({
            "array_name": name,
            "vendor": (cur.get("vendor") or "unknown").lower(),
            "start_date": iso_utc(start.get("collected_at")),
            "start_used_tb": round(start_used / _TIB, 2),
            "current_used_tb": round(cur_used / _TIB, 2),
            "delta_tb": round(delta / _TIB, 2),
            "delta_pct": round((delta / start_used * 100), 1) if start_used > 0 else None,
            "utilization_pct": cur.get("capacity_used_pct"),
            "effective_util_pct": _round1(capacity_policy.array_effective_util_pct(
                cur.get("capacity_used"), total, cur.get("capacity_used_pct"))),
        })

    # Sort by absolute change so both biggest growers and biggest decliners
    # bubble to the top; the frontend can split positive/negative.
    out.sort(key=lambda x: -abs(x["delta_tb"]))
    return out[:limit]


@router.get("/top-growers")
async def get_top_growers(
    days: int = Query(default=90, ge=1, le=365),
    limit: int = Query(default=20, ge=1, le=200),
):
    """
    Arrays ranked by capacity-used change over the trailing window.
    Positive delta = growth, negative = decline. Sorted by magnitude so the
    UI can show both top growers and top shrinkers.
    """
    rows = await run_in_threadpool(_fetch_top_growers, days, limit)
    return {"days": days, "count": len(rows), "data": rows}


def _top_growers_start_rows(days: int) -> List[dict]:
    """Earliest metrics_history sample per array within the window.

    With the (array_name, collected_at) index (session.PG_ONLINE_INDEXES): one
    index probe per current array (TOP 1 ... ORDER BY collected_at), milliseconds.
    Without it, the per-array probe has to sort each array's whole history (~30 s),
    so until the index is built (and on SQL Server) the ROW_NUMBER over the window
    stays: ~7 s for 90 days, which numbered every sample in the window."""
    with get_db_cursor() as cursor:
        if pg_online_index_ready("metrics_history", "IX_history_array_time"):
            cursor.execute(
                f"""
                SELECT mc.array_name, h.capacity_used, h.capacity_total, h.collected_at
                FROM {SCHEMA}.metrics_current mc WITH (NOLOCK)
                CROSS APPLY (
                    SELECT TOP 1 mh.capacity_used, mh.capacity_total, mh.collected_at
                    FROM {SCHEMA}.metrics_history mh WITH (NOLOCK)
                    WHERE mh.array_name = mc.array_name
                      AND mh.collected_at >= DATEADD(DAY, -?, GETDATE())
                    ORDER BY mh.collected_at ASC
                ) h
                """,
                (days,),
            )
        else:
            cursor.execute(
                f"""
                WITH ranked AS (
                    SELECT
                        array_name,
                        capacity_used,
                        capacity_total,
                        collected_at,
                        ROW_NUMBER() OVER (
                            PARTITION BY array_name
                            ORDER BY collected_at ASC
                        ) AS rn
                    FROM {SCHEMA}.metrics_history WITH (NOLOCK)
                    WHERE collected_at >= DATEADD(DAY, -?, GETDATE())
                )
                SELECT array_name, capacity_used, capacity_total, collected_at
                FROM ranked
                WHERE rn = 1
                """,
                (days,),
            )
        return rows_to_dicts(cursor, cursor.fetchall())



# ── Per-volume growth (backed by volumes_history) ─────────────────────────────

def _fetch_volume_history_coverage() -> dict:
    """
    How much per-volume time-series we actually have: earliest/latest snapshot,
    days covered, and row count. Lets the UI tell the user the real data window
    before drawing growth charts.

    Cheap by design: volumes_history has ~120M rows, and the exact COUNT(*) /
    COUNT(DISTINCT day) scanned all of it (30 s timeout -> 500). MIN/MAX come from
    the collected_at index; rows_total is the planner's estimate (Postgres
    pg_class.reltuples, SQL Server sys.partitions); distinct_days is the span from
    the first to the last day (snapshots run every day).
    """
    with get_db_cursor() as cursor:
        cursor.execute(
            f"""SELECT MIN(collected_at) AS first_seen, MAX(collected_at) AS last_seen
                FROM {SCHEMA}.volumes_history WITH (NOLOCK)"""
        )
        first, last = cursor.fetchone() or (None, None)
        rows_total = 0
        try:
            with savepoint(cursor, "vh_rows"):
                if is_postgres():
                    from app.db.pg_compat import physical_name, physical_schema
                    cursor.execute_native(
                        "SELECT c.reltuples::bigint FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = %s AND c.relname = %s",
                        (physical_schema(), physical_name("volumes_history")))
                else:
                    cursor.execute(
                        "SELECT SUM(rows) FROM sys.partitions "
                        "WHERE object_id = OBJECT_ID(?) AND index_id IN (0, 1)",
                        (f"{SCHEMA}.volumes_history",))
                row = cursor.fetchone()
                rows_total = max(0, int(row[0] or 0)) if row else 0
        except Exception:
            pass  # the window is what the UI needs; the count is informational
    if rows_total <= 0 and first:
        rows_total = 1  # never-analyzed table: the UI only tests rows_total > 0

    return {
        "first_seen": str(first) if first else None,
        "last_seen": str(last) if last else None,
        "rows_total": rows_total,
        "rows_total_estimated": True,
        "distinct_days": (last.date() - first.date()).days + 1 if first and last else 0,
    }


_coverage_cache: dict = {}
_COVERAGE_TTL = 3600  # the window moves by one day per day


@router.get("/volume-history-coverage")
async def get_volume_history_coverage():
    """
    Report the available per-volume history window (first/last snapshot,
    days covered, approximate total rows). Useful before rendering volume-growth
    views, since volumes_history only starts accumulating once collectors
    snapshot. Cached for an hour.
    """
    hit = _coverage_cache.get("v")
    if hit and (_time.monotonic() - hit[0]) < _COVERAGE_TTL:
        return hit[1]
    result = await run_in_threadpool(_fetch_volume_history_coverage)
    _coverage_cache["v"] = (_time.monotonic(), result)
    return result


def _fetch_volume_growth(array_name: str, volume_name: str, days: int) -> dict:
    """
    Per-volume used/size trend over the trailing window.

    One sample per snapshot timestamp from volumes_history (already one row per
    volume per collection), ascending by time for left-to-right charting.
    """
    with get_db_cursor() as cursor:
        cursor.execute(
            f"""
            SELECT collected_at, size, used, data_reduction, snapshots
            FROM {SCHEMA}.volumes_history WITH (NOLOCK)
            WHERE array_name = ? AND volume_name = ?
              AND collected_at >= DATEADD(DAY, -?, GETDATE())
            ORDER BY collected_at ASC
            """,
            (array_name, volume_name, days),
        )
        trend = rows_to_dicts(cursor, cursor.fetchall())

    series = [
        {
            "date": iso_utc(t.get("collected_at")),
            "size_tb": round(float(t.get("size") or 0) / _TIB, 3),
            "used_tb": round(float(t.get("used") or 0) / _TIB, 3),
            "data_reduction": round(float(t.get("data_reduction") or 1), 2),
            "snapshots": int(t.get("snapshots") or 0),
        }
        for t in trend
    ]

    growth = None
    if len(series) >= 2:
        start_used = series[0]["used_tb"]
        cur_used = series[-1]["used_tb"]
        delta = round(cur_used - start_used, 3)
        growth = {
            "start_date": series[0]["date"],
            "start_used_tb": start_used,
            "current_used_tb": cur_used,
            "growth_tb": delta,
            "growth_pct": round((delta / start_used * 100), 1) if start_used > 0 else None,
        }

    return {
        "array_name": array_name,
        "volume_name": volume_name,
        "days": days,
        "data_points": len(series),
        "growth": growth,
        "trend": series,
    }


@router.get("/volume-growth/{array_name}/{volume_name:path}")
async def get_volume_growth(
    array_name: str,
    volume_name: str,
    days: int = Query(default=90, ge=1, le=365),
):
    """
    Per-volume capacity growth/decline trend over the trailing window.
    Backed by volumes_history (one snapshot per collection). volume_name is a
    path param so vendor names containing '/' (Oracle, NetApp svm:vol) work.
    """
    return await run_in_threadpool(_fetch_volume_growth, array_name, volume_name, days)


def _fetch_top_volume_growers(days: int, limit: int, array_name: Optional[str]) -> List[dict]:
    """
    Rank volumes by used-capacity delta over the trailing window.

    For each current volume (volumes_cache) we look up its earliest snapshot inside
    the window and compare used capacity. Positive delta = growth, negative = decline.

    The earliest snapshot is found with a per-volume MIN(collected_at) lookup, which
    both engines answer from the (array_name, volume_name, collected_at) index — a
    few index probes per volume. The previous ROW_NUMBER() OVER (PARTITION BY ...)
    numbered every row in the window (~120 M per 30 days) and timed out on SQL
    Server and Postgres alike. Same result: volumes with no sample in the window
    are skipped, as before.
    """
    cur_filter = " WHERE c.array_name = ?" if array_name else ""
    params = (days,) + ((array_name,) if array_name else ())

    with get_db_cursor() as cursor:
        cursor.execute(
            f"""
            SELECT c.array_name, c.vendor, c.volume_name, c.used,
                   h.used AS start_used, h.collected_at AS start_at
            FROM {SCHEMA}.volumes_cache c WITH (NOLOCK)
            CROSS APPLY (
                SELECT TOP 1 vh.used, vh.collected_at
                FROM {SCHEMA}.volumes_history vh WITH (NOLOCK)
                WHERE vh.array_name = c.array_name AND vh.volume_name = c.volume_name
                  AND vh.collected_at = (
                      SELECT MIN(v2.collected_at)
                      FROM {SCHEMA}.volumes_history v2 WITH (NOLOCK)
                      WHERE v2.array_name = c.array_name AND v2.volume_name = c.volume_name
                        AND v2.collected_at >= DATEADD(DAY, -?, GETDATE()))
            ) h
            {cur_filter}
            """,
            params,
        )
        rows = rows_to_dicts(cursor, cursor.fetchall())

    out: List[dict] = []
    for cur in rows:
        start = {"used": cur.get("start_used"), "collected_at": cur.get("start_at")}
        start_used = float(start.get("used") or 0)
        cur_used = float(cur.get("used") or 0)
        delta = cur_used - start_used
        out.append({
            "array_name": cur["array_name"],
            "vendor": (cur.get("vendor") or "unknown").lower(),
            "volume_name": cur["volume_name"],
            "start_date": iso_utc(start.get("collected_at")),
            "start_used_tb": round(start_used / _TIB, 3),
            "current_used_tb": round(cur_used / _TIB, 3),
            "delta_tb": round(delta / _TIB, 3),
            "delta_pct": round((delta / start_used * 100), 1) if start_used > 0 else None,
        })

    # Sort by absolute change so biggest growers AND decliners surface together.
    out.sort(key=lambda x: -abs(x["delta_tb"]))
    return out[:limit]


@router.get("/top-volume-growers")
async def get_top_volume_growers(
    days: int = Query(default=90, ge=1, le=365),
    limit: int = Query(default=25, ge=1, le=500),
    array_name: Optional[str] = Query(default=None),
):
    """
    Volumes ranked by used-capacity change over the trailing window.
    Optionally scoped to a single array. Sorted by magnitude so the UI can
    split growth vs decline. Backed by volumes_history + volumes_cache.
    """
    rows = await run_in_threadpool(_fetch_top_volume_growers, days, limit, array_name)
    return {"days": days, "array_name": array_name, "count": len(rows), "data": rows}


# ── Excel capacity export ─────────────────────────────────────────────────────


# Keywords used to classify an array's cloud placement from its
# group_label / site / technology inventory fields.
# Cloud / on-prem classification lives in services/array_lifecycle (the EOL rule needs it).
_classify_cloud = array_lifecycle.classify_cloud


def _fetch_array_capacity_rows() -> List[dict]:
    """
    One row per array combining live capacity (metrics_current) with inventory
    (managed_arrays), enriched with derived cloud_type / csp classification.

    Same membership as the dashboard (services/fleet_scope): no disabled arrays,
    one identity per NetApp cluster. Each row carries `data_status`; the summary
    sheets only total `reporting` rows, like fleet-stats.
    """
    sql = f"""
        SELECT
            mc.array_name,
            COALESCE(ma.vendor, mc.vendor, 'unknown')          AS vendor,
            COALESCE(NULLIF(ma.group_label, ''), 'Unassigned') AS group_label,
            ma.site,
            ma.technology,
            ma.model,
            mc.array_status,
            CAST(mc.capacity_total AS FLOAT)                   AS capacity_total,
            CAST(mc.capacity_used  AS FLOAT)                   AS capacity_used,
            mc.capacity_used_pct,
            mc.data_reduction,
            mc.collected_at
        FROM {SCHEMA}.metrics_current mc WITH (NOLOCK)
        LEFT JOIN {SCHEMA}.managed_arrays ma WITH (NOLOCK)
            ON ma.array_name = mc.array_name
        WHERE ISNULL(ma.enabled, 1) = 1
        ORDER BY mc.array_name
    """
    scope = fleet_scope.load_scope()
    with get_db_cursor() as cursor:
        cursor.execute(sql)
        rows = rows_to_dicts(cursor, cursor.fetchall())

    out: List[dict] = []
    for r in rows:
        if not scope.is_member(r.get("array_name")):
            continue
        total = float(r.get("capacity_total") or 0)
        used = float(r.get("capacity_used") or 0)
        free = max(total - used, 0.0)
        cloud_type, csp = _classify_cloud(
            r.get("group_label"), r.get("site"), r.get("technology")
        )
        eol = scope.eol(r.get("array_name"))
        st = scope.get(r.get("array_name"))
        counted = array_lifecycle.counted_usable(total, used, eol)
        out.append({
            "array_name": r.get("array_name"),
            "vendor": (r.get("vendor") or "unknown").lower(),
            "cloud_type": cloud_type,
            "csp": csp,
            "group_label": r.get("group_label"),
            "site": r.get("site") or "",
            "location": r.get("site") or r.get("group_label") or "",
            "model": r.get("model") or "",
            "status": r.get("array_status") or "",
            "usable_tb": round(total / _TIB, 2),
            "used_tb": round(used / _TIB, 2),
            "free_tb": round(free / _TIB, 2),
            "utilization_pct": round((used / total * 100), 1) if total > 0 else 0.0,
            "effective_usable_tb": round(capacity_policy.effective_usable(total) / _TIB, 2),
            "effective_utilization_pct": _round1(capacity_policy.effective_util_pct(used, total)) if total > 0 else 0.0,
            "data_reduction": round(float(r["data_reduction"]), 2) if r.get("data_reduction") is not None else None,
            "data_status": scope.row_status(r.get("array_name"), r.get("collected_at")),
            "collected_at": iso_utc(r.get("collected_at")) or "",
            # end-of-life rule (services/array_lifecycle): what the array adds to totals
            "eol": eol,
            "lifecycle": array_lifecycle.LABELS.get(eol, "Active"),
            "eosl_date": (st.eosl_date if st else None) or "",
            "counted_usable_tb": round(counted / _TIB, 2),
            "exempt_tb": round(used / _TIB, 2) if eol else 0.0,
        })
    return out


def _add_effective(a: dict) -> None:
    """Capacity-policy columns for an export summary row (TiB in, TiB out).
    usable_tb is counted usable; exempt_tb is end-of-life arrays' used (no reserve)."""
    a["effective_usable_tb"] = round(capacity_policy.effective_usable(a["usable_tb"], a.get("exempt_tb", 0.0)), 2)
    pct = capacity_policy.effective_util_pct(a["used_tb"], a["usable_tb"], a.get("exempt_tb", 0.0))
    a["effective_utilization_pct"] = round(pct, 1) if pct is not None else 0.0


def _blank_summary() -> dict:
    return {"arrays": 0, "eol_arrays": 0, "usable_tb": 0.0, "used_tb": 0.0, "free_tb": 0.0,
            "exempt_tb": 0.0, "eol_excluded_tb": 0.0}


def _add_summary(a: dict, r: dict) -> None:
    """Add one per-array export row to a summary: counted usable (end-of-life
    arrays: used only), so free and utilisation follow the EOL rule."""
    a["arrays"] += 1
    a["usable_tb"] += r["counted_usable_tb"]
    a["used_tb"] += r["used_tb"]
    a["free_tb"] += max(r["counted_usable_tb"] - r["used_tb"], 0.0)
    if r.get("eol"):
        a["eol_arrays"] += 1
        a["exempt_tb"] += r["exempt_tb"]
        a["eol_excluded_tb"] += max(r["usable_tb"] - r["counted_usable_tb"], 0.0)


def _summarize(rows: List[dict], *keys: str) -> List[dict]:
    """Group rows by one or more keys, summing capacity. Returns sorted list of dicts.
    Only arrays reported within the freshness window are totalled. Text keys group
    case-insensitively (first spelling seen is shown); blanks become "Unknown"."""
    agg: dict = {}
    for r in rows:
        if r.get("data_status") != fleet_scope.REPORTING:
            continue
        vals = [str(r.get(k) or "").strip() or "Unknown" for k in keys]
        a = agg.setdefault(tuple(v.lower() for v in vals),
                           {**dict(zip(keys, vals)), **_blank_summary()})
        _add_summary(a, r)
    for a in agg.values():
        a["usable_tb"] = round(a["usable_tb"], 2)
        a["used_tb"] = round(a["used_tb"], 2)
        a["free_tb"] = round(a["free_tb"], 2)
        a["eol_excluded_tb"] = round(a["eol_excluded_tb"], 2)
        a["utilization_pct"] = round((a["used_tb"] / a["usable_tb"] * 100), 1) if a["usable_tb"] > 0 else 0.0
        _add_effective(a)
    return sorted(agg.values(), key=lambda x: -x["usable_tb"])


def _build_capacity_workbook() -> bytes:
    """Build a multi-sheet .xlsx capacity report and return the bytes."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    rows = _fetch_array_capacity_rows()
    _EFF_LABEL = f"Effective usable (TiB, -{capacity_policy.reserve_pct():g}%)"
    eol_rows = [r for r in rows if r.get("eol") and r.get("data_status") == fleet_scope.REPORTING]
    _EOL_NOTE = (
        "End-of-life arrays (on-prem past EOSL, or marked Phasing out) count only their used "
        "capacity in totals: " + (f"{len(eol_rows)} array(s), "
        f"{sum(r['usable_tb'] - r['counted_usable_tb'] for r in eol_rows):,.2f} TiB of free space left out."
        if eol_rows else "none right now."))

    header_fill = PatternFill("solid", fgColor="1F2937")
    header_font = Font(color="FFFFFF", bold=True)
    title_font = Font(bold=True, size=13)

    wb = Workbook()

    def _write_sheet(ws, columns: List[tuple], data: List[dict], title: str):
        ws.cell(row=1, column=1, value=title).font = title_font
        # header row (row 3)
        for ci, (field, label, _w) in enumerate(columns, start=1):
            c = ws.cell(row=3, column=ci, value=label)
            c.fill = header_fill
            c.font = header_font
            c.alignment = Alignment(horizontal="center")
        # data rows
        for ri, row in enumerate(data, start=4):
            for ci, (field, _label, _w) in enumerate(columns, start=1):
                ws.cell(row=ri, column=ci, value=row.get(field))
        # column widths + freeze header
        for ci, (_f, _l, w) in enumerate(columns, start=1):
            ws.column_dimensions[get_column_letter(ci)].width = w
        ws.freeze_panes = "A4"
        # Excel filter / sort dropdowns on the header row
        ws.auto_filter.ref = f"A3:{get_column_letter(len(columns))}{max(3 + len(data), 4)}"
        ws.cell(row=2, column=1, value=_EOL_NOTE).font = Font(italic=True, color="6B7280")

    # Sheet 1: per-array detail
    ws1 = wb.active
    ws1.title = "Arrays"
    _write_sheet(ws1, [
        ("array_name", "Array", 26),
        ("vendor", "Vendor", 12),
        ("cloud_type", "Cloud Type", 12),
        ("csp", "CSP", 12),
        ("group_label", "Group", 20),
        ("site", "Site", 18),
        ("model", "Model", 18),
        ("status", "Status", 12),
        ("lifecycle", "Lifecycle", 20),
        ("eosl_date", "EOSL date", 12),
        ("usable_tb", "Usable (TiB, vendor)", 18),
        ("counted_usable_tb", "Counted usable (TiB)", 19),
        ("used_tb", "Used (TiB)", 12),
        ("free_tb", "Free (TiB)", 12),
        ("utilization_pct", "Util % (vendor)", 14),
        ("effective_usable_tb", _EFF_LABEL, 20),
        ("effective_utilization_pct", "Util % (effective)", 16),
        ("data_reduction", "Data Reduction", 14),
        ("data_status", "Data", 11),
        ("collected_at", "Collected At (UTC)", 24),
    ], rows, f"ORBITS Capacity (TiB) — Per Array  ({len(rows)} arrays; "
             f"totals count only arrays reported in the last {settings.fleet_freshness_hours:g} h)")

    summary_cols_base = [
        ("arrays", "Arrays", 10),
        ("eol_arrays", "End-of-life arrays", 17),
        ("usable_tb", "Usable counted (TiB)", 19),
        ("used_tb", "Used (TiB)", 12),
        ("free_tb", "Free (TiB)", 12),
        ("eol_excluded_tb", "EOL free left out (TiB)", 21),
        ("utilization_pct", "Util % (counted)", 15),
        ("effective_usable_tb", _EFF_LABEL, 20),
        ("effective_utilization_pct", "Util % (effective)", 16),
    ]

    # Sheet 2: by cloud type (On-Prem vs Cloud)
    _write_sheet(
        wb.create_sheet("By Cloud Type"),
        [("cloud_type", "Cloud Type", 16)] + summary_cols_base,
        _summarize(rows, "cloud_type"),
        "Capacity by Cloud Type (On-Prem vs Cloud), TiB",
    )

    # Sheet 3: by CSP
    _write_sheet(
        wb.create_sheet("By CSP"),
        [("csp", "CSP", 16)] + summary_cols_base,
        _summarize(rows, "csp"),
        "Capacity by Cloud Provider (CSP), TiB",
    )

    # Sheet 4: by vendor
    _write_sheet(
        wb.create_sheet("By Vendor"),
        [("vendor", "Vendor", 16)] + summary_cols_base,
        _summarize(rows, "vendor"),
        "Capacity by Platform (Vendor), TiB",
    )

    # Sheet 5: by group
    _write_sheet(
        wb.create_sheet("By Group"),
        [("group_label", "Group", 24)] + summary_cols_base,
        _summarize(rows, "group_label"),
        "Capacity by Group / Cloud Label, TiB",
    )

    # Sheet 6: vendor × CSP pivot
    _write_sheet(
        wb.create_sheet("Vendor x CSP"),
        [("vendor", "Vendor", 16), ("csp", "CSP", 14)] + summary_cols_base,
        _summarize(rows, "vendor", "csp"),
        "Capacity by Vendor × CSP, TiB",
    )

    # Sheet 7: by model (vendor shown alongside: model names are vendor-specific)
    _write_sheet(
        wb.create_sheet("By Model"),
        [("vendor", "Vendor", 12), ("model", "Model", 22)] + summary_cols_base,
        _summarize(rows, "vendor", "model"),
        "Capacity by Model, TiB",
    )

    # Sheet 8: model × location (site / data centre)
    _write_sheet(
        wb.create_sheet("Model x Location"),
        [("vendor", "Vendor", 12), ("model", "Model", 22), ("location", "Location", 20)] + summary_cols_base,
        _summarize(rows, "vendor", "model", "location"),
        "Capacity by Model × Location (site), TiB",
    )

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue()


@router.get("/capacity-export.xlsx")
async def export_capacity_xlsx():
    """
    Download a multi-sheet Excel capacity report: per-array detail plus
    summaries by cloud type (On-Prem vs Cloud), CSP, vendor, group, and
    a vendor×CSP pivot.
    """
    data = await run_in_threadpool(_build_capacity_workbook)
    fname = f"usm_capacity_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )




# ---------------------------------------------------------------------------
# Fleet overview — one per-array row with derived CSP / DC / technology plus
# capacity, host/volume counts and active-alert count. Drives the interactive
# Fleet dashboard, which does all slicing/aggregation client-side (like the
# capacity explorer). One join, NOLOCK, 60s TTL cache.
# ---------------------------------------------------------------------------
def _fleet_csp(group: str) -> str:
    g = group or ""
    if g.startswith("Cloud-AWS"):
        return "AWS"
    if g.startswith("Cloud-AZU"):
        return "Azure"
    if g.startswith("Cloud-GCP"):
        return "GCP"
    return "On-Prem"


def _fleet_dc(group: str) -> str:
    g = group or "Unknown"
    if g.startswith("Cloud-"):
        parts = g.replace("Cloud-", "").split("-")
        return "-".join(parts[:2]) if len(parts) >= 2 else parts[0]
    return g


_FLEET_TECH = {"Block": "Block", "NAS": "File", "Object": "Object"}

_fleet_overview_cache: dict = {}
_FLEET_OVERVIEW_TTL = 60


@router.get("/fleet-overview")
async def get_fleet_overview():
    """Per-array inventory + capacity + counts for the Fleet dashboard.

    One row per fleet member (services/fleet_scope): disabled arrays and duplicate
    NetApp cluster identities are left out. `status` is reporting | stale | never;
    only `reporting` rows belong in capacity totals (stale rows keep their last
    known capacity for display; never-collected rows have none)."""
    hit = _fleet_overview_cache.get("data")
    if hit and (_time.time() - hit[0]) < _FLEET_OVERVIEW_TTL:
        return hit[1]
    rows = await run_in_threadpool(_fetch_fleet_overview)
    payload = {"count": len(rows), "arrays": rows,
               "capacity_reserve_pct": capacity_policy.reserve_pct()}
    _fleet_overview_cache["data"] = (_time.time(), payload)
    return payload


def _fetch_fleet_overview() -> List[dict]:
    scope = fleet_scope.load_scope()
    with get_db_cursor() as cursor:
        cursor.execute(
            f"""
            SELECT ma.array_name, ma.vendor, ma.group_label, ma.technology, ma.category, ma.model,
                   mc.capacity_total, mc.capacity_used, mc.capacity_used_pct, mc.data_reduction,
                   mc.collected_at,
                   ISNULL(al.cnt,0) AS alerts, ISNULL(v.cnt,0) AS vols, ISNULL(h.cnt,0) AS hosts
            FROM {SCHEMA}.managed_arrays ma WITH (NOLOCK)
            LEFT JOIN {SCHEMA}.metrics_current mc WITH (NOLOCK) ON mc.array_name = ma.array_name
            LEFT JOIN (SELECT array_name, COUNT(*) cnt FROM {fleet_scope.open_alert_groups_sql()} ag
                       GROUP BY array_name) al ON al.array_name = ma.array_name
            LEFT JOIN (SELECT array_name, COUNT(*) cnt FROM {SCHEMA}.volumes_cache WITH (NOLOCK)
                       GROUP BY array_name) v ON v.array_name = ma.array_name
            LEFT JOIN (SELECT array_name, COUNT(*) cnt FROM {SCHEMA}.hosts_cache WITH (NOLOCK)
                       GROUP BY array_name) h ON h.array_name = ma.array_name
            WHERE ma.enabled = 1
            ORDER BY ma.vendor, ma.array_name
            """
        )
        out = []
        for r in rows_to_dicts(cursor, cursor.fetchall()):
            status = (scope.row_status(r.get("array_name"), r.get("collected_at"))
                      if r.get("collected_at") else scope.status(r.get("array_name")))
            if status not in fleet_scope.MEMBER_STATES:
                continue
            g = r.get("group_label")
            eol = scope.eol(r.get("array_name"))
            total, used = r.get("capacity_total"), r.get("capacity_used")
            out.append({
                "name": r.get("array_name"),
                "status": status,
                "collected_at": r.get("collected_at"),
                "vendor": r.get("vendor"),
                "group": g,
                "csp": _fleet_csp(g),
                "dc": _fleet_dc(g),
                "tech": _FLEET_TECH.get(r.get("technology"), "Unknown"),
                "category": r.get("category"),
                "model": r.get("model"),
                "cap_total": int(r["capacity_total"]) if r.get("capacity_total") is not None else 0,
                "cap_used": int(r["capacity_used"]) if r.get("capacity_used") is not None else 0,
                "used_pct": round(float(r["capacity_used_pct"]), 1) if r.get("capacity_used_pct") is not None else None,
                # what this array adds to capacity totals: end-of-life arrays
                # (services/array_lifecycle) add their used capacity only
                "eol": eol,
                "eosl_date": (scope.get(r.get("array_name")).eosl_date
                              if scope.get(r.get("array_name")) else None),
                "cap_counted": int(array_lifecycle.counted_usable(total, used, eol)) if total is not None else 0,
                # capacity policy: counted usable less the reserve (bytes; EOL = used, no reserve)
                "cap_effective": (int(used or 0) if eol else int(capacity_policy.effective_usable(total)))
                if total is not None else 0,
                "effective_util_pct": _round1(capacity_policy.array_effective_util_pct(
                    r.get("capacity_used"), r.get("capacity_total"), r.get("capacity_used_pct"))),
                "dr": round(float(r["data_reduction"]), 2) if r.get("data_reduction") is not None else None,
                "alerts": int(r.get("alerts") or 0),
                "vols": int(r.get("vols") or 0),
                "hosts": int(r.get("hosts") or 0),
            })
        return out


@router.get("/long-history")
async def long_history(array: Optional[str] = Query(None, max_length=128)):
    """Month-end usable / used capacity since 2020 (storage-ops platform's daily pool
    capacity, calibrated to ORBITS per array): the fleet, or one array with ?array=."""
    from fastapi import HTTPException
    from app.services import capacity_long_history
    if not is_postgres():
        raise HTTPException(503, "Capacity history since 2020 needs the Postgres database (DB_ENGINE=postgres)")
    try:
        return await run_in_threadpool(capacity_long_history.view, array)
    except Exception as e:
        raise HTTPException(502, f"Capacity history query failed: {type(e).__name__}: {str(e)[:200]}")
