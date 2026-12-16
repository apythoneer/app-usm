"""
Replication health API — is every replication relationship in the fleet keeping up?

  GET /replication   one row per relationship, worst first

Sources (read-only; loaded daily by the storage-ops collection platform, Postgres only):
  stormart.zfs_fact_replication_status   Oracle ZFS replication actions (per project)
  stormart.pure_fact_replica_link_lag    Pure ActiveDR replica links (pod to pod); each
                                         link is reported by both arrays (outbound and
                                         inbound, same link_id), shown once
  stormart.hpe_dim_remote_copy_group     HPE Remote Copy groups (SCD2: current rows),
  stormart.hpe_fact_remote_copy_volume   their volumes' last sync time,
  stormart.hpe_dim_remote_copy_link      and the links between arrays

A relationship is Critical when its last update failed, its target is offline, it is
stopped, or its replica is REPLICATION_LAG_CRIT_HOURS behind; Warning when paused or
REPLICATION_LAG_WARN_HOURS behind. Only rows sampled in the last FRESH_DAYS count:
a link that disappears from the platform's data no longer exists.

HPE states are WSAPI integers. Every Remote Copy group target in the fleet reports
state 3 (started) and every healthy link state 1 / status 3, so HPE health is judged
from each volume's last sync time against the thresholds; a group target in any
other state, or a link reporting anything but 1 / 3, is flagged with its raw values.
"""

import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.replication")
router = APIRouter(prefix="/replication", tags=["replication"])

FRESH_DAYS = 3
CACHE_TTL_S = 1800
LEVELS = ("critical", "warning", "healthy")
_cache: Dict[str, tuple] = {}
_lock = threading.Lock()

ZFS_SQL = f"""
SELECT DISTINCT ON (target_key, action_id)
       target_key, action_id, pool_name, project_name, target_name, state, offline,
       next_update, last_sync, last_try, last_result, replica_lag,
       replica_lag_over_warning_limit, replica_lag_over_error_limit, collected_at
FROM stormart.zfs_fact_replication_status
WHERE snapshot_date >= CURRENT_DATE - {FRESH_DAYS}
ORDER BY target_key, action_id, collected_at DESC
"""

PURE_SQL = f"""
SELECT DISTINCT ON (target_key, link_id)
       target_key, link_id, local_pod_name, remote_pod_name, direction, status,
       lag_avg_ms, recovery_point, sampled_at
FROM stormart.pure_fact_replica_link_lag
WHERE snapshot_date >= CURRENT_DATE - {FRESH_DAYS}
ORDER BY target_key, link_id, sampled_at DESC
"""

HPE_GROUP_SQL = """
SELECT target_key, group_id, name, remote_group_name, role_name, volume_count, targets, collected_at
FROM stormart.hpe_dim_remote_copy_group
WHERE is_current AND NOT is_deleted
"""

HPE_VOLUME_SQL = f"""
SELECT target_key, group_id, count(*) AS volumes,
       EXTRACT(EPOCH FROM max(collected_at - last_sync_time)) AS lag_s,
       min(last_sync_time) AS oldest_sync, max(collected_at) AS collected_at
FROM (SELECT DISTINCT ON (target_key, group_id, local_volume_id)
             target_key, group_id, last_sync_time, collected_at
      FROM stormart.hpe_fact_remote_copy_volume
      WHERE snapshot_date >= CURRENT_DATE - {FRESH_DAYS} AND role = 1
      ORDER BY target_key, group_id, local_volume_id, collected_at DESC) v
GROUP BY target_key, group_id
"""

HPE_LINK_SQL = """
SELECT target_key, link_name, target_name, state, status, collected_at
FROM stormart.hpe_dim_remote_copy_link
WHERE is_current AND NOT is_deleted
"""


def _dt(v) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fmt_lag(seconds: Optional[float]) -> str:
    if seconds is None:
        return "unknown"
    s = max(0.0, float(seconds))
    if s < 90:
        return f"{s:.0f} s"
    if s < 5400:
        return f"{s / 60:.0f} min"
    if s < 172800:
        return f"{s / 3600:.1f} h"
    return f"{s / 86400:.1f} days"


def _worst(*levels: str) -> str:
    return min(levels, key=LEVELS.index)


def _lag_level(lag_s: Optional[float]) -> str:
    st = get_settings()
    if lag_s is None:
        return "healthy"
    if lag_s >= st.replication_lag_crit_hours * 3600:
        return "critical"
    if lag_s >= st.replication_lag_warn_hours * 3600:
        return "warning"
    return "healthy"


def _rate(state_level: str, state_reason: Optional[str], lag_s: Optional[float]) -> tuple:
    """(level, reason): the worse of the state and the lag."""
    lag_lvl = _lag_level(lag_s)
    level = _worst(state_level, lag_lvl)
    parts = [state_reason] if state_reason else []
    if lag_lvl != "healthy":
        parts.append(f"replica {fmt_lag(lag_s)} behind")
    reason = "; ".join(parts) if parts else "In sync"
    return level, reason[:1].upper() + reason[1:]


