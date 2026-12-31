"""
Host paths API: is every host that has storage mapped reaching its array redundantly?
Plus Hitachi pool subscription (thin provisioning).

  GET /paths/summary   counts per level and per array, Hitachi pools (Overview, sidebar,
                       Fleet panel)
  GET /paths           every rated host (worst first) with its CMDB context, and the pools

Sources (read-only; loaded daily by the storage-ops collection platform, Postgres only):
  stormart.pure_dim_host                 Pure's own per-host verdict:
                                         port_connectivity_status / _details
  stormart.hitachi_bridge_host_group_wwn WWNs registered in each Hitachi host group (per port)
  stormart.hitachi_dim_port_login        which of those WWNs are logged in to the port
  stormart.hitachi_bridge_host_group_lun LUNs mapped to each host group
  stormart.hitachi_fact_pool_capacity    pool capacity and subscription (daily)
  stormart.hitachi_dim_pool              pool thresholds and subscription limit
  ORBITS hosts_cache / host_groups_cache volumes mapped to each Pure host

Levels, for hosts that have volumes mapped (hosts with none are only counted):
  critical       one path only: Pure "Single Controller", or a Hitachi host logged in
                 through a single port. Live, and one failure cuts it off.
  warning        degraded but still redundant: Pure "Uneven" / "Unused Port", or a
                 Hitachi host with some registered WWNs not logged in.
  not_connected  volumes mapped but no path at all (Pure "None", Hitachi: no WWN logged
                 in). Usually a host that is off, a standby, or a stale definition (e.g.
                 a scaled-away Kubernetes node): a cleanup / reclaim list, not an outage.

A Hitachi host is its host-group name on one array, across all the ports it is defined on.
A pool is Critical at HITACHI_POOL_SUB_CRIT_PCT subscribed (of its logical capacity, i.e.
after data reduction) or at its utilisation threshold 2; Warning at
HITACHI_POOL_SUB_WARN_PCT or threshold 1.
"""

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.paths")
router = APIRouter(prefix="/paths", tags=["paths"])

TIB = 1024 ** 4
CACHE_TTL_S = 15 * 60
LEVEL_ORDER = {"critical": 0, "warning": 1, "not_connected": 2}

_cache: Dict[str, tuple] = {}
_lock = threading.Lock()

PURE_SQL = """
SELECT target_key, host_name, host_group_name, port_connectivity_status, port_connectivity_details,
       coalesce(cardinality(wwns), 0), coalesce(cardinality(iqns), 0), coalesce(cardinality(nqns), 0),
       collected_at
FROM stormart.pure_dim_host
WHERE is_current AND NOT is_deleted
"""
HITACHI_SQL = """
SELECT b.target_key, b.host_group_name,
       count(*)                                                AS wwns,
       count(*) FILTER (WHERE l.is_logged_in)                  AS logged_in,
       count(DISTINCT b.port_id)                               AS ports,
       count(DISTINCT b.port_id) FILTER (WHERE l.is_logged_in) AS ports_logged_in,
       array_agg(DISTINCT b.port_id ORDER BY b.port_id)        AS port_ids,
       max(b.collected_at)                                     AS collected_at
FROM stormart.hitachi_bridge_host_group_wwn b
LEFT JOIN stormart.hitachi_dim_port_login l
       ON l.target_key = b.target_key AND l.port_id = b.port_id
      AND upper(l.login_wwn) = upper(b.wwn) AND NOT l.is_deleted
WHERE b.is_current AND NOT b.is_deleted AND coalesce(b.host_group_name, '') <> ''
GROUP BY b.target_key, b.host_group_name
"""
HITACHI_LUN_SQL = """
SELECT target_key, host_group_name, count(DISTINCT volume_id)
FROM stormart.hitachi_bridge_host_group_lun
WHERE is_current AND NOT is_deleted
GROUP BY target_key, host_group_name
"""
POOL_SQL = """
WITH f AS (
  SELECT DISTINCT ON (target_key, pool_id) *
  FROM stormart.hitachi_fact_pool_capacity
  WHERE snapshot_date >= CURRENT_DATE - 7
  ORDER BY target_key, pool_id, snapshot_date DESC, collected_at DESC
), b AS (
  SELECT DISTINCT ON (target_key, pool_id) target_key, pool_id, used_subscription_pct, snapshot_date
  FROM stormart.hitachi_fact_pool_capacity
  WHERE snapshot_date BETWEEN CURRENT_DATE - 37 AND CURRENT_DATE - 23
  ORDER BY target_key, pool_id, snapshot_date
)
SELECT f.target_key, f.pool_id, f.label, f.status, f.capacity_bytes, f.used_bytes,
       f.logical_capacity_bytes, f.used_logical_bytes, f.used_subscribed_bytes, f.used_subscription_pct,
       f.data_reduction_rate, f.snapshot_date,
       p.utilization_threshold1, p.utilization_threshold2, p.subscription_limit_unlimited, p.subscription_limit_pct,
       b.used_subscription_pct, b.snapshot_date
FROM f
LEFT JOIN stormart.hitachi_dim_pool p
       ON p.target_key = f.target_key AND p.pool_id = f.pool_id AND p.is_current AND NOT p.is_deleted
LEFT JOIN b ON b.target_key = f.target_key AND b.pool_id = f.pool_id
"""


