"""
Object storage API: StorageGRID grids, their tenants and buckets.

  GET /object-storage   every grid with its capacity, and every tenant (with its
                        buckets) rated against its quota

Sources (read-only; loaded by the storage-ops collection platform, Postgres only):
  stormart.storagegrid_dim_grid            grid identity, licence (SCD2: current rows)
  stormart.storagegrid_dim_site            site names (SCD2)
  stormart.storagegrid_fact_grid_capacity  daily: total / free space, data, tenants, buckets;
                                           the last GROWTH_DAYS give each grid's fill date
  stormart.storagegrid_fact_node_storage   daily per storage node: objects lost, ILM backlog
  stormart.storagegrid_fact_tenant_usage   hourly per tenant: data, objects, buckets, quota
  stormart.storagegrid_fact_bucket_usage   hourly per bucket: data, objects
  stormart.storagegrid_dim_bucket          bucket versioning / region (SCD2)

The platform covers grids ORBITS does not monitor (Lumen-GP); each grid says whether
it is an enabled ORBITS array. Tenant descriptions are not read: some name people.

A tenant with a quota is Critical at TENANT_QUOTA_CRIT_PCT of it, or when its last
GROWTH_DAYS' trend fills the quota within TENANT_FULL_CRIT_DAYS; Warning at
TENANT_QUOTA_WARN_PCT or full within TENANT_FULL_WARN_DAYS. A tenant without a quota is
not rated. Capacity is in TiB (`_tb`), as everywhere in ORBITS; licensed capacity is the
vendor's decimal TB.
"""

import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.object_storage")
router = APIRouter(prefix="/object-storage", tags=["object-storage"])

TIB = 1024 ** 4
GROWTH_DAYS = 30
MIN_TREND_DAYS = 14
MAX_PROJECTION_DAYS = 730    # a fill date years out is noise, not a forecast
STALE_HOURS = 36
CACHE_TTL_S = 15 * 60
LEVELS = ("critical", "warning", "healthy", "unrated")

_cache: Dict[str, tuple] = {}
_lock = threading.Lock()

GRID_SQL = """
SELECT target_key, name, grid_type, product_version, site_count, node_count, storage_node_count,
       primary_admin_node, license_capacity_tb, license_end, support_end, mgmt_address_used
FROM stormart.storagegrid_dim_grid WHERE is_current AND NOT is_deleted
"""
SITE_SQL = """
SELECT target_key, name FROM stormart.storagegrid_dim_site WHERE is_current AND NOT is_deleted
"""
CAPACITY_SQL = """
SELECT DISTINCT ON (target_key) target_key, total_space_bytes, usable_space_bytes, data_bytes,
       metadata_bytes, metadata_allowed_bytes, tenant_count, bucket_count, legacy_ec_scheme, collected_at
FROM stormart.storagegrid_fact_grid_capacity
WHERE snapshot_date >= CURRENT_DATE - 7
ORDER BY target_key, collected_at DESC
"""
GRID_DAILY_SQL = f"""
SELECT DISTINCT ON (target_key, snapshot_date) target_key, snapshot_date, data_bytes
FROM stormart.storagegrid_fact_grid_capacity
WHERE snapshot_date >= CURRENT_DATE - {GROWTH_DAYS}
ORDER BY target_key, snapshot_date, collected_at DESC
"""
NODE_SQL = """
SELECT target_key, count(*), sum(objects_lost), sum(ilm_awaiting_total_objects), max(collected_at)
FROM (SELECT DISTINCT ON (target_key, node_id) target_key, objects_lost, ilm_awaiting_total_objects, collected_at
      FROM stormart.storagegrid_fact_node_storage
      WHERE snapshot_date >= CURRENT_DATE - 7
      ORDER BY target_key, node_id, collected_at DESC) n
GROUP BY target_key
"""
TENANT_SQL = """
SELECT DISTINCT ON (target_key, account_id) target_key, account_id, tenant_name, data_bytes,
       object_count, bucket_count, quota_object_bytes, calculation_time, collected_at
FROM stormart.storagegrid_fact_tenant_usage
WHERE snapshot_date >= CURRENT_DATE - 7
ORDER BY target_key, account_id, collected_at DESC
"""
TENANT_DAILY_SQL = f"""
SELECT DISTINCT ON (target_key, account_id, snapshot_date) target_key, account_id, snapshot_date, data_bytes
FROM stormart.storagegrid_fact_tenant_usage
WHERE snapshot_date >= CURRENT_DATE - {GROWTH_DAYS}
ORDER BY target_key, account_id, snapshot_date, collected_at DESC
"""
BUCKET_SQL = """
SELECT DISTINCT ON (u.target_key, u.account_id, u.bucket_name) u.target_key, u.account_id, u.bucket_name,
       u.data_bytes, u.object_count, d.versioning_enabled, d.versioning_suspended, d.region, u.collected_at
FROM stormart.storagegrid_fact_bucket_usage u
LEFT JOIN stormart.storagegrid_dim_bucket d
       ON d.target_key = u.target_key AND d.account_id = u.account_id AND d.bucket_name = u.bucket_name
      AND d.is_current AND NOT d.is_deleted
WHERE u.snapshot_date >= CURRENT_DATE - 7
ORDER BY u.target_key, u.account_id, u.bucket_name, u.collected_at DESC
"""
BUCKET_OLD_SQL = f"""
SELECT DISTINCT ON (target_key, account_id, bucket_name) target_key, account_id, bucket_name, snapshot_date, data_bytes
FROM stormart.storagegrid_fact_bucket_usage
WHERE snapshot_date >= CURRENT_DATE - {GROWTH_DAYS}
ORDER BY target_key, account_id, bucket_name, snapshot_date, collected_at
"""


