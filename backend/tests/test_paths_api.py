"""
Host paths API (app/api/v1/paths.py): Pure's per-host connectivity verdict, Hitachi
WWN logins per host group, and Hitachi pool subscription. No database: a scripted
cursor answers each query by SQL substring.

    cd backend && python tests/test_paths_api.py
"""

import asyncio
from datetime import date, datetime, timezone

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from app.api.v1 import paths as api
from app.core.config import get_settings
from app.services import cmdb

NOW = datetime.now(timezone.utc)
TIB = api.TIB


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


def pure(arr, host, status, details, hg=None, fc=0, iscsi=1):
    return (f"pure:{arr}", host, hg, status, details, fc, iscsi, 0, NOW)


ANSWERS = {
    "managed_arrays": [("PSDNPA040", 1), ("HVOMP5512", 1), ("purecbs-1", 1)],
    "hosts_cache": [  # array, host, host_group, volumes
        ("PSDNPA040", "ora1", None, '["v1", "v2"]'), ("PSDNPA040", "web1", "grp", '[]'),
        ("PSDNPA040", "uneven1", None, '["v3"]'), ("purecbs-1", "aks-node-x", None, '["pvc1"]'),
        ("PSDNPA040", "single-novols", None, '[]'), ("PSDNPA040", "fine1", None, '["v9"]'),
    ],
    "host_groups_cache": [("PSDNPA040", "grp", '["g1", "g2", "g3"]')],
    "stormart.pure_dim_host": [
        pure("psdnpa040", "ora1", "critical", "Single Controller", fc=2, iscsi=0),
        pure("psdnpa040", "web1", "unhealthy", "Uneven", hg="grp"),     # volumes through its host group
        pure("psdnpa040", "uneven1", "unhealthy", "Unused Port"),
        pure("purecbs-1", "aks-node-x", "critical", "None"),              # scaled-away node
        pure("psdnpa040", "single-novols", "critical", "Single Controller"),  # nothing mapped: counted only
        pure("psdnpa040", "fine1", "healthy", "Redundant"),
        pure("psdnpa040", "unknown-host", "critical", "None"),            # not in ORBITS: no volumes known
    ],
    "hitachi_bridge_host_group_lun": [("hitachi:hvomp5512", "lxsingle", 12), ("hitachi:hvomp5512", "lxpartial", 4),
                                      ("hitachi:hvomp5512", "lxdown", 7), ("hitachi:hvomp5512", "lxok", 3)],
    "hitachi_bridge_host_group_wwn": [  # key, host group, wwns, logged in, ports, ports logged in, port ids, collected
        ("hitachi:hvomp5512", "lxsingle", 2, 1, 2, 1, ["CL1-A", "CL2-A"], NOW),
        ("hitachi:hvomp5512", "lxonly1", 1, 1, 1, 1, ["CL1-B"], NOW),        # no LUNs: counted only
        ("hitachi:hvomp5512", "lxpartial", 4, 3, 2, 2, ["CL1-A", "CL2-A"], NOW),
        ("hitachi:hvomp5512", "lxdown", 2, 0, 2, 0, ["CL3-A", "CL4-A"], NOW),
        ("hitachi:hvomp5512", "lxok", 2, 2, 2, 2, ["CL1-A", "CL2-A"], NOW),
    ],
    "hitachi_fact_pool_capacity": [
        ("hitachi:hvomp5512", 0, "FlashPool0", "NORMAL", 358 * TIB, 148 * TIB, 574 * TIB, 281 * TIB, 526 * TIB, 91,
         1.9, date(2026, 12, 30), 75, 80, True, None, 93, date(2026, 11, 30)),
        ("hitachi:hvdnp5733", 0, "FlashPool0", "NORMAL", 358 * TIB, 290 * TIB, 622 * TIB, 171 * TIB, 249 * TIB, 40,
         2.2, date(2026, 12, 30), 75, 80, True, None, None, None),   # 81% used: past threshold 2
    ],
}

PROFILES = {
    "ORA1": {"cmdb_name": "ora1", "environment": "PRODUCTION", "support_group": "NA UNIX", "sox": True, "bia": False,
             "critical": True, "apps": [{"acronym": "BILL", "name": "Billing", "sox": True, "bia": False, "critical": True, "tier": None}]},
    "LXDOWN": {"cmdb_name": "lxdown", "environment": "DECOM-SOAK", "support_group": "NA UNIX", "sox": False,
               "bia": False, "critical": False, "apps": []},
}


