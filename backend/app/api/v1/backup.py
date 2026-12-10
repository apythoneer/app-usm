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
  GET /backup/jobs    KPIs, status / workload breakdowns, dedupe trend and the
                      newest job rows for a window + optional client/status filter
  GET /backup/status  pipeline freshness: last run, last loaded row
"""

import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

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
