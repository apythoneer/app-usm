"""
Backup trends (app/api/v1/backup.py /backup/insights): success-rate history, disk library
capacity + fill forecast, repeat failures, incidents and licence use from the Commvault
report tables. No database: a scripted cursor answers each query by SQL substring.

    cd backend && python tests/test_backup_insights.py
"""

import asyncio
from datetime import date
from decimal import Decimal

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from fastapi import HTTPException

from app.api.v1 import backup as api
from app.services import cmdb

TIB_MB = 1024 ** 2          # 1 TiB in MB


class Cur:
    def __init__(self, answers):
        self.answers, self._rows = answers, []

    def execute_native(self, sql, params=None):
        for key, rows in self.answers.items():
            if key in sql:
                if isinstance(rows, Exception):
                    raise rows
                self._rows = list(rows)
                return self
        self._rows = []
        return self

    def fetchall(self):
        return list(self._rows)


def months(n, start=1):
    return [date(2026, m, 1) for m in range(start, start + n)]


ANSWERS = {
    "CVLT_dailyJobSummaryTotals": [  # date, rate, completed, cwe, cww, failed, killed, norun, delayed, committed
        (date(2024, 12, 30), Decimal("99.80"), 100, 0, 0, 1, 0, 0, 0, 0),
        (date(2025, 12, 30), Decimal("99.60"), 100, 0, 0, 1, 0, 0, 0, 0),
        (date(2026, 12, 29), Decimal("97.00"), 100, 2, 0, 3, 0, 1, 0, 0),
        (date(2026, 12, 30), Decimal("99.00"), 100, 1, 0, 1, 0, 0, 0, 0),
    ],
    "CVLT_diskLibraryGrowthTrend": (
        # growing 10 TiB / month on 100 TiB: 80 used -> full in 2 months (critical)
        [("DiskLib_fast", m, (30 + 10 * i) * TIB_MB, 100 * TIB_MB) for i, m in enumerate(months(6, 1))]
        # 90% used, flat: warning on percentage
        + [("DiskLib_full", m, 90 * TIB_MB, 100 * TIB_MB) for m in months(6, 1)]
        # shrinking
        + [("DiskLib_quiet", m, (50 - 5 * i) * TIB_MB, 200 * TIB_MB) for i, m in enumerate(months(6, 1))]
        # no row in the latest month: retired
        + [("DiskLib_gone", m, 10 * TIB_MB, 100 * TIB_MB) for m in months(3, 1)]
    ),
    "pbi_cvlt_failed_3_days": [("ora1", "Oracle Database", "default"), ("web9", "Linux File System", "default")],
    "pbi_cvlt_bp_incidents": [  # INC, url, check, failureReason
        ("INC0000002", "https://mysupportdesk.service-now.com/nav_to.do?uri=x",
         "ora1:Oracle Database:orcl:default:default", "Database status = SHUTDOWN.<br/>Source: cv1"),
        ("INC0000001", "javascript:alert(1)", "web9:Linux File System:DefaultInstanceName:defaultBackupSet:default",
         "<b>Killed</b> by system"),
    ],
    "CVLT_capacityLicenseByAgentGrowthTrend": (
        [("Oracle Database", m, (100 + 10 * i) * TIB_MB) for i, m in enumerate(months(12, 1))]
        + [("SQL Server", m, 50 * TIB_MB) for m in months(12, 1)]
        + [("Old Agent", m, 5 * TIB_MB) for m in months(3, 1)]
    ),
}

PROFILES = {"ORA1": {"cmdb_name": "ora1", "environment": "PRODUCTION", "support_group": "NA DBA", "sox": True,
                     "bia": False, "critical": True,
                     "apps": [{"acronym": "BILL", "name": "Billing", "sox": True, "bia": False, "critical": True, "tier": None}]}}


def _query(answers=ANSWERS):
    restore = [(api, "get_db_cursor", api.get_db_cursor), (cmdb, "profiles", cmdb.profiles)]
    api.get_db_cursor = fake_cursor(Cur(answers))
    cmdb.profiles = lambda keys: {k: v for k, v in PROFILES.items() if k in keys}
    try:
        return api._query_insights()
    finally:
        for mod, name, val in restore:
            setattr(mod, name, val)


