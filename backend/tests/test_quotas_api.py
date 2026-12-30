"""
NAS quotas API (app/api/v1/quotas.py): ONTAP and Unity tree quotas from the storage-ops
platform's tables, rated against their limits. No database: a recording cursor answers
each SELECT.

    cd backend && python tests/test_quotas_api.py
"""

import asyncio
from datetime import datetime, timedelta, timezone

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from fastapi import HTTPException

from app.api.v1 import quotas as api
from app.core.config import get_settings

GIB = 1024 ** 3
TIB = api.TIB
NOW = datetime.now(timezone.utc)
TODAY = NOW.date()
AGO = TODAY - timedelta(days=30)


def ontap(vu, qi, qtree, hard, used, soft=0, fh=None, fu=None, key="ontap:ddc-a400-cluster", svm="svm1", vol="vol1"):
    return (key, vu, qi, svm, vol, qtree, hard, soft, used, fh, fu, NOW)


ANSWERS = [
    ("ontap_dim_cluster", [("ontap:ddc-a400-cluster", "ddc-a400-cluster-mgmt", "https://nadnp01n1-rc.corp.intranet"),
                           ("ontap:netappcvogpprodeus201", "NetappCVOGPProdEUS201", "https://10.1.1.1")]),
    ("snapshot_date, space_used_bytes", [                       # 30-day baselines
        ("ontap:ddc-a400-cluster", "V", 2, AGO, 70 * GIB),           # +29 GiB in 30 days
        ("ontap:ddc-a400-cluster", "V", 3, TODAY - timedelta(days=5), 10 * GIB),  # too new
    ]),
    ("ontap_fact_quota_report", [
        ontap("V", 1, "over", 5 * GIB, 14 * GIB),                    # 280 % -> critical
        ontap("V", 2, "filling", 120 * GIB, 99 * GIB),               # 82.5 %, fills in ~22 days -> warning
        ontap("V", 3, "steady", 100 * GIB, 50 * GIB),                # healthy
        ontap("V", 4, "files", 100 * GIB, 10 * GIB, fh=1000, fu=995),  # 99.5 % of its file limit -> critical
        ontap("V", 5, "softy", 0, 170 * GIB, soft=5 * GIB),          # soft only, over it
        ontap("V", 6, "", 10 * GIB, 1 * GIB),                        # default rule: not listed
        ontap("V", 7, "tracking", 0, 3 * GIB),                       # no limit: not listed
        ontap("W", 1, "cvo-share", 20 * GIB, 19 * GIB, key="ontap:netappcvogpprodeus201", svm="s", vol="v"),
    ]),
    ("tree_quota_id, snapshot_date, size_used_bytes", []),
    ("unity_fact_tree_quota", [("unity:emmdp0328", "tq_1", "fs_39", "nas01", "/sapimages", 2800 * GIB, 0, 2295 * GIB, NOW)]),
]


class Cursor:
    def __init__(self, answers=ANSWERS):
        self.answers, self.calls, self._rows = answers, [], []

    def execute(self, sql, params=None):
        self.calls.append(" ".join(sql.split()))
        self._rows = [("nadnp01n1-rc", 1), ("nadnp01n2-rc", 1), ("ddc-a400-cluster-mgmt.corp.intranet", 1),
                      ("NetappCVOGPProdEUS201", 1), ("emmdp0328", 1), ("old-array", 0)]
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


def _item(d, name):
    return next(i for i in d["items"] if i["name"] == name)


def test_quotas_rated_against_limits_and_trend():
    d = _with(Cursor(), api._collect)
    over = _item(d, "over")
    assert over["level"] == "critical" and over["reason"] == "Over its hard limit (280%)" and over["full_in_days"] == 0
    filling = _item(d, "filling")
    assert filling["level"] == "warning" and filling["pct"] == 82.5
    assert filling["growth_days"] == 30 and filling["full_in_days"] == 22
    assert filling["reason"] == "83% of its limit; full in about 22 days at the 30-day rate"
    steady = _item(d, "steady")
    assert steady["level"] == "healthy" and steady["growth_tb"] is None      # 5 days of history: no trend
    files = _item(d, "files")
    assert files["level"] == "critical" and files["reason"] == "100% of its file limit"
    assert _item(d, "cvo-share")["level"] == "warning"                        # 95 %