def _collect(answers=ANSWERS):
    cur = Cur(answers)
    restore = [(api, "get_db_cursor", api.get_db_cursor), (cmdb, "profiles", cmdb.profiles)]
    api.get_db_cursor = fake_cursor(cur)
    cmdb.profiles = lambda keys: {k: v for k, v in PROFILES.items() if k in keys}
    try:
        return api._collect()
    finally:
        for mod, name, val in restore:
            setattr(mod, name, val)


def by_host(out):
    return {i["host_name"]: i for i in out["items"]}


def test_pure_levels_and_volumes():
    out = _collect()
    h = by_host(out)
    assert h["ora1"]["level"] == "critical" and h["ora1"]["issue"] == "single_controller"
    assert h["ora1"]["volumes"] == 2 and h["ora1"]["protocol"] == "FC" and h["ora1"]["array_name"] == "PSDNPA040"
    assert h["web1"]["level"] == "warning" and h["web1"]["volumes"] == 3          # via host group grp
    assert h["uneven1"]["issue"] == "unused_port"
    assert h["aks-node-x"]["level"] == "not_connected"
    assert "single-novols" not in h and "fine1" not in h and "unknown-host" not in h


def test_hitachi_levels():
    h = by_host(_collect())
    assert h["lxsingle"]["level"] == "critical" and h["lxsingle"]["reason"] == "Logged in through 1 of its 2 ports"
    assert h["lxsingle"]["volumes"] == 12 and h["lxsingle"]["array_name"] == "HVOMP5512"
    assert h["lxpartial"]["level"] == "warning" and "3 of 4 WWN paths" in h["lxpartial"]["reason"]
    assert h["lxdown"]["level"] == "not_connected" and "lxok" not in h and "lxonly1" not in h
    assert api.rate_hitachi(1, 1, 1, 1)[2] == "Defined on one array port only"


def test_counts_order_and_cmdb():
    out = _collect()
    assert out["counts"] == {"critical": 2, "warning": 3, "not_connected": 2, "healthy": 2, "no_volumes": 3}
    levels = [i["level"] for i in out["items"]]
    assert levels == sorted(levels, key=api.LEVEL_ORDER.get)
    assert out["items"][0]["host_name"] == "ora1"                     # SOX first among the critical
    assert out["items"][0]["cmdb"]["sox"] and out["sox_at_risk"] == 1
    assert by_host(out)["lxdown"]["cmdb"]["decom"] is True
    assert by_host(out)["web1"]["cmdb"] is None
    assert out["by_vendor"]["hitachi"] == {"critical": 1, "warning": 1, "not_connected": 1}
    assert out["arrays"][0]["array_name"] in ("PSDNPA040", "HVOMP5512")


def test_pools_rated():
    pools = {p["array_name"]: p for p in _collect()["pools"]}
    p = pools["HVOMP5512"]
    assert p["level"] == "warning" and p["subscription_pct"] == 91 and p["subscription_change_30d"] == -2
    assert p["physical_subscription_pct"] == round(526 / 358 * 100, 1) and p["subscription_limit_pct"] is None
    q = pools["hvdnp5733"]                                                 # not managed: platform name kept
    assert q["level"] == "critical" and "past its 80% threshold" in q["reason"]
    st = get_settings()
    assert api.rate_pool(100, 10, 75, 80, st)[0] == "critical"
    assert api.rate_pool(50, 10, 75, 80, st)[0] == "healthy"


def test_source_failure_is_isolated():
    out = _collect(dict(ANSWERS, **{"stormart.pure_dim_host": RuntimeError("relation does not exist")}))
    assert out["sources"]["pure"] == "unavailable" and out["sources"]["hitachi"] == "ok"
    assert all(i["vendor"] == "hitachi" for i in out["items"])


def test_endpoint_filters_and_off_postgres():
    data = dict(_collect(), available=True)
    saved = api._data

    async def fake():
        return data
    api._data = fake
    try:
        assert {i["level"] for i in asyncio.run(api.paths(level=None, vendor=None, array=None))["items"]} == {"critical", "warning"}
        nc = asyncio.run(api.paths(level="not_connected", vendor="pure", array=None))
        assert [i["host_name"] for i in nc["items"]] == ["aks-node-x"]
        one = asyncio.run(api.paths(level="all", vendor=None, array="hvomp5512"))
        assert {i["host_name"] for i in one["items"]} == {"lxsingle", "lxpartial", "lxdown"}
        s = asyncio.run(api.paths_summary())
        assert "items" not in s and s["thresholds"]["pool_sub_warn_pct"] == 85
    finally:
        api._data = saved
    restore = api.is_postgres
    api.is_postgres = lambda: False
    api._cache.clear()
    try:
        assert asyncio.run(api.paths_summary()) == {"available": False}
    finally:
        api.is_postgres = restore


if __name__ == "__main__":
    run_tests(dict(globals()), "host paths API")