def _tb(v) -> Optional[float]:
    return None if v is None else round(float(v) / TIB, 2)


def _name(s: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def _aware(ts) -> Optional[datetime]:
    if ts is None:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def trend(daily: List[Tuple[date, float]]) -> Tuple[Optional[float], Optional[float]]:
    """(change over the window, least-squares slope per day), in bytes.
    None when fewer than MIN_TREND_DAYS days."""
    pts = sorted((d, float(v)) for d, v in daily if v is not None)
    if len(pts) < MIN_TREND_DAYS:
        return None, None
    d0 = pts[0][0]
    xs = [(d - d0).days for d, _ in pts]
    ys = [v for _, v in pts]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
    return ys[-1] - ys[0], slope


def rate_tenant(used: float, quota: Optional[float], slope: Optional[float], st) -> dict:
    """Level, reason and projected days to a full quota for one tenant (bytes)."""
    if not quota or quota <= 0:
        return {"level": "unrated", "reason": "No quota set", "quota_pct": None, "full_in_days": None}
    pct = used / quota * 100
    full_in = None
    if slope and slope > 0 and used < quota:
        days = (quota - used) / slope
        full_in = round(days) if days <= MAX_PROJECTION_DAYS else None
    elif used >= quota:
        full_in = 0
    # Rounded from the one-decimal quota_pct the UI shows, half up (as JS toFixed), so they agree.
    level, why = "healthy", f"{int(round(pct, 1) + 0.5)}% of quota"
    if pct >= st.tenant_quota_crit_pct or (full_in is not None and full_in <= st.tenant_full_crit_days):
        level = "critical"
    elif pct >= st.tenant_quota_warn_pct or (full_in is not None and full_in <= st.tenant_full_warn_days):
        level = "warning"
    if full_in is not None and level != "healthy" and full_in <= 365:
        why += "; full now" if full_in == 0 else f"; full in about {full_in} days at the {GROWTH_DAYS}-day rate"
    return {"level": level, "reason": why, "quota_pct": round(pct, 1), "full_in_days": full_in}


def _grid_label(name: str, sites: List[str], key: str) -> str:
    """The four single-site grids are all called 'LUMEN'; name them by site."""
    if name and name.upper() != "LUMEN":
        return name
    return " + ".join(s.upper() for s in sorted(sites)) or key


def _collect() -> dict:
    now = datetime.now(timezone.utc)
    st = get_settings()
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, enabled FROM {st.db_schema}.managed_arrays")
        arrays = {str(n).lower(): (n, bool(e)) for n, e in cur.fetchall()}

    def run(sql: str):
        with get_db_cursor() as cur:
            cur.execute_native(sql)
            return cur.fetchall()

    sites: Dict[str, List[str]] = {}
    for tk, sname in run(SITE_SQL):
        sites.setdefault(tk, []).append(sname)
    cap = {r[0]: r for r in run(CAPACITY_SQL)}
    grid_daily: Dict[str, list] = {}
    for tk, d, v in run(GRID_DAILY_SQL):
        grid_daily.setdefault(tk, []).append((d, v))
    nodes = {r[0]: r for r in run(NODE_SQL)}

    grids, labels = [], {}
    for (tk, name, gtype, version, site_count, node_count, sn_count, primary, lic_tb, lic_end, sup_end,
         mgmt) in run(GRID_SQL):
        key = tk.split(":", 1)[-1]
        label = _grid_label(name, sites.get(tk, []), key)
        labels[tk] = label
        c = cap.get(tk)
        n = nodes.get(tk)
        total, free, data = (float(c[1] or 0), float(c[2] or 0), float(c[3] or 0)) if c else (None, None, None)
        mgmt_host = re.sub(r"^https?://", "", mgmt or "").split(".")[0].split(":")[0].lower()
        monitored = next((arrays[h][0] for h in (key, (primary or "").lower(), mgmt_host)
                          if h in arrays and arrays[h][1]), None)
        in_inventory = sorted({arrays[h][0] for h in (key, (primary or "").lower(), mgmt_host) if h in arrays})
        collected = _aware(c[9]) if c else None
        g_growth, g_slope = trend(grid_daily.get(tk, []))
        g_full = None
        if g_slope and g_slope > 0 and free:
            g_days = free / g_slope
            g_full = round(g_days) if g_days <= MAX_PROJECTION_DAYS else None
        grids.append({
            "key": tk, "name": _name(name), "label": label, "grid_type": gtype, "version": (version or "").split("-")[0],
            "sites": sorted(s.upper() for s in sites.get(tk, [])), "site_count": site_count,
            "node_count": node_count, "storage_node_count": sn_count, "primary_admin_node": primary,
            "monitored_as": monitored, "in_inventory": in_inventory,
            "total_tb": _tb(total), "used_tb": _tb(data), "free_tb": _tb(free),
            "used_pct": round(data / total * 100, 1) if total else None,
            "license_tb": float(lic_tb) if lic_tb is not None else None,
            "license_used_pct": round(data / 1e12 / float(lic_tb) * 100, 1) if (lic_tb and data is not None) else None,
            "license_end": lic_end.isoformat() if lic_end else None,
            "support_end": sup_end.isoformat() if sup_end else None,
            "growth_tb": _tb(g_growth), "growth_per_day_tb": round(g_slope / TIB, 3) if g_slope is not None else None,
            "full_in_days": g_full,
            "full_date": (now.date() + timedelta(days=g_full)).isoformat() if g_full is not None else None,
            "ec_scheme": c[8] if c else None,
            "metadata_used_pct": round(float(c[4]) / float(c[5]) * 100, 1) if (c and c[4] is not None and c[5]) else None,
            "tenants": c[6] if c else None, "buckets": c[7] if c else None,
            "objects_lost": int(n[2] or 0) if n else None, "ilm_awaiting": int(n[3] or 0) if n else None,
            "collected_at": iso_utc(collected),
            "stale": collected is None or now - collected > timedelta(hours=STALE_HOURS),
        })

    daily: Dict[tuple, list] = {}
    for tk, acct, d, v in run(TENANT_DAILY_SQL):
        daily.setdefault((tk, acct), []).append((d, v))
    buckets: Dict[tuple, list] = {}
    old = {(tk, acct, b): v for tk, acct, b, _d, v in run(BUCKET_OLD_SQL)}
    for tk, acct, bname, data, objs, ver, ver_susp, region, _col in run(BUCKET_SQL):
        start = old.get((tk, acct, bname))
        buckets.setdefault((tk, acct), []).append({
            "name": bname, "used_tb": _tb(data), "objects": int(objs or 0),
            "versioning": "Suspended" if ver_susp else ("Enabled" if ver else "Off"), "region": region,
            "growth_tb": _tb(float(data or 0) - float(start)) if start is not None and data is not None else None,
        })

    tenants = []
    for tk, acct, tname, data, objs, nb, quota, calc, collected in run(TENANT_SQL):
        used = float(data or 0)
        q = float(quota) if quota else None
        growth, slope = trend(daily.get((tk, acct), []))
        r = rate_tenant(used, q, slope, st)
        bl = sorted(buckets.get((tk, acct), []), key=lambda b: -(b["used_tb"] or 0))
        tenants.append({
            "grid_key": tk, "grid_label": labels.get(tk, tk.split(":", 1)[-1]), "account_id": acct,
            "name": _name(tname), "used_tb": _tb(used), "quota_tb": _tb(q), "objects": int(objs or 0),
            "bucket_count": int(nb or len(bl)), "growth_tb": _tb(growth),
            "growth_per_day_tb": round(slope / TIB, 3) if slope is not None else None,
            "full_date": (now.date() + timedelta(days=r["full_in_days"])).isoformat()
                         if r["full_in_days"] is not None else None,
            "calculated_at": iso_utc(_aware(calc) or _aware(collected)), **r, "buckets": bl,
        })
    tenants.sort(key=lambda t: (LEVELS.index(t["level"]), -(t["quota_pct"] or 0), -(t["used_tb"] or 0)))
    grids.sort(key=lambda g: (g["monitored_as"] is not None, g["label"]))
    counts = {lv: sum(1 for t in tenants if t["level"] == lv) for lv in LEVELS}
    as_of = max((t["calculated_at"] for t in tenants if t["calculated_at"]), default=None)
    return {
        "generated_at": iso_utc(now), "as_of": as_of,
        "thresholds": {"quota_warn_pct": st.tenant_quota_warn_pct, "quota_crit_pct": st.tenant_quota_crit_pct,
                       "full_warn_days": st.tenant_full_warn_days, "full_crit_days": st.tenant_full_crit_days,
                       "growth_days": GROWTH_DAYS},
        "counts": counts, "grids": grids, "tenants": tenants,
    }


@router.get("")
async def object_storage():
    """StorageGRID grids, tenants (worst first) and their buckets."""
    if not is_postgres():
        raise HTTPException(503, "Object storage needs the Postgres database (DB_ENGINE=postgres)")
    now = time.monotonic()
    with _lock:
        hit = _cache.get("all")
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    try:
        data = await run_in_threadpool(_collect)
    except Exception as e:
        raise HTTPException(502, f"Object storage query failed: {type(e).__name__}: {str(e)[:200]}")
    with _lock:
        _cache["all"] = (now, data)
    return data
