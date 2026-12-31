"""
Snapshot coverage API (app/api/v1/protection.py): per-vendor snapshot rating, ORBITS
array names, CMDB / SOX context and the endpoints. No database: a scripted cursor
answers each query by SQL substring.

    cd backend && python tests/test_protection_api.py
"""

import asyncio
from datetime import datetime, timedelta, timezone

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from app.api.v1 import protection as api
from app.api.v1 import volumes as volumes_api
from app.services import cmdb

NOW = datetime.now(timezone.utc)
H = 3_600_000            # one hour in ms (Pure schedule frequency)
TIB = api.TIB


def ago(hours):
    return NOW - timedelta(hours=hours)


class Cur:
    def __init__(self, answers):
        self.answers, self._rows = answers, []

    def _run(self, sql, params=None):
        for key, rows in self.answers.items():
            if key in sql:
                if isinstance(rows, Exception):
                    raise rows
                self._rows = list(rows)
                return self
        self._rows = []
        return self

    execute = execute_native = _run

    def fetchall(self):
        return list(self._rows)


ANSWERS = {
    "max(collected_at)": [  # tk, when the platform last listed the array (daily); other arrays: none
        ("pure:psdnpa040", ago(1)), ("pure:psompa03b", ago(15)), ("pure:pslist-stale", ago(96)),
        ("hpe:003m", ago(1)),
    ],
    "managed_arrays": [("PSDNPA040", 1), ("003M", 1), ("HVOMP5512", 1), ("ddc-a400-cluster-mgmt.corp.intranet", 1),
                       ("emmdp0328", 1), ("orbfp4380-c1", 1)],
    "volumes_cache": [  # array, vendor, volume, size, hosts, host_groups
        ("PSDNPA040", "pure", "ora1/data-00", 2 * TIB, '["ora1"]', '[]'),
        ("PSDNPA040", "pure", "web1/data-00", TIB, '[]', '["grp"]'),
        ("003M", "hpe", "billdb_data-00", 4 * TIB, '["ora1"]', '[]'),
        ("HVOMP5512", "hitachi", "LDEV:00042 (sapdata)", TIB, '[]', '[]'),
    ],
    "host_groups_cache": [("PSDNPA040", "grp", '["web1"]')],
    "stormart.pure_dim_volume": [  # tk, volume, provisioned, last snap, n, groups, scheduled, freq ms, created
        ("pure:psdnpa040", "ora1/data-00", 2 * TIB, ago(30), 14, "pg-ora", True, 6 * H, ago(5000)),   # stopped
        ("pure:psdnpa040", "web1/data-00", TIB, ago(3), 20, "pg-web", True, 6 * H, ago(5000)),        # fine
        ("pure:psdnpa040", "scratch-01", TIB, None, 0, None, False, None, ago(5000)),                 # never
        ("pure:psdnpa040", "off-01", TIB, ago(400), 1, "pg-off", False, None, ago(5000)),             # pgroup off
        ("pure:psdnpa040", "manual-01", TIB, ago(10), 3, None, False, None, ago(5000)),               # app-driven
        ("pure:psdnpa040", "brand-new", TIB, None, 0, "pg-ora", True, 6 * H, ago(5)),                 # new
        # listed 15 h ago, newest snapshot 2 h before that: fine, although 17 h have passed
        ("pure:psompa03b", "erp-01", TIB, ago(17), 40, "pg-erp", True, 6 * H, ago(5000)),
        # this array's listing stalled 4 days ago: judged against the clock again
        ("pure:pslist-stale", "stale-list-01", TIB, ago(98), 40, "pg-erp", True, 6 * H, ago(5000)),
    ],
    "stormart.ontap_dim_volume": [  # tk, svm, volume, size, policy, arp, created
        ("ontap:ddc-a400-cluster", "svm1", "home", 5 * TIB, "Daily-Snapshot-Policy", "disabled", ago(9000)),
        ("ontap:ddc-a400-cluster", "svm1", "scratch", TIB, "none", "disabled", ago(9000)),
    ],
    "stormart.hpe_dim_volume": [  # tk, name, last snap, n, rcopy group, created
        ("hpe:003m", "billdb_data-00", ago(24 * 22), 16, None, ago(9000)),   # stopped 22 days ago
        ("hpe:003m", "app_data-00", None, 0, "rcg-app", ago(9000)),          # never: coverage only
        ("hpe:003m", "old_data-00", ago(24 * 200), 1, None, ago(9000)),      # one old snapshot
        ("hpe:003m", "fresh_data-00", ago(6), 7, None, ago(9000)),
    ],
    "stormart.hitachi_dim_volume": [  # tk, ldev, label, last snap, n
        ("hitachi:hvomp5512", 42, "sapdata", ago(12), 3),
        ("hitachi:hvomp5512", 43, None, None, 0),
    ],
    "zfs_fact_snapshot": [  # tk, pool, project, level, share, last, n
        ("zfs:orbfp4380-c1", "p1", "proj-a", "project", "", ago(4), 7),
        ("zfs:orbfp4380-c1", "p1", "proj-b", "filesystem", "share-b1", ago(4), 2),
    ],
    "zfs_dim_filesystem": [  # tk, pool, project, fs, quota, created
        ("zfs:orbfp4380-c1", "p1", "proj-a", "share-a1", TIB, ago(9000)),    # covered by its project
        ("zfs:orbfp4380-c1", "p1", "proj-b", "share-b1", TIB, ago(9000)),    # own snapshots
        ("zfs:orbfp4380-c1", "p1", "proj-b", "share-b2", TIB, ago(9000)),    # none
    ],
    "stormart.unity_dim_filesystem": [  # tk, name, last, n
        ("unity:emmdp0328", "CABS", ago(20), 4),
        ("unity:emmdp0328", "WFPROD-A", None, 0),
    ],
}

