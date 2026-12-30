"""
NAS quotas API: how full is every tree quota (qtree / Unity tree) in the fleet?

  GET /quotas/summary   counts per level and per system, worst few (for the Overview,
                        the sidebar and the Fleet panel)
  GET /quotas           the quotas themselves, worst first; filter by level, system and
                        search text; paged

Sources (read-only; loaded daily by the storage-ops collection platform, Postgres only):
  stormart.ontap_fact_quota_report   ONTAP quota report; only type = 'tree' rows are read.
                                     User and group quotas carry user names and are never
                                     read, nor the users / group_name columns.
  stormart.ontap_dim_cluster         management host, to match A400 clusters to ORBITS
  stormart.unity_fact_tree_quota     Dell Unity tree quotas (the description is not read)
  stormart.unity_dim_filesystem      Unity file system names

A quota with a hard limit is Critical at NAS_QUOTA_CRIT_PCT of it (or over it), or when
the last GROWTH_DAYS' change fills it within NAS_QUOTA_FULL_CRIT_DAYS; Warning at
NAS_QUOTA_WARN_PCT or full within NAS_QUOTA_FULL_WARN_DAYS. A file-count limit is rated
the same way. Quotas with only a soft (notification) limit are listed but not rated:
many are token limits far below what the share holds. Quotas with no limit at all and
the volumes' default tree rules (no qtree) are counted, not listed. Capacity in TiB.
"""

import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.quotas")
router = APIRouter(prefix="/quotas", tags=["quotas"])

TIB = 1024 ** 4
GROWTH_DAYS = 30
MIN_TREND_DAYS = 14
MAX_PROJECTION_DAYS = 730
CACHE_TTL_S = 30 * 60
LEVELS = ("critical", "warning", "healthy", "soft")

_cache: Dict[str, tuple] = {}
_lock = threading.Lock()

ONTAP_SQL = """
SELECT DISTINCT ON (target_key, volume_uuid, quota_index)
       target_key, volume_uuid, quota_index, svm_name, volume_name, qtree_name,
       space_hard_limit_bytes, space_soft_limit_bytes, space_used_bytes,
       files_hard_limit, files_used, collected_at
FROM stormart.ontap_fact_quota_report
WHERE type = 'tree' AND snapshot_date >= CURRENT_DATE - 3
ORDER BY target_key, volume_uuid, quota_index, collected_at DESC
"""
ONTAP_BASE_SQL = f"""
SELECT DISTINCT ON (target_key, volume_uuid, quota_index)
       target_key, volume_uuid, quota_index, snapshot_date, space_used_bytes
FROM stormart.ontap_fact_quota_report
WHERE type = 'tree' AND snapshot_date >= CURRENT_DATE - {GROWTH_DAYS}
ORDER BY target_key, volume_uuid, quota_index, snapshot_date, collected_at
"""
CLUSTER_SQL = """
SELECT target_key, cluster_name, mgmt_address_used
FROM stormart.ontap_dim_cluster WHERE is_current AND NOT is_deleted
"""
UNITY_SQL = """
SELECT DISTINCT ON (q.target_key, q.tree_quota_id)
       q.target_key, q.tree_quota_id, q.filesystem_id, f.name, q.path,
       q.hard_limit_bytes, q.soft_limit_bytes, q.size_used_bytes, q.collected_at
FROM stormart.unity_fact_tree_quota q
LEFT JOIN stormart.unity_dim_filesystem f
       ON f.target_key = q.target_key AND f.filesystem_id = q.filesystem_id AND f.is_current AND NOT f.is_deleted
WHERE q.snapshot_date >= CURRENT_DATE - 3
ORDER BY q.target_key, q.tree_quota_id, q.collected_at DESC
"""
UNITY_BASE_SQL = f"""
SELECT DISTINCT ON (target_key, tree_quota_id) target_key, tree_quota_id, snapshot_date, size_used_bytes
FROM stormart.unity_fact_tree_quota
WHERE snapshot_date >= CURRENT_DATE - {GROWTH_DAYS}
ORDER BY target_key, tree_quota_id, snapshot_date, collected_at
"""


def _tb(v) -> Optional[float]:
    return None if v is None else round(float(v) / TIB, 5)


def _aware(ts):
    return None if ts is None else (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc))


def _host(url: Optional[str]) -> str:
    return re.sub(r"^https?://", "", url or "").split("/")[0].split(":")[0].split(".")[0].lower()


