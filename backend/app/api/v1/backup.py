"""
Backup Operations API — read-only views over the Commvault backup-job summary.

The cvlt-backup-summary pipeline (jobs/cvlt-backup-summary) loads Commvault's job
report hourly into the shared `stormart` schema on the same Postgres ORBITS runs on:

  stormart.cvlt_backupjobsummary  one row per backup job (unique on data_source, job_id)
  stormart.cvlt_job_runs          one row per pipeline run (freshness / last error)

These tables belong to the pipeline, not ORBITS: queries here are SELECT-only and
run as native Postgres (no T-SQL translation). The `*_gb` size columns hold BYTES
despite their names (confirmed with the pipeline owner) — the UI scales them.

Endpoints:
  GET /backup/jobs      KPIs, status / workload breakdowns, dedupe trend and the
                        newest job rows for a window + optional client/status filter
  GET /backup/status    pipeline freshness: last run, last loaded row
  GET /backup/coverage  are the servers behind ORBITS's array hosts backed up?
                        (array hosts -> CMDB server -> Commvault client)
  GET /backup/insights  success-rate history, disk library capacity and fill forecast,
                        subclients failing 3 days running, backup incidents (ServiceNow),
                        licensed capacity per agent (Commvault report tables)
"""

import re
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor, is_postgres

router = APIRouter(prefix="/backup", tags=["backup"])