def _failure_text(result: str) -> str:
    """'The most recent replication update failed because the package/target pool not
    found. See …' -> 'last update failed: package/target pool not found'"""
    m = re.search(r"because (?:the )?(.+?)\.(?:\s|$)", result or "")
    return f"last update failed: {m.group(1)}" if m else f"last update failed: {(result or '').strip()[:120]}"


def _row(**kw) -> dict:
    base = {"vendor": None, "kind": None, "source": None, "source_monitored": None,
            "target": None, "target_monitored": None, "name": None, "target_name": None,
            "mode": None, "state": None, "level": "healthy", "reason": "In sync",
            "lag_seconds": None, "last_sync": None, "volumes": None, "collected_at": None}
    base.update(kw)
    return base


class _Names:
    """Platform keys ('pure:ddcswing', 'oromp5585_c2') -> ORBITS array names."""

    def __init__(self, arrays):
        self.name = {str(n).lower(): n for n, _ in arrays}
        self.enabled = {str(n).lower(): bool(e) for n, e in arrays}

    def resolve(self, key: Optional[str]) -> tuple:
        raw = (key or "").split(":", 1)[-1]
        for k in (raw.lower(), raw.lower().replace("_", "-")):
            if k in self.name:
                return self.name[k], self.enabled[k]
        return raw or None, None


def _zfs(rows, names: _Names) -> List[dict]:
    out = []
    for (tk, _aid, pool, project, target, state, offline, next_update, last_sync, last_try,
         last_result, lag, over_warn, over_err, collected) in rows:
        src, src_mon = names.resolve(tk)
        dst, dst_mon = names.resolve(target)
        state_level, why = "healthy", None
        if last_result and str(last_result).lower() != "success":
            state_level, why = "critical", _failure_text(str(last_result))
        elif offline:
            state_level, why = "critical", "replication target offline"
        elif over_err:
            state_level, why = "critical", "over the appliance's lag error limit"
        elif over_warn:
            state_level, why = "warning", "over the appliance's lag warning limit"
        lag_s = float(lag) if lag is not None else None
        level, reason = _rate(state_level, why, lag_s)
        out.append(_row(vendor="oracle", kind="ZFS project", source=src, source_monitored=src_mon,
                        target=dst, target_monitored=dst_mon, name=f"{pool}/{project}" if pool else project,
                        mode=("Continuous" if str(next_update or "").lower() == "continuous"
                              else "Retry scheduled" if state_level == "critical" else "Scheduled"),
                        state=state, level=level, reason=reason, lag_seconds=lag_s,
                        last_sync=iso_utc(_dt(last_sync)), collected_at=iso_utc(_dt(collected))))
    return out


PURE_STATE = {"replicating": ("healthy", None), "baselining": ("healthy", "baselining"),
              "paused": ("warning", "paused"), "idle": ("warning", "idle"),
              "quiescing": ("warning", "quiescing"), "quiesced": ("warning", "quiesced"),
              "unhealthy": ("critical", "unhealthy")}


def _pure(rows, names: _Names) -> List[dict]:
    by_link: Dict[str, dict] = {}
    for tk, link_id, local_pod, remote_pod, direction, status, lag_ms, rpo, sampled in rows:
        by_link.setdefault(link_id, {})[direction] = (tk, local_pod, remote_pod, status, lag_ms, rpo, sampled)
    out = []
    for sides in by_link.values():
        o, i = sides.get("outbound"), sides.get("inbound")
        rep = o or i   # the source side when both report it
        _tk, local_pod, remote_pod, status, lag_ms, rpo, sampled = rep
        src, src_mon = names.resolve(o[0]) if o else (None, None)
        dst, dst_mon = names.resolve(i[0]) if i else (None, None)
        src_pod, dst_pod = (local_pod, remote_pod) if o else (remote_pod, local_pod)
        rpo_dt, sampled_dt = _dt(rpo), _dt(sampled)
        if rpo_dt and sampled_dt:
            lag_s = max(0.0, (sampled_dt - rpo_dt).total_seconds())
        else:
            lag_s = float(lag_ms) / 1000 if lag_ms is not None else None
        st = str(status or "").lower()
        state_level, why = PURE_STATE.get(st, ("warning", st or "unknown state"))
        level, reason = _rate(state_level, why, lag_s)
        out.append(_row(vendor="pure", kind="Pod replica link", source=src, source_monitored=src_mon,
                        target=dst, target_monitored=dst_mon, name=src_pod, target_name=dst_pod,
                        mode="ActiveDR (continuous)", state=status, level=level, reason=reason,
                        lag_seconds=lag_s, last_sync=iso_utc(rpo_dt), collected_at=iso_utc(sampled_dt)))
    return out


def _hpe_mode(t: dict) -> str:
    mode, period = t.get("mode"), t.get("syncPeriod")
    if mode == 1:
        return "Synchronous"
    if mode == 3:
        return f"Periodic, every {period / 60:g} min" if period else "Periodic"
    if mode == 4:
        return "Asynchronous streaming"
    return f"Mode {mode}"