def rate(used: float, hard: float, soft: float, files_used: Optional[int], files_hard: Optional[int],
         per_day: Optional[float], st) -> dict:
    """Level, reason, use and projected days to the hard limit for one quota (bytes)."""
    if hard <= 0:
        over = soft > 0 and used >= soft
        return {"level": "soft", "pct": None, "soft_pct": round(used / soft * 100, 1) if soft > 0 else None,
                "full_in_days": None,
                "reason": f"Over its soft limit ({round(used / soft * 100):,}%)" if over else "Soft limit only"}
    pct = round(used / hard * 100, 1)
    files_pct = round(files_used / files_hard * 100, 1) if files_hard and files_used is not None else None
    full_in = None
    if used >= hard:
        full_in = 0
    elif per_day and per_day > 0:
        days = (hard - used) / per_day
        full_in = round(days) if days <= MAX_PROJECTION_DAYS else None
    worst_pct = max(pct, files_pct or 0)
    level = "healthy"
    if worst_pct >= st.nas_quota_crit_pct or (full_in is not None and full_in <= st.nas_quota_full_crit_days):
        level = "critical"
    elif worst_pct >= st.nas_quota_warn_pct or (full_in is not None and full_in <= st.nas_quota_full_warn_days):
        level = "warning"
    shown = int(pct + 0.5)          # half up, as the UI rounds the one-decimal pct
    if used > hard and shown > 100:
        why = f"Over its hard limit ({shown:,}%)"
    elif used >= hard:
        why = "At its hard limit"
    elif files_pct is not None and files_pct > pct and files_pct >= st.nas_quota_warn_pct:
        why = f"{int(files_pct + 0.5)}% of its file limit"
    else:
        why = f"{shown}% of its limit"
    if level != "healthy" and full_in and full_in <= 365:
        why += f"; full in about {full_in} days at the {GROWTH_DAYS}-day rate"
    return {"level": level, "pct": pct, "soft_pct": round(used / soft * 100, 1) if soft > 0 else None,
            "files_pct": files_pct, "full_in_days": full_in, "reason": why}


def _growth(now_used: float, base) -> tuple:
    """(change, per-day rate, days) from the window's first sample; None when too new."""
    if not base:
        return None, None, None
    d0, v0 = base
    days = (datetime.now(timezone.utc).date() - d0).days
    if days < MIN_TREND_DAYS or v0 is None:
        return None, None, None
    change = now_used - float(v0)
    return change, change / days, days


def _collect() -> dict:
    now = datetime.now(timezone.utc)
    st = get_settings()
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, enabled FROM {st.db_schema}.managed_arrays")
        arrays = {str(n).lower(): n for n, e in cur.fetchall() if e}

    def run(sql: str):
        with get_db_cursor() as cur:
            cur.execute_native(sql)
            return cur.fetchall()

    systems: Dict[str, dict] = {}

    def system(tk: str, vendor: str, orbits: List[str]) -> dict:
        s = systems.get(tk)
        if s is None:
            s = systems[tk] = {"key": tk, "name": tk.split(":", 1)[-1], "vendor": vendor,
                               "orbits_array": orbits[0] if orbits else None, "orbits_arrays": orbits,
                               "quotas": 0, "critical": 0, "warning": 0, "soft_over": 0,
                               "not_listed": 0, "collected_at": None}
        return s

    def node_family(name: str) -> str:
        """nadnp01n1-rc and nadnp01n2-rc are the two nodes of one cluster."""
        return re.sub(r"n\d+(?=[^0-9]*$)", "n#", name)

    cluster_arrays: Dict[str, List[str]] = {}
    for tk, cname, mgmt in run(CLUSTER_SQL):
        key, cname, host = tk.split(":", 1)[-1].lower(), (cname or "").lower(), _host(mgmt)
        found = [arrays[k] for k in (key, cname, host) if k in arrays]
        if host in arrays:          # the cluster's other nodes, and an entry under the cluster name
            found += [n for k, n in arrays.items() if node_family(k) == node_family(host)]
        found += [n for k, n in arrays.items() if cname and k.startswith(cname + ".")]
        cluster_arrays[tk] = list(dict.fromkeys(found))

    items: List[dict] = []
    base = {(tk, vu, qi): (d, v) for tk, vu, qi, d, v in run(ONTAP_BASE_SQL)}
    for (tk, vu, qi, svm, vol, qtree, hard, soft, used, fh, fu, col) in run(ONTAP_SQL):
        s = system(tk, "netapp", cluster_arrays.get(tk) or [arrays[k] for k in [tk.split(":", 1)[-1].lower()] if k in arrays])
        hard, soft, used = float(hard or 0), float(soft or 0), float(used or 0)
        col = _aware(col)
        s["collected_at"] = max(filter(None, (s["collected_at"], col)), default=None)
        if not qtree or (hard <= 0 and soft <= 0 and not fh):
            s["not_listed"] += 1        # default tree rule, or tracking only
            continue
        change, per_day, days = _growth(used, base.get((tk, vu, qi)))
        r = rate(used, hard, soft, fu, fh, per_day, st)
        items.append({"id": f"{tk}|{vu}|{qi}", "system": s["name"], "system_key": tk, "vendor": "netapp",
                      "orbits_array": s["orbits_array"], "name": qtree, "container": f"{svm} / {vol}",
                      "used_tb": _tb(used), "hard_tb": _tb(hard) if hard > 0 else None,
                      "soft_tb": _tb(soft) if soft > 0 else None,
                      "files_used": fu, "files_hard": fh or None, "growth_tb": _tb(change),
                      "growth_per_day_tb": _tb(per_day), "growth_days": days, **r})

    ubase = {(tk, qid): (d, v) for tk, qid, d, v in run(UNITY_BASE_SQL)}
    for (tk, qid, fsid, fsname, path, hard, soft, used, col) in run(UNITY_SQL):
        s = system(tk, "dell", [arrays[k] for k in [tk.split(":", 1)[-1].lower()] if k in arrays])
        hard, soft, used = float(hard or 0), float(soft or 0), float(used or 0)
        col = _aware(col)
        s["collected_at"] = max(filter(None, (s["collected_at"], col)), default=None)
        if hard <= 0 and soft <= 0:
            s["not_listed"] += 1
            continue
        change, per_day, days = _growth(used, ubase.get((tk, qid)))
        r = rate(used, hard, soft, None, None, per_day, st)
        items.append({"id": f"{tk}|{qid}", "system": s["name"], "system_key": tk, "vendor": "dell",
                      "orbits_array": s["orbits_array"], "name": path or qid, "container": fsname or fsid,
                      "used_tb": _tb(used), "hard_tb": _tb(hard) if hard > 0 else None,
                      "soft_tb": _tb(soft) if soft > 0 else None, "files_used": None, "files_hard": None,
                      "growth_tb": _tb(change), "growth_per_day_tb": _tb(per_day), "growth_days": days, **r})

    for it in items:
        s = systems[it["system_key"]]
        s["quotas"] += 1
        if it["level"] in ("critical", "warning"):
            s[it["level"]] += 1
        elif it["level"] == "soft" and it["reason"].startswith("Over"):
            s["soft_over"] += 1
        it["full_date"] = (now.date() + timedelta(days=it["full_in_days"])).isoformat() \
            if it.get("full_in_days") is not None else None
    items.sort(key=lambda i: (LEVELS.index(i["level"]), -(i["pct"] if i["pct"] is not None else (i["soft_pct"] or 0) / 1000)))
    for s in systems.values():
        s["collected_at"] = iso_utc(s["collected_at"])
    counts = {lv: sum(1 for i in items if i["level"] == lv) for lv in LEVELS}
    counts["soft_over"] = sum(1 for i in items if i["level"] == "soft" and i["reason"].startswith("Over"))
    counts["not_listed"] = sum(s["not_listed"] for s in systems.values())
    return {
        "generated_at": iso_utc(now),
        "thresholds": {"warn_pct": st.nas_quota_warn_pct, "crit_pct": st.nas_quota_crit_pct,
                       "full_warn_days": st.nas_quota_full_warn_days, "full_crit_days": st.nas_quota_full_crit_days,
                       "growth_days": GROWTH_DAYS},
        "counts": counts,
        "systems": sorted(systems.values(), key=lambda s: (-s["critical"], -s["warning"], s["name"])),
        "items": items,
    }