def _aware(ts):
    return None if ts is None else (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc))


def _tb(v) -> Optional[float]:
    return None if v is None else round(float(v) / TIB, 3)


def _json_list(v) -> list:
    if not v:
        return []
    try:
        out = json.loads(v) if isinstance(v, str) else v
        return out if isinstance(out, list) else []
    except Exception:
        return []


def rate_pure(status: Optional[str], details: Optional[str]) -> Optional[tuple]:
    """(level, issue, reason) from Pure's verdict; None when the host is fine."""
    d = (details or "").strip().lower()
    s = (status or "").strip().lower()
    if s == "healthy" or d == "redundant":
        return None
    if d == "none":
        return ("not_connected", "no_paths", "No paths: the host is not logged in to the array")
    if d == "single controller":
        return ("critical", "single_controller", "Paths to one controller only")
    if d == "uneven":
        return ("warning", "uneven", "Paths are uneven across the controllers")
    if d == "unused port":
        return ("warning", "unused_port", "Some of the host's initiator ports have no path")
    if s in ("critical", "unhealthy"):
        return ("warning", "other", f"Pure reports {s}{f' ({details})' if details else ''}")
    return None


def rate_hitachi(wwns: int, logged_in: int, ports: int, ports_logged_in: int) -> Optional[tuple]:
    if logged_in == 0:
        return ("not_connected", "no_paths",
                f"No path: none of its {wwns} registered WWN{'s' if wwns != 1 else ''} is logged in")
    if ports_logged_in <= 1:
        if ports <= 1:
            return ("critical", "single_port", "Defined on one array port only")
        return ("critical", "single_port", f"Logged in through 1 of its {ports} ports")
    if logged_in < wwns:
        return ("warning", "partial", f"{logged_in} of {wwns} WWN paths logged in, on {ports_logged_in} of {ports} ports")
    return None


def rate_pool(sub_pct: Optional[float], used_pct: Optional[float], t1, t2, st) -> tuple:
    """(level, reason) for a Hitachi pool."""
    if sub_pct is not None and sub_pct >= st.hitachi_pool_sub_crit_pct:
        return "critical", f"{sub_pct:.0f}% subscribed: thin volumes can outgrow the pool"
    if used_pct is not None and t2 and used_pct >= t2:
        return "critical", f"{used_pct:.0f}% used, past its {t2}% threshold"
    if sub_pct is not None and sub_pct >= st.hitachi_pool_sub_warn_pct:
        return "warning", f"{sub_pct:.0f}% subscribed"
    if used_pct is not None and t1 and used_pct >= t1:
        return "warning", f"{used_pct:.0f}% used, past its {t1}% threshold"
    return "healthy", f"{sub_pct:.0f}% subscribed" if sub_pct is not None else "Healthy"


