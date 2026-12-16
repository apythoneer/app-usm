"""
Object storage API (app/api/v1/object_storage.py): StorageGRID grids, tenants and
buckets from the storage-ops platform's tables. No database: a recording cursor
answers each SELECT.

    cd backend && python tests/test_object_storage_api.py
"""

import asyncio
from datetime import date, datetime, timedelta, timezone

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from fastapi import HTTPException

from app.api.v1 import object_storage as api
from app.core.config import get_settings

TIB = api.TIB
NOW = datetime.now(timezone.utc)
TODAY = NOW.date()


def days(n):
    return [TODAY - timedelta(days=i) for i in range(n)]


def grid_daily(key, start_tib, per_day):
    return [(key, d, (start_tib + per_day * (29 - i)) * TIB) for i, d in enumerate(days(30))]


def tenant_daily(key, acct, start_tib, per_day, n=30):
    return [(key, acct, d, (start_tib + per_day * (n - 1 - i)) * TIB) for i, d in enumerate(days(n))]


ANSWERS = [
    # (needle, rows) — first match wins, so the more specific needles come first
    ("storagegrid_dim_site", [("storagegrid:lumen-gp", "odc2"), ("storagegrid:lumen-gp", "ddc2"),
                              ("storagegrid:nadn1an01", "DDC1")]),
    ("storagegrid_dim_grid", [
        ("storagegrid:lumen-gp", "Lumen-GP", "GP", "11.9.0.14-2026", 2, 20, 12, "naom2an01",
         2900, date(2026, 12, 31), date(2026, 12, 31), "https://nadn2an01.corp.intranet"),
        ("storagegrid:nadn1an01", "LUMEN", "BCAR", "11.9.0.14-2026", 1, 10, 7, "nadn1an01",
         4100, date(2026, 12, 31), date(2026, 12, 31), "https://nadn1an01.corp.intranet"),
    ]),
    ("(target_key, snapshot_date) target_key, snapshot_date, data_bytes",
     grid_daily("storagegrid:nadn1an01", 1400, 9.0) + grid_daily("storagegrid:lumen-gp", 1800, -0.05)),
    ("storagegrid_fact_grid_capacity", [
        ("storagegrid:lumen-gp", 4800 * TIB, 3000 * TIB, 1800 * TIB, 3, 24, 20, 34, "4+1", NOW),
        ("storagegrid:nadn1an01", 3000 * TIB, 1350 * TIB, 1650 * TIB, 1, 28, 1, 1, "2+1", NOW - timedelta(days=3)),
    ]),
    ("storagegrid_fact_node_storage", [("storagegrid:lumen-gp", 12, 0, 0, NOW),
                                       ("storagegrid:nadn1an01", 7, 2, 113, NOW)]),
    ("(target_key, account_id, snapshot_date)",
     tenant_daily("storagegrid:lumen-gp", "A1", 150, 1.0) + tenant_daily("storagegrid:lumen-gp", "A2", 10, 0.0)
     + tenant_daily("storagegrid:lumen-gp", "A3", 50, 0.0, n=5)),
    ("storagegrid_fact_tenant_usage", [
        # fast grower at 179 of 200 TiB (89.5 %): full in ~21 days -> critical
        ("storagegrid:lumen-gp", "A1", "Data  Lake", 179 * TIB, 1000, 2, 200 * TIB, NOW, NOW),
        # 82 % of quota, flat -> warning
        ("storagegrid:lumen-gp", "A2", "CRX Archive", 8.2 * TIB, 500, 1, 10 * TIB, NOW, NOW),
        # under quota, too little history for a trend -> healthy
        ("storagegrid:lumen-gp", "A3", "Leia", 50 * TIB, 10, 1, 100 * TIB, NOW, NOW),
        ("storagegrid:nadn1an01", "C1", "Commvault  DDC1", 1300 * TIB, 9000, 1, None, NOW, NOW),
    ]),
    ("bucket_name, snapshot_date, data_bytes", [("storagegrid:lumen-gp", "A1", "lake-prd", TODAY - timedelta(days=29), 140 * TIB)]),
    ("storagegrid_fact_bucket_usage", [
        ("storagegrid:lumen-gp", "A1", "lake-dev", 9 * TIB, 10, False, True, "lumen-it-1", NOW),
        ("storagegrid:lumen-gp", "A1", "lake-prd", 170 * TIB, 990, True, False, "lumen-it-1", NOW),
    ]),
]


class Cursor:
    def __init__(self, answers=ANSWERS):
        self.answers, self.calls, self._rows = answers, [], []

    def execute(self, sql, params=None):
        self.calls.append(" ".join(sql.split()))
        self._rows = [("nadn1an01", 1), ("naom2an01", 0), ("nadn2an01", 0)]
        return self

    def execute_native(self, sql, params=None):
        flat = " ".join(sql.split())
        self.calls.append(flat)
        self._rows = next((list(rows) for needle, rows in self.answers if needle in flat), [])
        return self

    def fetchall(self):
        return list(self._rows)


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