async def _data() -> dict:
    if not is_postgres():
        raise HTTPException(503, "NAS quotas need the Postgres database (DB_ENGINE=postgres)")
    now = time.monotonic()
    with _lock:
        hit = _cache.get("all")
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    try:
        data = await run_in_threadpool(_collect)
    except Exception as e:
        raise HTTPException(502, f"Quota query failed: {type(e).__name__}: {str(e)[:200]}")
    with _lock:
        _cache["all"] = (now, data)
    return data


@router.get("/summary")
async def quota_summary():
    """Counts per level and per system, and the worst few quotas."""
    d = await _data()
    worst = [i for i in d["items"] if i["level"] in ("critical", "warning")][:5]
    filling = sorted((i for i in d["items"] if i.get("full_in_days")), key=lambda i: i["full_in_days"])
    return {k: d[k] for k in ("generated_at", "thresholds", "counts", "systems")} | \
        {"worst": worst, "soonest": filling[0] if filling else None}


@router.get("")
async def quotas(level: Optional[str] = Query(None, pattern="^(problems|critical|warning|healthy|soft|limited)$"),
                 system: Optional[str] = Query(None, max_length=128),
                 q: Optional[str] = Query(None, max_length=128),
                 limit: int = Query(200, ge=1, le=1000), offset: int = Query(0, ge=0)):
    """Quotas worst first. level: problems (critical + warning), limited (has a hard limit),
    or one level; system: the system name (e.g. idc-a400-cluster); q: name / volume text."""
    d = await _data()
    items = d["items"]
    if level == "problems":
        items = [i for i in items if i["level"] in ("critical", "warning")]
    elif level == "limited":
        items = [i for i in items if i["level"] != "soft"]
    elif level:
        items = [i for i in items if i["level"] == level]
    if system:
        keys = {s["key"] for s in d["systems"] if s["name"].lower() == system.lower()
                or system.lower() in (n.lower() for n in s["orbits_arrays"])}
        items = [i for i in items if i["system_key"] in keys]
    if q:
        ql = q.lower()
        items = [i for i in items if ql in i["name"].lower() or ql in (i["container"] or "").lower()]
    return {"generated_at": d["generated_at"], "thresholds": d["thresholds"], "total": len(items),
            "offset": offset, "items": items[offset:offset + limit]}
