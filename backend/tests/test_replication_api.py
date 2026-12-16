"""
Replication health API (app/api/v1/replication.py): read-only native-Postgres queries
over the storage-ops platform's ZFS / Pure / HPE replication tables. No database: a
recording cursor answers each SELECT.

    cd backend && python tests/test_replication_api.py
"""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from fastapi import HTTPException

from app.api.v1 import replication as api

NOW = datetime(2026, 12, 16, 2, 30, tzinfo=timezone.utc)
DAY = 86400
FAILED = ("The most recent replication update failed because the package/target pool not found. "
          "See the replication documentation for more details.")
HPE_TARGET = {"mode": 3, "state": 3, "target": "02yn", "targetName": "02yn", "syncPeriod": 600}


class Cursor:
    """execute() answers the managed_arrays lookup; execute_native() the platform
    tables, matched by an SQL substring -> rows."""

    def __init__(self, answers, fail=()):
        self.answers, self.fail, self.calls, self._rows = answers, fail, [], []

    def execute(self, sql, params=None):
        self.calls.append(" ".join(sql.split()))
        self._rows = [("orbfp5587-c2", 1), ("oromp5585-c2", 1), ("DDCSWING", 0),
                      ("purecbs-gp-prod-eus2-14", 1), ("00f6", 1), ("02yn", 1), ("054d", 1)]
        return self

    def execute_native(self, sql, params=None):
        self.calls.append(" ".join(sql.split()))
        for key in self.fail:
            if key in sql:
                raise RuntimeError("relation does not exist")
        for key, rows in self.answers.items():
            if key in sql:
                self._rows = list(rows)
                return self
        self._rows = []
        return self

    def fetchall(self):
        return list(self._rows)


def zfs(project, result="success", lag=60, last_sync=NOW, offline=False):
    return ("zfs:orbfp5587-c2", project, "Pool2", project, "oromp5585_c2", "idle", offline, "Continuous",
            last_sync, NOW, result, lag, False, False, NOW)