def test_success_history():
    s = _query()["success"]
    assert s["since"] == "2024-12-30" and len(s["series"]) == 4
    assert s["by_year"] == {"2024": 99.8, "2025": 99.6, "2026": 98.0}
    assert s["last"]["success_rate"] == 99.0 and s["last"]["failed"] == 1
    assert s["avg_30d"] == round((99.8 + 99.6 + 97 + 99) / 4, 2) and s["avg_prev_30d"] is None


def test_libraries_forecast_and_levels():
    lib = _query()["libraries"]
    items = {x["name"]: x for x in lib["items"]}
    assert lib["month"] == "2026-06-01" and [r["name"] for r in lib["retired"]] == ["DiskLib_gone"]
    fast = items["DiskLib_fast"]
    assert fast["used_tb"] == 80 and fast["trend_tb_per_month"] == 10 and fast["full_in_months"] == 2
    assert fast["level"] == "critical" and "2 months" in fast["reason"]
    assert items["DiskLib_full"]["level"] == "warning" and items["DiskLib_full"]["reason"] == "90% used"
    assert items["DiskLib_quiet"]["level"] == "ok" and items["DiskLib_quiet"]["full_in_months"] is None
    assert [x["name"] for x in lib["items"]][0] == "DiskLib_fast"
    assert lib["used_tb"] == 80 + 90 + 25 and lib["total_tb"] == 400
    assert api.slope_per_month([1, 2]) is None


def test_failures_incidents_and_cmdb():
    d = _query()
    inc = {i["number"]: i for i in d["incidents"]}
    assert list(inc) == ["INC0000002", "INC0000001"]
    assert inc["INC0000002"]["client"] == "ora1" and inc["INC0000002"]["agent"] == "Oracle Database"
    assert inc["INC0000002"]["reason"] == "Database status = SHUTDOWN. Source: cv1"
    assert inc["INC0000001"]["url"] is None and inc["INC0000001"]["reason"] == "Killed by system"
    fail = {x["client"]: x for x in d["failing_3_days"]}
    assert fail["ora1"]["cmdb"]["sox"] and fail["ora1"]["cmdb"]["apps"][0]["acronym"] == "BILL"
    assert fail["ora1"]["incidents"] == [{"number": "INC0000002", "url": inc["INC0000002"]["url"]}]
    assert fail["web9"]["cmdb"] is None and fail["web9"]["incidents"][0]["number"] == "INC0000001"
    assert api.parse_check("a:b")["subclient"] == ""


def test_licenses():
    lic = _query()["licenses"]
    items = {x["agent"]: x for x in lic["items"]}
    assert "Old Agent" not in items and list(items)[0] == "Oracle Database"
    assert items["Oracle Database"]["used_tb"] == 210 and items["Oracle Database"]["change_12m_tb"] == 110
    assert items["SQL Server"]["change_12m_tb"] == 0 and lic["used_tb"] == 260


def test_section_failure_is_isolated():
    d = _query(dict(ANSWERS, **{"CVLT_diskLibraryGrowthTrend": RuntimeError("permission denied")}))
    assert d["sources"]["libraries"] == "unavailable" and d["sources"]["success"] == "ok"
    assert "libraries" not in d and "permission denied" in d["errors"]["libraries"]


def test_endpoint_needs_postgres_and_caches():
    restore = (api.is_postgres, api._query_insights)
    calls = []
    api.is_postgres = lambda: False
    api._cache.clear()
    try:
        try:
            asyncio.run(api.backup_insights())
            raise AssertionError("expected 503")
        except HTTPException as e:
            assert e.status_code == 503
        api.is_postgres = lambda: True
        api._query_insights = lambda: calls.append(1) or {"ok": True}
        assert asyncio.run(api.backup_insights()) == {"ok": True}
        assert asyncio.run(api.backup_insights()) == {"ok": True} and len(calls) == 1
    finally:
        api.is_postgres, api._query_insights = restore
        api._cache.clear()


if __name__ == "__main__":
    run_tests(dict(globals()), "backup trends API")
