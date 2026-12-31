"""
Snapshot coverage API: which volumes have no working snapshot protection, and which
applications (and SOX systems) sit on them?

  GET /protection/summary   counts per level and vendor, coverage per array, SOX counts
                            (for the Overview, the sidebar and the Fleet panel)
  GET /protection           the volumes themselves, worst first; filter by level, vendor,
                            array, SOX and search text; paged

Sources (read-only; loaded daily by the storage-ops collection platform, Postgres only):
  stormart.pure_dim_volume / pure_dim_volume_snapshot          Pure volumes, their snapshots
  stormart.pure_dim_protection_group / _bridge_..._member     schedules (pgroups)
  stormart.ontap_dim_volume                                   ONTAP snapshot policy
  stormart.hpe_dim_volume                                     base volumes + child snapshots
  stormart.hitachi_dim_volume / hitachi_fact_snapshot         LDEVs, Thin Image snapshots
  stormart.zfs_dim_filesystem / zfs_fact_snapshot             ZFS shares, share/project snaps
  stormart.unity_dim_filesystem / unity_dim_snapshot          Unity file systems
ORBITS' own volumes_cache supplies each volume's hosts, which give the CMDB context.

Levels:
  critical  a Pure volume in a scheduled protection group whose last snapshot is older than
            two schedule intervals: the schedule stopped working
  warning   no snapshot schedule or policy where snapshots are the norm (Pure volume outside
            a scheduled pgroup with no recent snapshot, ONTAP policy "none", a ZFS share or
            Unity file system without snapshots), or snapshots that stopped on HPE / Hitachi
            (last one older than SNAPSHOT_STALE_HOURS)
  none      HPE / Hitachi volumes that have never had a snapshot. Those arrays are protected
            by replication and backup, so this is coverage, not an alert.
  ok        a recent snapshot, or an ONTAP snapshot policy
Volumes created within SNAPSHOT_STALE_HOURS are ok until their first schedule runs.
Ages are measured at each array's last collection (the platform lists snapshots once a
day), not against the clock; a collection older than SNAPSHOT_STALE_HOURS is not trusted.
"""

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.protection")
router = APIRouter(prefix="/protection", tags=["protection"])

TIB = 1024 ** 4
HISTORY_DAYS = 30
CACHE_TTL_S = 15 * 60
LEVELS = ("critical", "warning", "none", "ok")
LEVEL_ORDER = {lv: i for i, lv in enumerate(LEVELS)}

_cache: Dict[str, tuple] = {}
_lock = threading.Lock()