def _collect() -> dict:
    st = get_settings()
    now = datetime.now(timezone.utc)
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, enabled FROM {st.db_schema}.managed_arrays")
        arrays = {str(n).lower(): n for n, e in cur.fetchall() if e}
        cur.execute(f"SELECT array_name, host_name, host_group, volumes FROM {st.db_schema}.hosts_cache "
                    f"WHERE LOWER(vendor) = 'pure'")
        host_rows = cur.fetchall()
        cur.execute(f"SELECT array_name, hgroup_name, volumes FROM {st.db_schema}.host_groups_cache")
        group_rows = cur.fetchall()

    def run(sql: str):
        with get_db_cursor() as cur:
            cur.execute_native(sql)
            return cur.fetchall()

    def orbits_name(tk: str) -> str:
        key = tk.split(":", 1)[-1]
        return arrays.get(key.lower(), key)

    group_vols = {(str(a).lower(), g): set(_json_list(v)) for a, g, v in group_rows}
    pure_vols: Dict[tuple, int] = {}
    for a, h, g, v in host_rows:
        vols = set(_json_list(v)) | group_vols.get((str(a).lower(), g), set())
        pure_vols[(str(a).lower(), h)] = len(vols)

    items: List[dict] = []
    counts = {"critical": 0, "warning": 0, "not_connected": 0, "healthy": 0, "no_volumes": 0}
    sources: Dict[str, str] = {}
    collected: Dict[str, Optional[str]] = {}

    def add(vendor, tk, host, verdict, volumes, extra, col):
        if not volumes:
            counts["no_volumes"] += 1
            return
        if verdict is None:
            counts["healthy"] += 1
            return
        level, issue, reason = verdict
        counts[level] += 1
        items.append({"vendor": vendor, "key": tk, "array_name": orbits_name(tk), "host_name": host,
                      "level": level, "issue": issue, "reason": reason, "volumes": volumes,
                      "collected_at": iso_utc(_aware(col)), **extra})

    try:
        latest = None
        for tk, host, hg, status, details, nw, ni, nn, col in run(PURE_SQL):
            arr = tk.split(":", 1)[-1].lower()
            vols = pure_vols.get((arr, host))
            if vols is None:              # not in ORBITS' host list: count it only if Pure rates it
                vols = 0
            proto = "FC" if nw else "iSCSI" if ni else "NVMe" if nn else None
            add("pure", tk, host, rate_pure(status, details), vols,
                {"host_group": hg or None, "protocol": proto, "pure_status": status, "pure_details": details}, col)
            latest = max(filter(None, [latest, _aware(col)]), default=None)
        sources["pure"] = "ok"
        collected["pure"] = iso_utc(latest)
    except Exception as e:
        logger.warning(f"Pure host paths unavailable: {e}")
        sources["pure"] = "unavailable"

    try:
        luns = {(tk, hg): n for tk, hg, n in run(HITACHI_LUN_SQL)}
        latest = None
        for tk, hg, wwns, li, ports, pli, port_ids, col in run(HITACHI_SQL):
            add("hitachi", tk, hg, rate_hitachi(int(wwns), int(li), int(ports), int(pli)), int(luns.get((tk, hg), 0)),
                {"wwns": int(wwns), "logged_in": int(li), "ports": int(ports), "ports_logged_in": int(pli),
                 "port_ids": list(port_ids or []), "protocol": "FC"}, col)
            latest = max(filter(None, [latest, _aware(col)]), default=None)
        sources["hitachi"] = "ok"
        collected["hitachi"] = iso_utc(latest)
    except Exception as e:
        logger.warning(f"Hitachi host paths unavailable: {e}")
        sources["hitachi"] = "unavailable"

    pools: List[dict] = []
    try:
        for (tk, pid, label, status, cap, used, lcap, lused, sub_b, sub_pct, drr, snap,
             t1, t2, unlimited, limit, base_pct, base_date) in run(POOL_SQL):
            used_pct = round(float(used) / float(cap) * 100, 1) if cap else None
            phys_sub = round(float(sub_b) / float(cap) * 100, 1) if cap and sub_b is not None else None
            sub = float(sub_pct) if sub_pct is not None else None
            level, reason = rate_pool(sub, used_pct, t1, t2, st)
            pools.append({
                "key": tk, "array_name": orbits_name(tk), "pool_id": pid, "label": label, "status": status,
                "capacity_tb": _tb(cap), "used_tb": _tb(used), "used_pct": used_pct,
                "logical_capacity_tb": _tb(lcap), "subscribed_tb": _tb(sub_b),
                "subscription_pct": sub, "physical_subscription_pct": phys_sub,
                "subscription_change_30d": (round(sub - float(base_pct), 1) if sub is not None and base_pct is not None else None),
                "data_reduction": round(float(drr), 2) if drr else None,
                "threshold_warning_pct": t1, "threshold_critical_pct": t2,
                "subscription_limit_pct": None if unlimited else limit,
                "level": level, "reason": reason, "snapshot_date": snap.isoformat() if snap else None,
            })
        sources["hitachi_pools"] = "ok"
    except Exception as e:
        logger.warning(f"Hitachi pool subscription unavailable: {e}")
        sources["hitachi_pools"] = "unavailable"
    pools.sort(key=lambda p: ({"critical": 0, "warning": 1}.get(p["level"], 2), -(p["subscription_pct"] or 0)))

    _attach_cmdb(items)
    items.sort(key=lambda i: (LEVEL_ORDER[i["level"]], not (i.get("cmdb") or {}).get("sox"),
                              -(i["volumes"] or 0), i["array_name"].lower(), i["host_name"].lower()))

    per_array: Dict[str, dict] = {}
    for i in items:
        a = per_array.setdefault(i["array_name"], {"array_name": i["array_name"], "vendor": i["vendor"],
                                                   "critical": 0, "warning": 0, "not_connected": 0})
        a[i["level"]] += 1
    by_vendor: Dict[str, dict] = {}
    for i in items:
        v = by_vendor.setdefault(i["vendor"], {"critical": 0, "warning": 0, "not_connected": 0})
        v[i["level"]] += 1

    return {
        "generated_at": iso_utc(now),
        "counts": counts,
        "sox_at_risk": sum(1 for i in items if i["level"] != "not_connected" and (i.get("cmdb") or {}).get("sox")),
        "by_vendor": by_vendor,
        "arrays": sorted(per_array.values(), key=lambda a: (-a["critical"], -a["warning"], -a["not_connected"], a["array_name"])),
        "items": items,
        "pools": pools,
        "sources": sources,
        "collected_at": collected,
        "thresholds": {"pool_sub_warn_pct": st.hitachi_pool_sub_warn_pct, "pool_sub_crit_pct": st.hitachi_pool_sub_crit_pct},
    }