PROFILES = {
    "ORA1": {"cmdb_name": "ora1", "environment": "PRODUCTION", "support_group": "NA UNIX", "sox": True, "bia": False,
             "critical": True, "apps": [{"acronym": "BILL", "name": "Billing", "sox": True, "bia": False,
                                         "critical": True, "tier": None}]},
}


def _collect(answers=ANSWERS):
    cur = Cur(answers)
    restore = [(api, "get_db_cursor", api.get_db_cursor), (volumes_api, "get_db_cursor", volumes_api.get_db_cursor),
               (volumes_api, "is_postgres", volumes_api.is_postgres), (cmdb, "profiles", cmdb.profiles)]
    api.get_db_cursor = volumes_api.get_db_cursor = fake_cursor(cur)
    volumes_api.is_postgres = lambda: True
    cmdb.profiles = lambda keys: {k: v for k, v in PROFILES.items() if k in keys}
    try:
        return api._collect()
    finally:
        for mod, name, val in restore:
            setattr(mod, name, val)


def by_vol(out):
    return {i["volume"]: i for i in out["items"]}


def test_pure_schedules():
    v = by_vol(_collect())
    assert v["ora1/data-00"]["level"] == "critical"
    assert v["ora1/data-00"]["reason"] == "Scheduled every 6 h, but last snapshot 29 h before the last collection"
    assert v["ora1/data-00"]["policy"] == "pg-ora (every 6 h)" and v["ora1/data-00"]["array_name"] == "PSDNPA040"
    assert v["web1/data-00"]["level"] == "ok"
    assert v["scratch-01"]["level"] == "warning" and v["scratch-01"]["reason"].startswith("Not in a protection group")
    assert v["off-01"]["level"] == "warning" and "pg-off has snapshots off" in v["off-01"]["reason"]
    assert v["manual-01"]["level"] == "ok" and "outside a schedule" in v["manual-01"]["reason"]
    assert v["brand-new"]["level"] == "ok" and v["brand-new"]["reason"] == "New volume"


def test_judged_at_daily_collection():
    v = by_vol(_collect())
    assert v["erp-01"]["level"] == "ok" and v["erp-01"]["reason"] == "Every 6 h, last snapshot 2 h before the last collection"
    assert v["erp-01"]["age_hours"] > 16 and v["erp-01"]["collected_at"]           # the real age is still shown
    assert v["stale-list-01"]["level"] == "critical" and v["stale-list-01"]["reason"].endswith("4 d ago")
    assert "22 d before the last collection" in v["billdb_data-00"]["reason"]      # HPE too
    assert v["fs:CABS"]["collected_at"] is None                                    # no listing time: clock
    out = _collect(dict(ANSWERS, **{"max(collected_at)": RuntimeError("timeout")}))
    assert out["sources"]["pure"] == "ok" and by_vol(out)["erp-01"]["level"] == "critical"   # falls back to clock