def _tenant(d, name):
    return next(t for t in d["tenants"] if t["name"] == name)


def test_grids_named_by_site_and_matched_to_orbits():
    d = _with(Cursor(), api._collect)
    gp, ddc = d["grids"]                       # not monitored first
    assert gp["label"] == "Lumen-GP" and gp["monitored_as"] is None
    assert gp["in_inventory"] == ["nadn2an01", "naom2an01"]     # known to ORBITS, but disabled
    assert gp["sites"] == ["DDC2", "ODC2"] and gp["version"] == "11.9.0.14"
    assert ddc["label"] == "DDC1" and ddc["monitored_as"] == "nadn1an01"


def test_grid_capacity_licence_and_fill_date():
    d = _with(Cursor(), api._collect)
    gp, ddc = d["grids"]
    assert ddc["used_tb"] == 1650.0 and ddc["free_tb"] == 1350.0 and ddc["used_pct"] == 55.0
    assert ddc["license_used_pct"] == round(1650 * TIB / 1e12 / 4100 * 100, 1)
    assert ddc["growth_per_day_tb"] == 9.0 and ddc["full_in_days"] == 150     # 1350 TiB free / 9 a day
    assert gp["full_in_days"] is None                                          # shrinking
    assert ddc["objects_lost"] == 2 and ddc["ilm_awaiting"] == 113
    assert ddc["stale"] and not gp["stale"]                                    # 3 days old
    assert gp["metadata_used_pct"] == 12.5


def test_tenants_rated_against_quota_and_trend():
    d = _with(Cursor(), api._collect)
    lake = _tenant(d, "Data Lake")                         # whitespace collapsed
    assert lake["level"] == "critical" and lake["quota_pct"] == 89.5
    assert lake["full_in_days"] == 21 and lake["reason"] == "90% of quota; full in about 21 days at the 30-day rate"
    assert lake["growth_tb"] == 29.0 and lake["growth_per_day_tb"] == 1.0
    crx = _tenant(d, "CRX Archive")
    assert crx["level"] == "warning" and crx["full_in_days"] is None and crx["reason"] == "82% of quota"
    assert api.rate_tenant(80.5, 100, 0, get_settings())["reason"] == "81% of quota"     # half up, like the UI
    leia = _tenant(d, "Leia")
    assert leia["level"] == "healthy" and leia["growth_tb"] is None       # 5 days: no trend yet
    cv = _tenant(d, "Commvault DDC1")
    assert cv["level"] == "unrated" and cv["reason"] == "No quota set" and cv["grid_label"] == "DDC1"
    assert [t["level"] for t in d["tenants"]] == ["critical", "warning", "healthy", "unrated"]
    assert d["counts"] == {"critical": 1, "warning": 1, "healthy": 1, "unrated": 1}


def test_buckets_belong_to_their_tenant_largest_first():
    d = _with(Cursor(), api._collect)
    b = _tenant(d, "Data Lake")["buckets"]
    assert [x["name"] for x in b] == ["lake-prd", "lake-dev"]
    assert b[0]["growth_tb"] == 30.0 and b[0]["versioning"] == "Enabled"
    assert b[1]["growth_tb"] is None and b[1]["versioning"] == "Suspended"
    assert _tenant(d, "CRX Archive")["buckets"] == []


def test_rating_rules():
    st = get_settings()
    assert api.rate_tenant(5, None, 1, st)["level"] == "unrated"
    full = api.rate_tenant(100, 100, 0, st)
    assert full["level"] == "critical" and full["full_in_days"] == 0 and full["reason"].endswith("full now")
    slow = api.rate_tenant(10, 100, 1e-9, st)                    # centuries away: no projection
    assert slow["full_in_days"] is None and slow["level"] == "healthy"
    soon = api.rate_tenant(10, 100, 1.0, st)                     # 90 days at 1/day -> warning
    assert soon["level"] == "warning" and soon["full_in_days"] == 90


def test_trend_needs_two_weeks():
    assert api.trend([(d, 1.0) for d in days(13)]) == (None, None)
    change, slope = api.trend([(d, float(i)) for i, d in enumerate(reversed(days(20)))])
    assert change == 19.0 and abs(slope - 1.0) < 1e-9


def test_queries_are_read_only_and_skip_descriptions():
    cur = Cursor()
    _with(cur, api._collect)
    assert all(s.upper().startswith("SELECT") for s in cur.calls)
    assert not any("description" in s for s in cur.calls)
    native = [s for s in cur.calls if "stormart." in s]
    assert all("is_current AND NOT is_deleted" in s or "snapshot_date >= CURRENT_DATE" in s for s in native)


def test_endpoint_needs_postgres_and_caches():
    try:
        _with(Cursor(), lambda: asyncio.run(api.object_storage()), postgres=False)
        raise AssertionError("served without Postgres")
    except HTTPException as e:
        assert e.status_code == 503
    a, b = _with(Cursor(), lambda: (asyncio.run(api.object_storage()), asyncio.run(api.object_storage())))
    assert a is b


if __name__ == "__main__":
    run_tests(dict(globals()), "object storage API")