JOBS_TABLE = "stormart.cvlt_backupjobsummary"
RUNS_TABLE = "stormart.cvlt_job_runs"
WINDOWS = (1, 7, 30, 90)
ROW_CAP = 500
STATUS_CAP = 12
CLIENT_MAX = 80
# The table has no start_time index, so a 30-day window scans ~600k rows (~3s per
# aggregate). Cache each distinct query briefly; the pipeline only loads hourly.
CACHE_TTL_S = 120
_cache: Dict[Tuple, Tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def _require_postgres() -> None:
    if not is_postgres():
        raise HTTPException(503, "Backup Operations needs the Postgres database (DB_ENGINE=postgres)")


def _num(v: Any) -> Any:
    return float(v) if isinstance(v, Decimal) else v


def _rows(cursor) -> List[dict]:
    cols = [d[0] for d in cursor.description]
    out = []
    for r in cursor.fetchall():
        row = {}
        for k, v in zip(cols, r):
            row[k] = iso_utc(v) if isinstance(v, datetime) else _num(v)
        out.append(row)
    return out


def _where(window_days: int, client: str, statuses: List[str]) -> Tuple[str, list]:
    where = ["start_time >= now() - make_interval(days => %s)"]
    params: list = [window_days]
    if client:
        where.append("client_name ILIKE %s")
        params.append("%" + client.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    if statuses:
        where.append("job_status = ANY(%s)")
        params.append(statuses)
    return " AND ".join(where), params


def _query_jobs(window_days: int, client: str, statuses: List[str], limit: int) -> dict:
    w, params = _where(window_days, client, statuses)
    bucket = "hour" if window_days <= 1 else "day"
    with get_db_cursor() as cur:
        cur.execute_native(
            "SELECT count(*) AS total, count(DISTINCT client_name) AS clients, "
            "COALESCE(sum(size_of_application_gb), 0) AS data_bytes, "
            "COALESCE(sum(media_size_gb), 0) AS written_bytes, "
            "avg(dedup_savings_pct) AS avg_dedup "
            f"FROM {JOBS_TABLE} WHERE {w}", tuple(params))
        agg = _rows(cur)[0]

        cur.execute_native(
            f"SELECT job_status, count(*) AS n FROM {JOBS_TABLE} WHERE {w} "
            "GROUP BY job_status ORDER BY n DESC", tuple(params))
        by_status = {r["job_status"] or "Unknown": r["n"] for r in _rows(cur)}

        cur.execute_native(
            "SELECT workload, count(*) AS n, "
            "count(*) FILTER (WHERE job_status = 'Failed') AS failed "
            f"FROM {JOBS_TABLE} WHERE {w} GROUP BY workload ORDER BY n DESC LIMIT 10",
            tuple(params))
        by_workload = _rows(cur)

        cur.execute_native(
            "SELECT date_trunc(%s, start_time) AS bucket, avg(dedup_savings_pct) AS avg_dedup, "
            f"count(*) AS n FROM {JOBS_TABLE} WHERE {w} AND dedup_savings_pct IS NOT NULL "
            "GROUP BY 1 ORDER BY 1", tuple([bucket] + params))
        dedup_series = _rows(cur)

        cur.execute_native(
            "SELECT job_id, client_name, workload, agent, subclient, start_time, end_time, "
            "duration_mins, size_of_application_gb AS data_bytes, job_status, failure_reason "
            f"FROM {JOBS_TABLE} WHERE {w} ORDER BY start_time DESC LIMIT %s",
            tuple(params + [limit]))
        rows = _rows(cur)

    return {
        "generated_at": iso_utc(datetime.now(timezone.utc)),
        "window_days": window_days,
        "bucket": bucket,
        "total": agg["total"],
        "clients": agg["clients"],
        "data_bytes": agg["data_bytes"],
        "written_bytes": agg["written_bytes"],
        "avg_dedup": agg["avg_dedup"],
        "by_status": by_status,
        "by_workload": by_workload,
        "dedup_series": dedup_series,
        "rows": rows,
    }


def _cached(key: Tuple, fn) -> dict:
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_S:
            return hit[1]
    data = fn()
    with _cache_lock:
        if len(_cache) > 64:  # filters are free text: keep the cache bounded
            _cache.clear()
        _cache[key] = (now, data)
    return data


@router.get("/jobs")
async def backup_jobs(
    window: int = Query(1, description="Days back: 1, 7, 30 or 90"),
    client: Optional[str] = Query(None, description="Client name contains (case-insensitive)"),
    status: Optional[str] = Query(None, description="Comma-separated job_status values"),
    limit: int = Query(300, ge=1, le=ROW_CAP),
):
    """Backup-job KPIs, breakdowns, dedupe trend and the newest rows for the window."""
    _require_postgres()
    if window not in WINDOWS:
        raise HTTPException(422, f"window must be one of {', '.join(map(str, WINDOWS))}")
    cl = (client or "").strip()[:CLIENT_MAX]
    sts = sorted({s.strip() for s in (status or "").split(",") if s.strip()})[:STATUS_CAP]
    key = ("jobs", window, cl.lower(), tuple(sts), limit)
    try:
        return await run_in_threadpool(_cached, key, lambda: _query_jobs(window, cl, sts, limit))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Backup data query failed: {type(e).__name__}: {str(e)[:200]}")


def _query_status() -> dict:
    with get_db_cursor() as cur:
        cur.execute_native(
            f"SELECT started_at, finished_at, status, error FROM {RUNS_TABLE} "
            "ORDER BY started_at DESC LIMIT 1")
        runs = _rows(cur)
        cur.execute_native(
            f"SELECT finished_at FROM {RUNS_TABLE} WHERE status = 'success' "
            "ORDER BY started_at DESC LIMIT 1")
        ok = _rows(cur)
        cur.execute_native(f"SELECT max(created_at) AS last_loaded FROM {JOBS_TABLE}")
        loaded = _rows(cur)[0]
    last = runs[0] if runs else None
    if last and last.get("error"):
        # The pipeline stores a whole traceback; its last line is the actual error.
        lines = [ln.strip() for ln in str(last["error"]).strip().splitlines() if ln.strip()]
        last["error"] = (lines[-1] if lines else "")[:300]
    return {
        "last_run": last,
        "last_success_at": ok[0]["finished_at"] if ok else None,
        "last_loaded_at": loaded["last_loaded"],
        "schedule": "hourly, 07:00-15:00 America/Denver",
    }


@router.get("/status")
async def backup_status():
    """Pipeline freshness: the newest run, the newest successful run, the newest row."""
    _require_postgres()
    try:
        return await run_in_threadpool(_cached, ("status",), _query_status)
    except Exception as e:
        raise HTTPException(502, f"Backup status query failed: {type(e).__name__}: {str(e)[:200]}")


# ── Coverage ─────────────────────────────────────────────────────────────────
# Which servers that use ORBITS-monitored storage are (not) being backed up:
#   orbits hosts_cache.host_name -> CMDB server (app.services.cmdb.host_keys)
#   -> Commvault client (cvlt_backupjobsummary.client_name, first dot-part).
# Status per server, for a "backed up within N days" window:
#   protected      a clean job (Completed / with warnings / Committed) in the window
#   at_risk        jobs exist but none clean in the window (failed, errors, partial)
#   not_backed_up  no Commvault job at all since the job data starts
# Hypervisors (ESX) are left out: their VMs are protected, not the host.
# Matching is by name only, so cluster / VIP clients can show as false gaps.
OK_STATUSES = ("Completed", "Completed with warnings", "Committed")
COVERAGE_DAYS = (1, 3, 7, 14, 30)
COVERAGE_CACHE_TTL_S = 600


def _query_coverage(env: str, days: int) -> dict:
    from app.services import cmdb

    schema = get_settings().db_schema
    with get_db_cursor() as cur:
        cur.execute(f"SELECT host_name, array_name, vendor FROM {schema}.hosts_cache")
        host_rows = cur.fetchall()

    keys = {k for (h, _, _) in host_rows for k in cmdb.host_keys(h)}
    profiles = cmdb.profiles(keys)

    servers: Dict[str, dict] = {}
    unmatched, hypervisors, env_counts = set(), set(), {}
    for host_name, array_name, vendor in host_rows:
        prof = cmdb.profile_for(host_name, profiles)
        if cmdb.is_hypervisor(host_name, prof):
            hypervisors.add(host_name)
            continue
        if not prof or not prof.get("cmdb_name"):
            unmatched.add(host_name)
            continue
        key = prof["cmdb_name"].upper()
        s = servers.get(key)
        if s is None:
            env_counts[prof.get("environment") or "Unknown"] = env_counts.get(prof.get("environment") or "Unknown", 0) + 1
            s = servers[key] = {
                "server": prof["cmdb_name"], "environment": prof.get("environment"),
                "support_group": prof.get("support_group"), "physical_virtual": prof.get("physical_virtual"),
                "os": prof.get("os"), "apps": [a["acronym"] for a in prof.get("apps", [])],
                "sox": prof.get("sox", False), "bia": prof.get("bia", False), "critical": prof.get("critical", False),
                "arrays": set(), "vendors": set(), "array_hosts": set(),
            }
        s["arrays"].add(array_name)
        s["vendors"].add(vendor)
        s["array_hosts"].add(host_name)

    in_scope = {k: v for k, v in servers.items() if env == "ALL" or (v["environment"] or "") == env}

    jobs: Dict[str, tuple] = {}
    data_since = None
    with get_db_cursor() as cur:
        if in_scope:
            cur.execute_native(
                "SELECT upper(split_part(client_name, '.', 1)) AS k, "
                "max(start_time) FILTER (WHERE job_status = ANY(%s)) AS last_ok, "
                "max(start_time) AS last_job, "
                "(array_agg(job_status ORDER BY start_time DESC))[1] AS last_status, "
                "count(*) FILTER (WHERE start_time >= now() - make_interval(days => %s)) AS jobs_window, "
                "count(*) FILTER (WHERE start_time >= now() - make_interval(days => %s) "
                "                 AND job_status = 'Failed') AS failed_window "
                f"FROM {JOBS_TABLE} WHERE upper(split_part(client_name, '.', 1)) = ANY(%s) GROUP BY 1",
                (list(OK_STATUSES), days, days, list(in_scope)))
            jobs = {r[0]: r[1:] for r in cur.fetchall()}
        cur.execute_native(f"SELECT min(start_time) FROM {JOBS_TABLE}")
        data_since = cur.fetchone()[0]

    now = datetime.now(timezone.utc)
    rows, summary = [], {"servers": 0, "protected": 0, "at_risk": 0, "not_backed_up": 0,
                         "sox_gaps": 0, "critical_gaps": 0}
    for key, s in in_scope.items():
        last_ok, last_job, last_status, jobs_window, failed_window = jobs.get(key, (None, None, None, 0, 0))
        if last_job is None:
            status = "not_backed_up"
        elif last_ok is not None and (now - last_ok).total_seconds() <= days * 86400:
            status = "protected"
        else:
            status = "at_risk"
        summary["servers"] += 1
        summary[status] += 1
        if status != "protected":
            summary["sox_gaps"] += int(bool(s["sox"]))
            summary["critical_gaps"] += int(bool(s["critical"] or s["bia"]))
        rows.append({
            **{k: v for k, v in s.items() if k not in ("arrays", "vendors", "array_hosts")},
            "arrays": sorted(s["arrays"]), "vendors": sorted(s["vendors"]),
            "array_hosts": sorted(s["array_hosts"])[:10],
            "status": status,
            "last_success": iso_utc(last_ok), "last_job": iso_utc(last_job), "last_job_status": last_status,
            "jobs_window": int(jobs_window or 0), "failed_window": int(failed_window or 0),
        })
    order = {"not_backed_up": 0, "at_risk": 1, "protected": 2}
    rows.sort(key=lambda r: (order[r["status"]], not r["sox"], not (r["critical"] or r["bia"]), r["server"]))
    return {
        "generated_at": iso_utc(now),
        "environment": env,
        "days": days,
        "data_since": iso_utc(data_since),
        "summary": {**summary, "array_hosts_not_in_cmdb": len(unmatched),
                    "hypervisors_excluded": len(hypervisors)},
        "environments": dict(sorted(env_counts.items(), key=lambda kv: -kv[1])),
        "rows": rows,
    }


@router.get("/coverage")
async def backup_coverage(
    env: str = Query("PRODUCTION", description="CMDB environment (STATUS), or ALL"),
    days: int = Query(7, description="Backed up within: 1, 3, 7, 14 or 30 days"),
):
    """Servers behind ORBITS array hosts, matched to the CMDB and to Commvault jobs."""
    _require_postgres()
    if days not in COVERAGE_DAYS:
        raise HTTPException(422, f"days must be one of {', '.join(map(str, COVERAGE_DAYS))}")
    env = (env or "PRODUCTION").strip().upper()[:40] or "PRODUCTION"
    key = ("coverage", env, days)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
    if hit and now - hit[0] < COVERAGE_CACHE_TTL_S:
        return hit[1]
    try:
        data = await run_in_threadpool(_query_coverage, env, days)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Backup coverage query failed: {type(e).__name__}: {str(e)[:200]}")
    with _cache_lock:
        if len(_cache) > 64:
            _cache.clear()
        _cache[key] = (now, data)
    return data



# ── Trends ───────────────────────────────────────────────────────────────────
# Longer-range views from the Commvault report tables another team loads into stormart
# (SELECT-only, like the rest of this module):
#   stormart."CVLT_dailyJobSummaryTotals"            daily job counts + success rate (since 2024-03)
#   stormart."CVLT_diskLibraryGrowthTrend"           monthly consumed / total space per disk library
#   stormart.pbi_cvlt_failed_3_days                  subclients whose backups failed 3 days running
#   stormart.pbi_cvlt_bp_incidents                   ServiceNow incidents raised for backup failures
#   stormart."CVLT_capacityLicenseByAgentGrowthTrend" monthly licensed capacity per agent
# Library capacity is the latest month's figure: earlier months carry one fleet-wide value
# for every library, so only the consumed series is used for the trend.
TB_PER_MB = 1 / 1024 ** 2          # MB -> TiB
LIB_TREND_MONTHS = 6
LIB_WARN_PCT, LIB_CRIT_PCT = 85, 95
LIB_FULL_WARN_MONTHS, LIB_FULL_CRIT_MONTHS = 12, 6
INSIGHTS_CACHE_TTL_S = 600

TREND_SQL = """
SELECT DISTINCT ON ("captureTime"::date) "captureTime"::date, "successRate", "Completed", "CWE", "CWW",
       "Failed", "Killed", "NoRun", "Delayed", "Committed"
FROM stormart."CVLT_dailyJobSummaryTotals"
ORDER BY "captureTime"::date, "captureTime" DESC
"""
LIBRARY_SQL = """
SELECT "libraryName", month, "consumedSpaceMB", "totalSpaceMB"
FROM stormart."CVLT_diskLibraryGrowthTrend" ORDER BY "libraryName", month
"""
FAILED3_SQL = "SELECT client, agent, subclient FROM stormart.pbi_cvlt_failed_3_days"
INCIDENT_SQL = 'SELECT "INC", url, "check", "failureReason" FROM stormart.pbi_cvlt_bp_incidents'
LICENSE_SQL = """
SELECT agent, month, "usedCapacityMB" FROM stormart."CVLT_capacityLicenseByAgentGrowthTrend"
ORDER BY agent, month
"""


def slope_per_month(points: List[float]) -> Optional[float]:
    """Least-squares slope of evenly spaced monthly values (None with fewer than 3)."""
    n = len(points)
    if n < 3:
        return None
    mx, my = (n - 1) / 2, sum(points) / n
    den = sum((i - mx) ** 2 for i in range(n))
    return sum((i - mx) * (y - my) for i, y in enumerate(points)) / den


def rate_library(used_pct: Optional[float], full_in_months: Optional[float]) -> Tuple[str, str]:
    if used_pct is None:
        return "ok", "No capacity reported"
    if used_pct >= LIB_CRIT_PCT:
        return "critical", f"{used_pct:.0f}% used"
    if full_in_months is not None and full_in_months <= LIB_FULL_CRIT_MONTHS:
        return "critical", f"Full in about {max(round(full_in_months), 1)} month{'' if round(full_in_months) == 1 else 's'} at the current rate"
    if used_pct >= LIB_WARN_PCT:
        return "warning", f"{used_pct:.0f}% used"
    if full_in_months is not None and full_in_months <= LIB_FULL_WARN_MONTHS:
        return "warning", f"Full in about {round(full_in_months)} months at the current rate"
    return "ok", "Shrinking or flat" if full_in_months is None else f"Full in about {round(full_in_months)} months"


def parse_check(check: str) -> dict:
    """'client:agent:instance:backupset:subclient' (the pipeline's incident key)."""
    parts = (check or "").split(":")
    parts += [""] * (5 - len(parts))
    return {"client": parts[0], "agent": parts[1], "instance": parts[2], "backupset": parts[3],
            "subclient": ":".join(parts[4:]).strip(":")}


def clean_reason(text: Optional[str]) -> str:
    t = re.sub(r"<br\s*/?>", " ", text or "", flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    return re.sub(r"\s+", " ", t).strip()[:400]


def safe_url(url: Optional[str]) -> Optional[str]:
    u = (url or "").strip()
    return u if re.match(r"^https://[a-z0-9.-]+\.service-now\.com/", u, re.I) else None


def _profile(client: str, profiles: dict) -> Optional[dict]:
    from app.services import cmdb
    p = cmdb.profile_for(client, profiles)
    return None if p is None else {
        "environment": p.get("environment"), "support_group": p.get("support_group"),
        "apps": p.get("apps", []), "sox": p.get("sox", False), "critical": p.get("critical", False),
        "decom": cmdb.is_decom(p),
    }


def _query_insights() -> dict:
    def run(sql: str):
        with get_db_cursor() as cur:
            cur.execute_native(sql)
            return cur.fetchall()

    sources: Dict[str, str] = {}
    out: dict = {"generated_at": iso_utc(datetime.now(timezone.utc))}

    def section(name, fn):
        try:
            fn()
            sources[name] = "ok"
        except Exception as e:
            sources[name] = "unavailable"
            out.setdefault("errors", {})[name] = f"{type(e).__name__}: {str(e)[:160]}"

    def trend():
        series = []
        for d, rate, comp, cwe, cww, failed, killed, norun, delayed, committed in run(TREND_SQL):
            series.append({"date": d.isoformat(), "success_rate": _num(rate), "completed": comp, "cwe": cwe,
                           "cww": cww, "failed": failed, "killed": killed, "no_run": norun,
                           "delayed": delayed, "committed": committed})
        by_year: Dict[str, List[float]] = {}
        for p in series:
            if p["success_rate"] is not None:
                by_year.setdefault(p["date"][:4], []).append(float(p["success_rate"]))
        rates = [float(p["success_rate"]) for p in series if p["success_rate"] is not None]
        last = series[-1] if series else None
        out["success"] = {
            "series": series,
            "last": last,
            "avg_30d": round(sum(rates[-30:]) / len(rates[-30:]), 2) if rates else None,
            "avg_prev_30d": round(sum(rates[-60:-30]) / len(rates[-60:-30]), 2) if len(rates) > 30 else None,
            "by_year": {y: round(sum(v) / len(v), 2) for y, v in sorted(by_year.items())},
            "since": series[0]["date"] if series else None,
        }

    def libraries():
        rows: Dict[str, List[tuple]] = {}
        for name, month, used, total in run(LIBRARY_SQL):
            rows.setdefault(name, []).append((month, used, total))
        latest = max((r[-1][0] for r in rows.values()), default=None)
        libs, retired = [], []
        for name, pts in rows.items():
            month, used, total = pts[-1]
            if month != latest:
                retired.append({"name": name, "last_month": month.isoformat()})
                continue
            used_tb = float(used or 0) * TB_PER_MB
            total_tb = float(total or 0) * TB_PER_MB or None
            recent = [float(u or 0) * TB_PER_MB for _, u, _ in pts[-LIB_TREND_MONTHS:]]
            slope = slope_per_month(recent)
            pct = round(used_tb / total_tb * 100, 1) if total_tb else None
            full_in = (total_tb - used_tb) / slope if total_tb and slope and slope > 0 else None
            level, reason = rate_library(pct, full_in)
            libs.append({
                "name": name, "used_tb": round(used_tb, 2), "total_tb": round(total_tb, 2) if total_tb else None,
                "used_pct": pct, "trend_tb_per_month": round(slope, 2) if slope is not None else None,
                "change_12m_tb": round(used_tb - float(pts[-12:][0][1] or 0) * TB_PER_MB, 2) if len(pts) > 1 else None,
                "full_in_months": round(full_in, 1) if full_in is not None else None,
                "level": level, "reason": reason,
                "series": [{"month": m.isoformat(), "used_tb": round(float(u or 0) * TB_PER_MB, 2)} for m, u, _ in pts],
            })
        order = {"critical": 0, "warning": 1, "ok": 2}
        libs.sort(key=lambda x: (order[x["level"]], -(x["used_pct"] or 0)))
        tot_used = sum(x["used_tb"] for x in libs)
        tot_cap = sum(x["total_tb"] or 0 for x in libs)
        out["libraries"] = {"month": latest.isoformat() if latest else None, "items": libs, "retired": retired,
                            "used_tb": round(tot_used, 1), "total_tb": round(tot_cap, 1),
                            "used_pct": round(tot_used / tot_cap * 100, 1) if tot_cap else None}

    incidents_by_client: Dict[str, List[dict]] = {}

    def incidents():
        items = []
        for inc, url, check, reason in run(INCIDENT_SQL):
            c = parse_check(check)
            item = {"number": inc, "url": safe_url(url), **c, "reason": clean_reason(reason)}
            items.append(item)
            incidents_by_client.setdefault(c["client"].lower(), []).append(item)
        items.sort(key=lambda i: i["number"] or "", reverse=True)
        out["incidents"] = items

    def failing():
        out["failing_3_days"] = [{"client": c, "agent": a, "subclient": s} for c, a, s in run(FAILED3_SQL)]

    def licenses():
        rows: Dict[str, List[tuple]] = {}
        for agent, month, used in run(LICENSE_SQL):
            rows.setdefault(agent, []).append((month, float(used or 0) * TB_PER_MB))
        latest = max((r[-1][0] for r in rows.values()), default=None)
        items = []
        for agent, pts in rows.items():
            if pts[-1][0] != latest:
                continue
            base = pts[-13][1] if len(pts) >= 13 else pts[0][1]
            items.append({"agent": agent, "used_tb": round(pts[-1][1], 2),
                          "change_12m_tb": round(pts[-1][1] - base, 2),
                          "since": (pts[-13][0] if len(pts) >= 13 else pts[0][0]).isoformat()})
        items.sort(key=lambda x: -x["used_tb"])
        out["licenses"] = {"month": latest.isoformat() if latest else None, "items": items,
                           "used_tb": round(sum(x["used_tb"] for x in items), 1)}

    for name, fn in (("success", trend), ("libraries", libraries), ("incidents", incidents),
                     ("failing_3_days", failing), ("licenses", licenses)):
        section(name, fn)

    # CMDB context for the clients in trouble, and their open incidents.
    clients = {x["client"] for x in out.get("failing_3_days", [])} | {x["client"] for x in out.get("incidents", [])}
    profiles: dict = {}
    try:
        from app.services import cmdb
        profiles = cmdb.profiles({k for c in clients for k in cmdb.host_keys(c)})
    except Exception:
        profiles = {}
    for x in out.get("failing_3_days", []):
        x["cmdb"] = _profile(x["client"], profiles)
        x["incidents"] = [{"number": i["number"], "url": i["url"]}
                          for i in incidents_by_client.get(x["client"].lower(), [])
                          if i["agent"] == x["agent"]]
    for x in out.get("incidents", []):
        x["cmdb"] = _profile(x["client"], profiles)
    out["sources"] = sources
    out["thresholds"] = {"library_warn_pct": LIB_WARN_PCT, "library_crit_pct": LIB_CRIT_PCT,
                         "library_full_warn_months": LIB_FULL_WARN_MONTHS,
                         "library_full_crit_months": LIB_FULL_CRIT_MONTHS, "trend_months": LIB_TREND_MONTHS}
    return out


@router.get("/insights")
async def backup_insights():
    """Success-rate history, disk library capacity, repeat failures, incidents, licence use."""
    _require_postgres()
    key = ("insights",)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
    if hit and now - hit[0] < INSIGHTS_CACHE_TTL_S:
        return hit[1]
    try:
        data = await run_in_threadpool(_query_insights)
    except Exception as e:
        raise HTTPException(502, f"Backup trends query failed: {type(e).__name__}: {str(e)[:200]}")
    with _cache_lock:
        _cache[key] = (now, data)
    return data