def test_soft_only_quotas_listed_not_rated_and_the_rest_counted():
    d = _with(Cursor(), api._collect)
    soft = _item(d, "softy")
    assert soft["level"] == "soft" and soft["reason"] == "Over its soft limit (3,400%)" and soft["pct"] is None
    names = {i["name"] for i in d["items"]}
    assert "" not in names and "tracking" not in names
    assert d["counts"]["not_listed"] == 2 and d["counts"]["soft_over"] == 1


def test_systems_match_every_orbits_node():
    d = _with(Cursor(), api._collect)
    ddc = next(s for s in d["systems"] if s["name"] == "ddc-a400-cluster")
    assert ddc["orbits_arrays"] == ["nadnp01n1-rc", "nadnp01n2-rc", "ddc-a400-cluster-mgmt.corp.intranet"]
    assert ddc["critical"] == 2 and ddc["warning"] == 1 and ddc["soft_over"] == 1 and ddc["not_listed"] == 2
    unity = next(s for s in d["systems"] if s["vendor"] == "dell")
    assert unity["orbits_array"] == "emmdp0328"
    sap = _item(d, "/sapimages")
    assert sap["container"] == "nas01" and sap["level"] == "healthy"


def test_worst_first():
    d = _with(Cursor(), api._collect)
    levels = [i["level"] for i in d["items"]]
    assert levels == sorted(levels, key=api.LEVELS.index)
    assert d["items"][0]["name"] == "over"


def test_rating_edges():
    st = get_settings()
    at = api.rate(10.0, 10.0, 0, None, None, None, st)
    assert at["level"] == "critical" and at["reason"] == "At its hard limit"
    assert api.rate(98.0, 100.0, 0, None, None, None, st)["level"] == "critical"
    assert api.rate(90.0, 100.0, 0, None, None, None, st)["level"] == "warning"
    slow = api.rate(10.0, 100.0, 0, None, None, 1e-9, st)
    assert slow["level"] == "healthy" and slow["full_in_days"] is None
    assert api.rate(1.0, 0, 0, None, None, None, st)["reason"] == "Soft limit only"


def test_endpoints_filter_and_page():
    async def go():
        return (await api.quotas(level="problems", system=None, q=None, limit=200, offset=0),
                await api.quotas(level=None, system="nadnp01n2-rc", q=None, limit=2, offset=1),
                await api.quotas(level=None, system=None, q="VOL1", limit=200, offset=0),
                await api.quota_summary())
    probs, node, search, summary = _with(Cursor(), lambda: asyncio.run(go()))
    assert {i["name"] for i in probs["items"]} == {"over", "files", "filling", "cvo-share"}
    assert node["total"] == 5 and len(node["items"]) == 2 and node["offset"] == 1   # system by an ORBITS node
    assert search["total"] == 5                                                     # matches svm / volume text
    assert summary["counts"]["critical"] == 2 and len(summary["worst"]) == 4 and "items" not in summary
    assert summary["soonest"]["name"] == "filling"


def test_reads_only_tree_quotas_and_no_user_data():
    cur = Cursor()
    _with(cur, api._collect)
    assert all(s.upper().startswith("SELECT") for s in cur.calls)
    ontap_sql = [s for s in cur.calls if "ontap_fact_quota_report" in s]
    assert ontap_sql and all("type = 'tree'" in s for s in ontap_sql)
    assert not any(col in s for s in cur.calls for col in ("users", "group_name", "description"))


def test_needs_postgres():
    try:
        _with(Cursor(), lambda: asyncio.run(api.quota_summary()), postgres=False)
        raise AssertionError("served without Postgres")
    except HTTPException as e:
        assert e.status_code == 503


if __name__ == "__main__":
    run_tests(dict(globals()), "NAS quotas API")