ANSWERS = {
    "zfs_fact_replication_status": [
        zfs("ok-01"),
        zfs("rfprd2-02", result=FAILED, lag=3582565, last_sync=NOW - timedelta(days=41.5)),
        zfs("slow-01", lag=8 * 3600),
    ],
    "pure_fact_replica_link_lag": [
        # one link, reported by both ends
        ("pure:ddcswing", "L1", "ebs-captiva", "target-captiva", "outbound", "paused",
         5435049500, NOW - timedelta(days=62.9), NOW),
        ("pure:purecbs-gp-prod-eus2-14", "L1", "target-captiva", "ebs-captiva", "inbound", "paused",
         5435049500, NOW - timedelta(days=62.9), NOW),
        ("pure:ddcswing", "L2", "drs1d", "target-drs1d", "outbound", "replicating", 2000,
         NOW - timedelta(seconds=2), NOW),
    ],
    "hpe_dim_remote_copy_group": [
        ("hpe:00f6", 7, "slctf01p", "slctf01p.r1", "PRIMARY", 12, [HPE_TARGET], NOW),
        ("hpe:02yn", 9, "slctf01p.r1", "slctf01p", "SECONDARY", 12, [{**HPE_TARGET, "targetName": "00f6"}], NOW),
    ],
    "hpe_fact_remote_copy_volume": [("hpe:00f6", 7, 12, Decimal("550.6"), NOW - timedelta(minutes=9), NOW)],
    "hpe_dim_remote_copy_link": [
        ("hpe:00f6", "02yn_0_1_1", "02yn", 1, 3, NOW),
        ("hpe:054d", "5464_0_3_1", "5464", 3, 4, NOW),
        ("hpe:054d", "5464_1_3_1", "5464", 3, 4, NOW),
    ],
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


def _by(d, **kw):
    return [i for i in d["items"] if all(i.get(k) == v for k, v in kw.items())]


def test_failures_pauses_and_lag_are_rated():
    d = _with(Cursor(ANSWERS), api._collect)
    assert d["sources"] == {"zfs": "ok", "pure": "ok", "hpe": "ok"}
    failed = _by(d, name="Pool2/rfprd2-02")[0]
    assert failed["level"] == "critical"
    assert failed["reason"].startswith("Last update failed: package/target pool not found")
    assert "41.5 days behind" in failed["reason"]
    # ZFS target names use '_' where ORBITS uses '-'
    assert failed["source"] == "orbfp5587-c2" and failed["target"] == "oromp5585-c2"
    assert _by(d, name="Pool2/slow-01")[0]["level"] == "warning"       # 8 h behind: over 6 h
    assert _by(d, name="Pool2/ok-01")[0]["level"] == "healthy"
    paused = _by(d, vendor="pure", name="ebs-captiva")[0]
    assert paused["level"] == "critical" and paused["reason"].startswith("Paused; replica 62.9 days behind")
    assert _by(d, vendor="pure", name="drs1d")[0]["level"] == "healthy"


def test_pure_link_is_shown_once_from_the_source_side():
    d = _with(Cursor(ANSWERS), api._collect)
    rows = _by(d, vendor="pure")
    assert len(rows) == 2
    captiva = _by(d, name="ebs-captiva")[0]
    assert captiva["source"] == "DDCSWING" and captiva["source_monitored"] is False
    assert captiva["target"] == "purecbs-gp-prod-eus2-14" and captiva["target_name"] == "target-captiva"


def test_hpe_groups_from_the_primary_side_and_unused_faulty_links():
    d = _with(Cursor(ANSWERS), api._collect)
    groups = _by(d, kind="Remote Copy group")
    assert len(groups) == 1                     # the secondary side is not repeated
    g = groups[0]
    assert (g["source"], g["target"], g["volumes"]) == ("00f6", "02yn", 12)
    assert g["level"] == "healthy" and g["mode"] == "Periodic, every 10 min"
    link = _by(d, kind="Remote Copy link")[0]
    assert link["source"] == "054d" and link["target"] == "5464" and link["level"] == "warning"
    assert "no Remote Copy group uses this link" in link["reason"]
    assert not _by(d, kind="Remote Copy link", source="00f6")   # 1 / 3 is healthy


def test_worst_first_and_counts():
    d = _with(Cursor(ANSWERS), api._collect)
    levels = [i["level"] for i in d["items"]]
    assert levels == sorted(levels, key=api.LEVELS.index)
    assert d["items"][0]["name"] == "ebs-captiva"           # longest-lagging critical first
    assert d["counts"] == {"critical": 2, "warning": 2, "healthy": 3}


def test_one_failing_source_does_not_hide_the_others():
    d = _with(Cursor(ANSWERS, fail=("pure_fact_replica_link_lag",)), api._collect)
    assert d["sources"]["pure"].startswith("failed") and d["sources"]["zfs"] == "ok"
    assert not _by(d, vendor="pure") and _by(d, vendor="oracle")


def test_queries_are_read_only_and_recent():
    cur = Cursor(ANSWERS)
    _with(cur, api._collect)
    assert all(sql.lstrip().upper().startswith("SELECT") for sql in cur.calls)
    native = [s for s in cur.calls if "stormart." in s]
    assert all("is_current AND NOT is_deleted" in s or "snapshot_date >= CURRENT_DATE" in s for s in native)


def test_endpoint_needs_postgres_and_caches():
    try:
        _with(Cursor(ANSWERS), lambda: asyncio.run(api.replication()), postgres=False)
        raise AssertionError("served without Postgres")
    except HTTPException as e:
        assert e.status_code == 503
    cur = Cursor(ANSWERS)
    a, b = _with(cur, lambda: (asyncio.run(api.replication()), asyncio.run(api.replication())))
    assert a is b


def test_lag_formatting():
    assert api.fmt_lag(2) == "2 s" and api.fmt_lag(550) == "9 min"
    assert api.fmt_lag(7944) == "2.2 h" and api.fmt_lag(3582565) == "41.5 days" and api.fmt_lag(None) == "unknown"


if __name__ == "__main__":
    run_tests(dict(globals()), "replication API")