def _hpe(groups, volumes, links, names: _Names) -> List[dict]:
    vol = {(tk, gid): (n, lag, oldest, coll) for tk, gid, n, lag, oldest, coll in volumes}
    out, pairs = [], set()
    for tk, gid, name, remote_name, role, vcount, targets, collected in groups:
        for t in (targets or []):
            pairs.add(frozenset((tk.split(":", 1)[-1].lower(), str(t.get("targetName") or "").lower())))
        if not str(role or "").upper().startswith("PRIMARY"):
            continue   # the secondary side reports the same group
        src, src_mon = names.resolve(tk)
        for t in (targets or []):
            dst, dst_mon = names.resolve(t.get("targetName"))
            n, lag, oldest, coll = vol.get((tk, gid), (None, None, None, None))
            state = t.get("state")
            state_level, why = ("healthy", None) if state == 3 else ("critical", f"group not started (state {state})")
            lag_s = float(lag) if lag is not None else None
            if n is None and state == 3:
                state_level, why = "warning", "no volume sync data"
            level, reason = _rate(state_level, why, lag_s)
            out.append(_row(vendor="hpe", kind="Remote Copy group", source=src, source_monitored=src_mon,
                            target=dst, target_monitored=dst_mon, name=name, target_name=remote_name,
                            mode=_hpe_mode(t), state="started" if state == 3 else f"state {state}",
                            level=level, reason=reason, lag_seconds=lag_s, last_sync=iso_utc(_dt(oldest)),
                            volumes=n if n is not None else vcount, collected_at=iso_utc(_dt(coll or collected))))
    faults: Dict[tuple, list] = {}
    for tk, link_name, target, state, status, collected in links:
        if (state, status) != (1, 3):
            faults.setdefault((tk, str(target or "")), []).append((link_name, state, status, collected))
    for (tk, target), bad in faults.items():
        src, src_mon = names.resolve(tk)
        dst, dst_mon = names.resolve(target)
        used = frozenset((tk.split(":", 1)[-1].lower(), target.lower())) in pairs
        states = ", ".join(sorted({f"state {s} / status {st}" for _, s, st, _ in bad}))
        why = (f"{len(bad)} link path(s) report a fault ({states}; healthy links report 1 / 3)"
               + ("" if used else "; no Remote Copy group uses this link"))
        out.append(_row(vendor="hpe", kind="Remote Copy link", source=src, source_monitored=src_mon,
                        target=dst, target_monitored=dst_mon, name=", ".join(sorted(b[0] for b in bad)),
                        mode="Link", state=states, level="critical" if used else "warning",
                        reason=why[:1].upper() + why[1:],
                        collected_at=iso_utc(max((_dt(b[3]) for b in bad if b[3]), default=None))))
    return out


def _collect() -> dict:
    now = datetime.now(timezone.utc)
    st = get_settings()
    sources: Dict[str, str] = {}
    items: List[dict] = []
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, enabled FROM {st.db_schema}.managed_arrays")
        names = _Names(cur.fetchall())

    def run(label: str, sql: str):
        with get_db_cursor() as cur:
            cur.execute_native(sql)
            return cur.fetchall()

    for label, build in (
            ("zfs", lambda: _zfs(run("zfs", ZFS_SQL), names)),
            ("pure", lambda: _pure(run("pure", PURE_SQL), names)),
            ("hpe", lambda: _hpe(run("hpe", HPE_GROUP_SQL), run("hpe", HPE_VOLUME_SQL),
                                 run("hpe", HPE_LINK_SQL), names))):
        try:
            items.extend(build())
            sources[label] = "ok"
        except Exception as e:   # one source failing must not hide the others
            logger.warning(f"replication source {label} failed: {e}")
            sources[label] = f"failed: {type(e).__name__}"

    items.sort(key=lambda r: (LEVELS.index(r["level"]), -(r["lag_seconds"] or 0), r["source"] or "", r["name"] or ""))
    counts = {lvl: sum(1 for r in items if r["level"] == lvl) for lvl in LEVELS}
    as_of = {}
    for r in items:
        v = r["vendor"]
        if r["collected_at"] and (v not in as_of or r["collected_at"] > as_of[v]):
            as_of[v] = r["collected_at"]
    return {"generated_at": iso_utc(now),
            "thresholds": {"warn_hours": st.replication_lag_warn_hours, "crit_hours": st.replication_lag_crit_hours},
            "sources": sources, "as_of": as_of, "counts": counts, "items": items}


@router.get("")
async def replication():
    """Replication relationships across ZFS, Pure and HPE arrays, worst first."""
    if not is_postgres():
        raise HTTPException(503, "Replication health needs the Postgres database (DB_ENGINE=postgres)")
    now = time.monotonic()
    with _lock:
        hit = _cache.get("all")
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    try:
        data = await run_in_threadpool(_collect)
    except Exception as e:
        raise HTTPException(502, f"Replication query failed: {type(e).__name__}: {str(e)[:200]}")
    with _lock:
        _cache["all"] = (now, data)
    return data