def _attach_cmdb(items: List[dict]) -> None:
    """Environment, owner team, apps and SOX of each host's server (None = no match)."""
    from app.services import cmdb
    try:
        profiles = cmdb.profiles({k for i in items for k in cmdb.host_keys(i["host_name"])})
    except Exception as e:
        logger.warning(f"CMDB lookup failed (paths shown without it): {e}")
        return
    for i in items:
        p = cmdb.profile_for(i["host_name"], profiles)
        i["cmdb"] = None if p is None else {
            "environment": p.get("environment"), "support_group": p.get("support_group"),
            "apps": p.get("apps", []), "sox": p.get("sox", False), "bia": p.get("bia", False),
            "critical": p.get("critical", False), "decom": cmdb.is_decom(p),
        }


async def _data() -> dict:
    if not is_postgres():
        return {"available": False}
    with _lock:
        hit = _cache.get("all")
    if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
        return hit[1]
    try:
        out = await run_in_threadpool(_collect)
    except Exception as e:
        logger.warning(f"Host paths failed: {e}")
        return {"available": False}
    out["available"] = True
    with _lock:
        _cache["all"] = (time.monotonic(), out)
    return out


@router.get("/summary")
async def paths_summary():
    d = await _data()
    if not d.get("available"):
        return d
    return {k: d[k] for k in ("available", "generated_at", "counts", "sox_at_risk", "by_vendor", "arrays",
                              "pools", "sources", "collected_at", "thresholds")}


@router.get("")
async def paths(level: Optional[str] = Query(None, pattern="^(problems|critical|warning|not_connected|all)$"),
                vendor: Optional[str] = Query(None, max_length=20),
                array: Optional[str] = Query(None, max_length=200)):
    """Rated hosts, worst first (SOX first within a level). Default: critical + warning."""
    d = await _data()
    if not d.get("available"):
        return d
    want = {"critical", "warning"} if level in (None, "problems") else \
        set(LEVEL_ORDER) if level == "all" else {level}
    items = [i for i in d["items"] if i["level"] in want
             and (not vendor or i["vendor"] == vendor.lower())
             and (not array or i["array_name"].lower() == array.lower())]
    return {"available": True, "generated_at": d["generated_at"], "total": len(items), "items": items,
            "pools": d["pools"], "counts": d["counts"], "sources": d["sources"], "thresholds": d["thresholds"]}