def test_other_vendors():
    v = by_vol(_collect())
    assert v["svm1:home"]["level"] == "ok" and v["svm1:scratch"]["level"] == "warning"
    assert v["svm1:home"]["array_name"] == "ddc-a400-cluster-mgmt.corp.intranet"   # A400 "-mgmt" entry
    assert v["svm1:scratch"]["anti_ransomware"] == "disabled"
    assert v["billdb_data-00"]["level"] == "warning" and "22 d" in v["billdb_data-00"]["reason"]
    assert v["app_data-00"]["level"] == "none" and v["app_data-00"]["policy"] == "Remote copy rcg-app"
    assert v["old_data-00"]["level"] == "none" and "old snapshot" in v["old_data-00"]["reason"]
    assert v["fresh_data-00"]["level"] == "ok" and v["fresh_data-00"]["array_name"] == "003M"
    assert v["LDEV:00042 (sapdata)"]["level"] == "ok" and v["LDEV:00042 (sapdata)"]["size_tb"] == 1.0
    assert v["LDEV:00043"]["level"] == "none"
    assert v["proj-a/share-a1"]["level"] == "ok" and v["proj-a/share-a1"]["policy"] == "Project snapshots"
    assert v["proj-b/share-b1"]["level"] == "ok" and v["proj-b/share-b2"]["level"] == "warning"
    assert v["fs:CABS"]["level"] == "ok" and v["fs:WFPROD-A"]["reason"] == "No snapshots"


def test_counts_order_and_cmdb():
    out = _collect()
    assert out["counts"] == {"critical": 2, "warning": 6, "none": 3, "ok": 10}
    levels = [i["level"] for i in out["items"]]
    assert levels == sorted(levels, key=api.LEVEL_ORDER.get)
    first = out["items"][0]
    assert first["volume"] == "ora1/data-00" and first["cmdb"]["sox"] and first["cmdb"]["apps"][0]["acronym"] == "BILL"
    warn = [i for i in out["items"] if i["level"] == "warning"]
    assert warn[0]["volume"] == "billdb_data-00"                     # SOX first among the warnings
    assert out["sox"] == {"critical": 1, "warning": 1, "none": 0}
    assert by_vol(out)["web1/data-00"]["cmdb"] is None              # ok volumes are not looked up
    assert out["by_vendor"]["pure"]["coverage_pct"] == 50.0
    assert out["arrays"][0]["array_name"] == "PSDNPA040"


def test_rate_edges():
    st_h = 48
    assert api.rate("netapp", None, None, NOW, st_h, policy="")[0] == "warning"
    assert api.rate("pure", ago(13.5), None, NOW, st_h, True, 6.0)[0] == "critical"   # 2 x 6 h + 1 h grace
    assert api.rate("pure", ago(12.5), None, NOW, st_h, True, 6.0)[0] == "ok"
    assert api.rate("unity", ago(50), None, NOW, st_h)[1] == "Snapshots stopped: last snapshot 2 d ago"
    assert api.age_text(1.2) == "1 h" and api.age_text(72) == "3 d"


def test_source_failure_is_isolated():
    out = _collect(dict(ANSWERS, **{"stormart.hpe_dim_volume": RuntimeError("relation does not exist")}))
    assert out["sources"]["hpe"] == "unavailable" and out["sources"]["pure"] == "ok"
    assert all(i["vendor"] != "hpe" for i in out["items"])


def test_endpoint_filters_and_off_postgres():
    data = dict(_collect(), available=True)
    saved = api._data

    async def fake():
        return data
    api._data = fake
    try:
        def call(**kw):
            args = dict(level=None, vendor=None, array=None, sox=False, q=None, limit=500, offset=0)
            return asyncio.run(api.list_protection(**dict(args, **kw)))
        assert {i["level"] for i in call()["items"]} == {"critical", "warning"}
        assert [i["volume"] for i in call(level="none", vendor="hpe")["items"]] == ["app_data-00", "old_data-00"]
        assert {i["volume"] for i in call(level="all", sox=True)["items"]} == {"ora1/data-00", "billdb_data-00"}
        assert [i["volume"] for i in call(q="bill")["items"]] == ["ora1/data-00", "billdb_data-00"]
        assert call(level="all", array="hvomp5512")["total"] == 2
        assert call(level="all", limit=2, offset=2)["items"][0]["level"] == "warning"
        s = asyncio.run(api.protection_summary())
        assert "items" not in s and s["worst"][0]["volume"] == "ora1/data-00" and s["thresholds"]["stale_hours"] == 48
    finally:
        api._data = saved
    restore = api.is_postgres
    api.is_postgres = lambda: False
    api._cache.clear()
    try:
        assert asyncio.run(api.protection_summary()) == {"available": False}
    finally:
        api.is_postgres = restore


if __name__ == "__main__":
    run_tests(dict(globals()), "snapshot coverage API")