PURE_SQL = """
WITH v AS (
  SELECT target_key, volume_name, provisioned_bytes, created
  FROM stormart.pure_dim_volume
  WHERE is_current AND NOT is_deleted AND NOT COALESCE(destroyed, false)
), s AS (
  SELECT target_key, source_volume_name, max(created) AS last_snap, count(*) AS n
  FROM stormart.pure_dim_volume_snapshot
  WHERE NOT is_deleted AND NOT COALESCE(destroyed, false)
  GROUP BY 1, 2
), g AS (
  SELECT m.target_key, m.member_name,
         string_agg(DISTINCT p.protection_group_name, ', ') AS groups,
         bool_or(p.snapshot_enabled) AS scheduled,
         min(p.snapshot_frequency_ms) FILTER (WHERE p.snapshot_enabled) AS freq_ms
  FROM stormart.pure_bridge_protection_group_member m
  JOIN stormart.pure_dim_protection_group p
    ON p.target_key = m.target_key AND p.protection_group_name = m.protection_group_name
   AND p.is_current AND NOT p.is_deleted AND NOT COALESCE(p.destroyed, false)
  WHERE m.is_current AND NOT m.is_deleted AND m.member_type = 'volume'
  GROUP BY 1, 2
)
SELECT v.target_key, v.volume_name, v.provisioned_bytes, s.last_snap, COALESCE(s.n, 0),
       g.groups, COALESCE(g.scheduled, false), g.freq_ms, v.created
FROM v
LEFT JOIN s ON s.target_key = v.target_key AND s.source_volume_name = v.volume_name
LEFT JOIN g ON g.target_key = v.target_key AND g.member_name = v.volume_name
"""
ONTAP_SQL = """
SELECT target_key, svm_name, volume_name, size_bytes, snapshot_policy, anti_ransomware_state, create_time
FROM stormart.ontap_dim_volume
WHERE is_current AND NOT is_deleted AND type = 'rw' AND NOT COALESCE(is_svm_root, false)
  AND COALESCE(state, 'online') = 'online'
"""
HPE_SQL = """
WITH b AS (
  SELECT target_key, volume_id, name, rcopy_group, creation_time
  FROM stormart.hpe_dim_volume
  WHERE is_current AND NOT is_deleted AND copy_type = 1
    AND name NOT LIKE '.%' AND name NOT LIKE 'admin%'
), s AS (
  SELECT target_key, base_id, max(creation_time) AS last_snap, count(*) AS n
  FROM stormart.hpe_dim_volume
  WHERE is_current AND NOT is_deleted AND copy_type = 3
  GROUP BY 1, 2
)
SELECT b.target_key, b.name, s.last_snap, COALESCE(s.n, 0), b.rcopy_group, b.creation_time
FROM b LEFT JOIN s ON s.target_key = b.target_key AND s.base_id = b.volume_id
"""
HITACHI_SQL = f"""
WITH v AS (
  SELECT target_key, volume_id, label FROM stormart.hitachi_dim_volume
  WHERE is_current AND NOT is_deleted
), latest AS (
  SELECT target_key, max(snapshot_date) AS d FROM stormart.hitachi_fact_snapshot
  WHERE snapshot_date >= CURRENT_DATE - {HISTORY_DAYS} GROUP BY 1
), s AS (
  SELECT f.target_key, f.pvol_ldev_id,
         max(NULLIF(f.split_time, '')::timestamp) AS last_snap,
         count(*) FILTER (WHERE f.snapshot_date = latest.d) AS n
  FROM stormart.hitachi_fact_snapshot f JOIN latest ON latest.target_key = f.target_key
  WHERE f.snapshot_date >= CURRENT_DATE - {HISTORY_DAYS}
  GROUP BY 1, 2
)
SELECT v.target_key, v.volume_id, v.label, s.last_snap, COALESCE(s.n, 0)
FROM v LEFT JOIN s ON s.target_key = v.target_key AND s.pvol_ldev_id = v.volume_id
"""
ZFS_FS_SQL = """
SELECT target_key, pool_name, project_name, filesystem_name, quota_bytes, creation
FROM stormart.zfs_dim_filesystem WHERE is_current AND NOT is_deleted
"""
ZFS_SNAP_SQL = f"""
WITH latest AS (
  SELECT target_key, max(snapshot_date) AS d FROM stormart.zfs_fact_snapshot
  WHERE snapshot_date >= CURRENT_DATE - {HISTORY_DAYS} GROUP BY 1
)
SELECT f.target_key, f.pool_name, f.project_name, f.level, COALESCE(f.share_name, ''),
       max(f.creation), count(*) FILTER (WHERE f.snapshot_date = latest.d)
FROM stormart.zfs_fact_snapshot f JOIN latest ON latest.target_key = f.target_key
WHERE f.snapshot_date >= CURRENT_DATE - {HISTORY_DAYS}
GROUP BY 1, 2, 3, 4, 5
"""
UNITY_SQL = """
SELECT f.target_key, f.name, s.last_snap, COALESCE(s.n, 0)
FROM stormart.unity_dim_filesystem f
LEFT JOIN (
  SELECT target_key, storage_resource_id, max(creation_time) AS last_snap, count(*) AS n
  FROM stormart.unity_dim_snapshot WHERE is_current AND NOT is_deleted
  GROUP BY 1, 2
) s ON s.target_key = f.target_key AND s.storage_resource_id = f.storage_resource_id
WHERE f.is_current AND NOT f.is_deleted
"""
# When the platform last listed each array (its snapshot inventory is collected once a day,
# so ages are judged at that moment, not against the clock).
LISTED_SQL = {
    "pure": "SELECT target_key, max(collected_at) FROM stormart.pure_dim_volume "
            "WHERE is_current AND NOT is_deleted GROUP BY 1",
    "hpe": "SELECT target_key, max(collected_at) FROM stormart.hpe_dim_volume "
           "WHERE is_current AND NOT is_deleted GROUP BY 1",
    "hitachi": "SELECT target_key, max(collected_at) FROM stormart.hitachi_fact_snapshot "
               "WHERE snapshot_date >= CURRENT_DATE - 3 GROUP BY 1",
    "zfs": "SELECT target_key, max(collected_at) FROM stormart.zfs_dim_filesystem "
           "WHERE is_current AND NOT is_deleted GROUP BY 1",
    "unity": "SELECT target_key, max(collected_at) FROM stormart.unity_dim_filesystem "
             "WHERE is_current AND NOT is_deleted GROUP BY 1",
}
LISTED_BASIS = "before the last collection"


