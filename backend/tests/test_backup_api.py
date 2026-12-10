"""
Backup Operations API (app/api/v1/backup.py): read-only native-Postgres queries
over stormart.cvlt_backupjobsummary / cvlt_job_runs. No database: a recording
cursor answers each SELECT.

    cd backend && python tests/test_backup_api.py
"""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from fastapi import HTTPException

from app.api.v1 import backup as api


class NativeCursor:
    """execute_native() recorder; `answers` maps an SQL substring -> (columns, rows)."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []
        self.description, self._rows = [], []

    def execute_native(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))
        for key, (cols, rows) in self.answers.items():
            if key in sql:
                self.description = [(c,) for c in cols]
                self._rows = list(rows)
                return self
        self.description, self._rows = [], []
        return self

    def fetchall(self):
        return list(self._rows)


T0 = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)
JOB_ANSWERS = {
    "count(DISTINCT client_name)": (["total", "clients", "data_bytes", "written_bytes", "avg_dedup"],
                                    [(3, 2, Decimal("1024"), Decimal("512"), Decimal("71.5"))]),
    "GROUP BY job_status": (["job_status", "n"], [("Completed", 2), ("Failed", 1)]),
    "GROUP BY workload": (["workload", "n", "failed"], [("Oracle", 3, 1)]),
    "date_trunc": (["bucket", "avg_dedup", "n"], [(T0, Decimal("70.0"), 3)]),
    "ORDER BY start_time DESC": (
        ["job_id", "client_name", "workload", "agent", "subclient", "start_time", "end_time",
         "duration_mins", "data_bytes", "job_status", "failure_reason"],
        [(58103198, "usidcora100", "Oracle", "Oracle Database", "(command line)", T0, T0,
          Decimal("2.0"), Decimal("0"), "Failed", "Database status = SHUTDOWN")]),
}


def _with(cur, fn, postgres=True):
    orig = (api.get_db_cursor, api.is_postgres)
    api.get_db_cursor = fake_cursor(cur)
    api.is_postgres = lambda: postgres
    api._cache.clear()
    try:
        return fn()
    finally:
        api.get_db_cursor, api.is_postgres = orig
        api._cache.clear()


def test_jobs_shape_and_types():
    cur = NativeCursor(JOB_ANSWERS)
    d = _with(cur, lambda: api._query_jobs(1, "", [], 300))
    assert d["total"] == 3 and d["clients"] == 2
    assert d["data_bytes"] == 1024.0 and isinstance(d["avg_dedup"], float)
    assert d["by_status"] == {"Completed": 2, "Failed": 1}
    assert d["bucket"] == "hour" and d["dedup_series"][0]["bucket"] == "2026-12-10T16:00:00Z"
    row = d["rows"][0]
    assert row["start_time"] == "2026-12-10T16:00:00Z" and row["duration_mins"] == 2.0
    assert len(cur.calls) == 5
    assert all(sql.lstrip().upper().startswith("SELECT") for sql, _ in cur.calls)


def test_filters_are_bound_parameters():
    cur = NativeCursor(JOB_ANSWERS)
    d = _with(cur, lambda: api._query_jobs(30, "ora_1%", ["Failed"], 50))
    assert d["bucket"] == "day"
    sql, params = cur.calls[0]
    assert "client_name ILIKE %s" in sql and "job_status = ANY(%s)" in sql
    # LIKE wildcards in the search text are escaped, not interpreted
    assert params == (30, "%ora\\_1\\%%", ["Failed"])
    assert "ora_1" not in sql   # never interpolated into the SQL text
    # the row query carries the limit last; the trend query the bucket first
    assert cur.calls[4][1][-1] == 50 and cur.calls[3][1][0] == "day"


def test_window_and_engine_are_validated():
    try:
        _with(NativeCursor(JOB_ANSWERS), lambda: asyncio.run(api.backup_jobs(window=5, client=None, status=None, limit=10)))
        raise AssertionError("window=5 accepted")
    except HTTPException as e:
        assert e.status_code == 422
    try:
        _with(NativeCursor(JOB_ANSWERS),
              lambda: asyncio.run(api.backup_jobs(window=1, client=None, status=None, limit=10)), postgres=False)
        raise AssertionError("served without Postgres")
    except HTTPException as e:
        assert e.status_code == 503


def test_jobs_endpoint_caches_identical_queries():
    cur = NativeCursor(JOB_ANSWERS)

    def twice():
        a = asyncio.run(api.backup_jobs(window=7, client=" Ora ", status="Failed,Completed", limit=10))
        b = asyncio.run(api.backup_jobs(window=7, client="ora", status="Completed,Failed", limit=10))
        return a, b
    a, b = _with(cur, twice)
    assert a is b and len(cur.calls) == 5   # second call served from cache


def test_status_reports_the_last_traceback_line():
    tb = ("Traceback (most recent call last):\n  File \"/app/x.py\", line 160\n"
          "    response.raise_for_status()\nrequests.exceptions.HTTPError: 500 Server Error\n")
    cur = NativeCursor({
        "WHERE status = 'success'": (["finished_at"], [(T0,)]),
        "cvlt_job_runs": (["started_at", "finished_at", "status", "error"], [(T0, T0, "failed", tb)]),
        "max(created_at)": (["last_loaded"], [(T0,)]),
    })
    d = _with(cur, api._query_status)
    assert d["last_run"]["status"] == "failed"
    assert d["last_run"]["error"] == "requests.exceptions.HTTPError: 500 Server Error"
    assert d["last_success_at"] == "2026-12-10T16:00:00Z" and d["last_loaded_at"] == "2026-12-10T16:00:00Z"


if __name__ == "__main__":
    run_tests(dict(globals()), "backup API")