def _aware(ts):
    if ts is None:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts)
        except ValueError:
            return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _tb(v) -> Optional[float]:
    return None if v is None else round(float(v) / TIB, 5)


def _json_list(v) -> list:
    if not v:
        return []
    try:
        out = json.loads(v) if isinstance(v, str) else v
        return out if isinstance(out, list) else []
    except Exception:
        return []


def age_text(hours: float) -> str:
    if hours < 48:
        return f"{max(round(hours), 1)} h"
    return f"{round(hours / 24):,} d"


def rate(vendor: str, last_snap, created, now: datetime, stale_h: float,
         scheduled: bool = False, freq_h: Optional[float] = None, groups: Optional[str] = None,
         policy: Optional[str] = None, basis: str = "ago") -> tuple:
    """(level, reason) for one volume. Dates are timezone-aware or None. ``now`` is the
    moment the array's snapshots were listed; ``basis`` words that in the reason."""
    age = (now - last_snap).total_seconds() / 3600 if last_snap else None
    new = created is not None and (now - created).total_seconds() / 3600 <= stale_h
    last = f"last snapshot {age_text(max(age, 0))} {basis}" if age is not None else "no snapshot on the array"

    if vendor == "netapp":
        if (policy or "").strip().lower() in ("", "none"):
            return ("ok", "New volume") if new else ("warning", "Snapshot policy: none")
        return "ok", f"Policy {policy}"

    if vendor == "pure":
        if scheduled and freq_h:
            allowed = 2 * freq_h + 1
            if age is not None and age <= allowed:
                return "ok", f"Every {age_text(freq_h)}, {last}"
            if new:
                return "ok", "New volume"
            return "critical", f"Scheduled every {age_text(freq_h)}, but {last}"
        if age is not None and age <= stale_h:
            return "ok", f"Snapshots outside a schedule, {last}"
        if new:
            return "ok", "New volume"
        where = f"Protection group {groups} has snapshots off" if groups else "Not in a protection group"
        return "warning", f"{where}; {last}"

    if age is not None and age <= stale_h:
        return "ok", last[0].upper() + last[1:]
    if new:
        return "ok", "New volume"
    if vendor in ("hpe", "hitachi"):
        if age is None:
            return "none", "No snapshots"
        if age > HISTORY_DAYS * 24:
            return "none", f"Only an old snapshot ({age_text(age)} ago)"
        return "warning", f"Snapshots stopped: {last}"
    # ZFS shares and Unity file systems: snapshots are the norm
    return "warning", "No snapshots" if age is None else f"Snapshots stopped: {last}"


def _hitachi_ldev(name: str) -> Optional[int]:
    m = re.match(r"LDEV:(\d+)", name or "")
    return int(m.group(1)) if m else None


def _collect() -> dict:
    st = get_settings()
    now = datetime.now(timezone.utc)
    stale_h = float(st.snapshot_stale_hours)
    from app.api.v1.inventory_health import array_keys

    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, enabled FROM {st.db_schema}.managed_arrays")
        managed = [(n, e) for n, e in cur.fetchall()]
        cur.execute(f"SELECT array_name, vendor, volume_name, size, hosts, host_groups "
                    f"FROM {st.db_schema}.volumes_cache")
        vc_rows = cur.fetchall()

    names: Dict[str, str] = {}
    for n, enabled in managed:
        for k in array_keys(str(n)):
            if enabled or k not in names:
                names.setdefault(k, n)

    def orbits_name(tk: str) -> str:
        key = tk.split(":", 1)[-1]
        return names.get(key.lower(), key)

    vc: Dict[tuple, dict] = {}
    for a, vendor, vol, size, hosts, groups in vc_rows:
        vendor = (vendor or "").lower()
        key = _hitachi_ldev(vol) if vendor == "hitachi" else (vol or "").lower()
        vc[(str(a).lower(), key)] = {"array_name": a, "volume_name": vol, "vendor": vendor, "size": size,
                                     "hosts": _json_list(hosts), "host_groups": _json_list(groups)}

    def run(sql: str):
        with get_db_cursor() as cur:
            cur.execute_native(sql)
            return cur.fetchall()

    items: List[dict] = []
    sources: Dict[str, str] = {}

    def listed(vendor: str) -> Dict[str, datetime]:
        try:
            return {tk: _aware(ts) for tk, ts in run(LISTED_SQL[vendor]) if ts is not None}
        except Exception as e:
            logger.warning(f"Snapshot coverage: {vendor} collection times unavailable: {e}")
            return {}

    def judged(vendor: str, tk: str, last, created, times: Dict[str, datetime], **kw) -> tuple:
        """rate() at the array's last listing. A listing older than stale_h is not trusted
        and the clock applies, so a stalled collection still surfaces."""
        seen = times.get(tk)
        if seen and timedelta(0) <= now - seen <= timedelta(hours=stale_h):
            return rate(vendor, last, created, seen, stale_h, basis=LISTED_BASIS, **kw), seen
        return rate(vendor, last, created, now, stale_h, **kw), seen

    def add(vendor, tk, volume, match_key, level_reason, last_snap, snaps, policy=None,
            size=None, extra=None):
        level, reason = level_reason
        arr = orbits_name(tk)
        row = vc.get((str(arr).lower(), match_key))
        if size is None and row and row.get("size") is not None:
            size = row["size"]
        items.append({
            "vendor": vendor, "key": tk, "array_name": arr, "volume": volume,
            "level": level, "reason": reason, "last_snapshot": iso_utc(last_snap),
            "age_hours": round((now - last_snap).total_seconds() / 3600, 1) if last_snap else None,
            "snapshots": int(snaps or 0), "policy": policy, "size_tb": _tb(size),
            "_vc": row, **(extra or {}),
        })

    def source(name, fn):
        try:
            fn()
            sources[name] = "ok"
        except Exception as e:
            logger.warning(f"Snapshot coverage: {name} unavailable: {e}")
            sources[name] = "unavailable"

    def pure():
        times = listed("pure")
        for tk, vol, prov, last, n, groups, scheduled, freq_ms, created in run(PURE_SQL):
            last, created = _aware(last), _aware(created)
            freq_h = float(freq_ms) / 3_600_000 if freq_ms else None
            policy = groups or None
            if policy and scheduled and freq_h:
                policy = f"{groups} (every {age_text(freq_h)})"
            lr, seen = judged("pure", tk, last, created, times, scheduled=bool(scheduled), freq_h=freq_h,
                              groups=groups)
            add("pure", tk, vol, (vol or "").lower(), lr, last, n, policy, prov,
                extra={"collected_at": iso_utc(seen)})

    def ontap():
        for tk, svm, vol, size, policy, arp, created in run(ONTAP_SQL):
            name = f"{svm}:{vol}"
            add("netapp", tk, name, name.lower(), rate("netapp", None, _aware(created), now, stale_h, policy=policy),
                None, 0, policy, size, {"anti_ransomware": arp})

    def hpe():
        times = listed("hpe")
        for tk, name, last, n, rcopy, created in run(HPE_SQL):
            last = _aware(last)
            lr, seen = judged("hpe", tk, last, _aware(created), times)
            add("hpe", tk, name, (name or "").lower(), lr, last, n,
                f"Remote copy {rcopy}" if rcopy else None, extra={"collected_at": iso_utc(seen)})

    def hitachi():
        times = listed("hitachi")
        for tk, ldev, label, last, n in run(HITACHI_SQL):
            last = _aware(last)
            name = f"LDEV:{int(ldev):05d}" + (f" ({label})" if label else "")
            lr, seen = judged("hitachi", tk, last, None, times)
            add("hitachi", tk, name, int(ldev), lr, last, n, extra={"collected_at": iso_utc(seen)})

    def zfs():
        times = listed("zfs")
        snaps: Dict[tuple, tuple] = {}
        for tk, pool, project, level, share, last, n in run(ZFS_SNAP_SQL):
            snaps[(tk, pool, project, level, share if level == "filesystem" else "")] = (_aware(last), int(n or 0))
        for tk, pool, project, fs, quota, created in run(ZFS_FS_SQL):
            own = snaps.get((tk, pool, project, "filesystem", fs), (None, 0))
            proj = snaps.get((tk, pool, project, "project", ""), (None, 0))
            last = max(filter(None, [own[0], proj[0]]), default=None)
            via = "project" if proj[0] and (not own[0] or proj[0] >= own[0]) else "share" if own[0] else None
            name = f"{project}/{fs}"
            lr, seen = judged("zfs", tk, last, _aware(created), times)
            add("oracle", tk, name, name.lower(), lr, last, own[1] + proj[1],
                "Project snapshots" if via == "project" else None, quota, {"collected_at": iso_utc(seen)})

    def unity():
        times = listed("unity")
        for tk, name, last, n in run(UNITY_SQL):
            last = _aware(last)
            lr, seen = judged("unity", tk, last, None, times)
            add("dell", tk, f"fs:{name}", f"fs:{name}".lower(), lr, last, n, extra={"collected_at": iso_utc(seen)})

    for name, fn in (("pure", pure), ("netapp", ontap), ("hpe", hpe), ("hitachi", hitachi),
                     ("oracle", zfs), ("dell", unity)):
        source(name, fn)

    cmdb_ok = _attach_cmdb([i for i in items if i["level"] != "ok"])
    for i in items:
        i.pop("_vc", None)
        i.setdefault("cmdb", None)
    items.sort(key=lambda i: (LEVEL_ORDER[i["level"]], not (i.get("cmdb") or {}).get("sox"),
                              -(i["size_tb"] or 0), str(i["array_name"]).lower(), i["volume"].lower()))

    counts = {lv: 0 for lv in LEVELS}
    by_vendor: Dict[str, dict] = {}
    per_array: Dict[str, dict] = {}
    sox = {lv: 0 for lv in LEVELS if lv != "ok"}
    for i in items:
        counts[i["level"]] += 1
        v = by_vendor.setdefault(i["vendor"], {"total": 0, **{lv: 0 for lv in LEVELS}})
        v["total"] += 1
        v[i["level"]] += 1
        a = per_array.setdefault(i["array_name"], {"array_name": i["array_name"], "vendor": i["vendor"],
                                                   "total": 0, **{lv: 0 for lv in LEVELS}})
        a["total"] += 1
        a[i["level"]] += 1
        if i["level"] != "ok" and (i.get("cmdb") or {}).get("sox"):
            sox[i["level"]] += 1
    for a in list(per_array.values()) + list(by_vendor.values()):
        a["coverage_pct"] = round(a["ok"] / a["total"] * 100, 1) if a["total"] else None
    total = len(items)

    return {
        "generated_at": iso_utc(now),
        "total": total,
        "counts": counts,
        "coverage_pct": round(counts["ok"] / total * 100, 1) if total else None,
        "sox": sox,
        "cmdb_available": cmdb_ok,
        "by_vendor": by_vendor,
        "arrays": sorted(per_array.values(), key=lambda a: (-a["critical"], -a["warning"],
                                                           a["coverage_pct"] or 0, str(a["array_name"]))),
        "items": items,
        "sources": sources,
        "thresholds": {"stale_hours": stale_h, "history_days": HISTORY_DAYS},
    }


def _attach_cmdb(items: List[dict]) -> bool:
    """Apps, owners and SOX of the servers each volume is mapped to (volumes_cache hosts and
    host groups; a Pure volume group named after its server). None when nothing matches."""
    from app.api.v1 import volumes as volumes_api
    rows = [i["_vc"] for i in items if i.get("_vc")]
    try:
        ok = volumes_api._attach_cmdb(rows)
    except Exception as e:
        logger.warning(f"CMDB lookup failed (coverage shown without it): {e}")
        return False
    for i in items:
        c = (i.get("_vc") or {}).get("cmdb")
        i["cmdb"] = None if not c else {
            "servers": c.get("servers", 0), "environments": c.get("environments", []), "owners": c.get("owners", []),
            "apps": c.get("apps", []), "sox": c.get("sox", False), "bia": c.get("bia", False),
            "critical": c.get("critical", False), "decom": c.get("decom", False), "via": c.get("via"),
        }
    return ok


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
        logger.warning(f"Snapshot coverage failed: {e}")
        return {"available": False}
    out["available"] = True
    with _lock:
        _cache["all"] = (time.monotonic(), out)
    return out


@router.get("/summary")
async def protection_summary():
    d = await _data()
    if not d.get("available"):
        return d
    out = {k: v for k, v in d.items() if k != "items"}
    out["worst"] = [i for i in d["items"] if i["level"] == "critical"][:5]
    return out


@router.get("")
async def list_protection(
    level: Optional[str] = Query(None, pattern="^(problems|critical|warning|none|ok|all)$"),
    vendor: Optional[str] = Query(None, max_length=20),
    array: Optional[str] = Query(None, max_length=200),
    sox: bool = Query(False),
    q: Optional[str] = Query(None, max_length=200),
    limit: int = Query(500, ge=1, le=5000),
    offset: int = Query(0, ge=0),
):
    """Rated volumes, worst first (SOX first within a level). Default: critical + warning."""
    d = await _data()
    if not d.get("available"):
        return d
    rows = d["items"]
    if level in (None, "problems"):
        rows = [i for i in rows if i["level"] in ("critical", "warning")]
    elif level != "all":
        rows = [i for i in rows if i["level"] == level]
    if vendor:
        rows = [i for i in rows if i["vendor"] == vendor.lower()]
    if array:
        rows = [i for i in rows if str(i["array_name"]).lower() == array.lower()]
    if sox:
        rows = [i for i in rows if (i.get("cmdb") or {}).get("sox")]
    if q:
        ql = q.lower()

        def hit(i):
            c = i.get("cmdb") or {}
            hay = [i["volume"], str(i["array_name"]), i.get("policy") or "", i["reason"]]
            hay += [a.get("acronym", "") for a in c.get("apps", [])] + c.get("owners", [])
            return any(ql in (h or "").lower() for h in hay)
        rows = [i for i in rows if hit(i)]
    return {"available": True, "generated_at": d["generated_at"], "total": len(rows), "limit": limit,
            "offset": offset, "items": rows[offset:offset + limit], "counts": d["counts"],
            "sources": d["sources"], "thresholds": d["thresholds"]}
