"""
One fleet definition (app/services/fleet_scope.py) and ISO-UTC timestamps
(app/core/timefmt.py). No database: the DB session is stubbed with canned rows.

    cd backend && python tests/test_fleet_scope.py
"""

import json
import os
import sys
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

# ── stub app.db.session (it imports pyodbc, which CI doesn't install) ──────────
TABLES: dict = {}


class FakeCursor:
    def __init__(self):
        self.description = None
        self._rows = []

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        if "FROM USM.managed_arrays" in s:
            cols, rows = TABLES["managed_arrays"]
        elif "SELECT array_name, vendor, collected_at FROM USM.metrics_current" in s:
            cols, rows = ("array_name", "vendor", "collected_at"), [
                (r["array_name"], r["vendor"], r["collected_at"]) for r in TABLES["metrics_current"]]
        elif "FROM USM.metrics_current" in s:
            cols = tuple(TABLES["metrics_current"][0].keys())
            rows = [tuple(r.values()) for r in TABLES["metrics_current"]]
        elif "FROM USM.hardware_inventory" in s:
            cols, rows = ("array_name", "inventory"), TABLES["hardware_inventory"]
        elif "FROM USM.messages" in s:
            cols, rows = ("array_name", "severity", "n"), TABLES["alerts"]
        elif "FROM USM.volumes_cache" in s:
            cols, rows = ("array_name", "n"), TABLES["volumes"]
        elif "FROM USM.hosts_cache" in s:
            cols, rows = ("array_name", "n"), TABLES["hosts"]
        else:
            raise AssertionError(f"unexpected SQL: {s[:120]}")
        self.description = [(c,) for c in cols]
        self._rows = list(rows)

    def fetchall(self):
        return self._rows


@contextmanager
def get_db_cursor():
    yield FakeCursor()


def rows_to_dicts(cursor, rows):
    cols = [c[0] for c in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


session = types.ModuleType("app.db.session")
session.get_db_cursor = get_db_cursor
session.rows_to_dicts = rows_to_dicts
sys.modules["app.db.session"] = session
os.environ["DB_SCHEMA"] = "USM"

from app.services import fleet_scope as fs  # noqa: E402
from app.core.timefmt import iso_utc, normalize_payload, normalize_ts  # noqa: E402

TIB = 1024 ** 4
NOW = datetime.now(timezone.utc).replace(tzinfo=None)


def ago(hours):
    return (NOW - timedelta(hours=hours)).isoformat()


def inv(uuid=None, nodes=("node:n1", "node:n2")):
    doc = {"groups": [{"id": n, "kind": "node"} for n in nodes] + [{"id": "shelf:1", "kind": "shelf"}]}
    if uuid:
        doc["cluster"] = {"uuid": uuid, "name": "idc-a400"}
    return json.dumps(doc)


def mc(name, vendor, total_tib, used_tib, hours=0.1, dr=None, rlat=0, wlat=0, riops=0, wiops=0):
    return {"array_name": name, "vendor": vendor, "collected_at": ago(hours),
            "capacity_total": int(total_tib * TIB), "capacity_used": int(used_tib * TIB),
            "capacity_used_pct": used_tib / total_tib * 100, "data_reduction": dr,
            "read_latency_us": rlat, "write_latency_us": wlat, "read_iops": riops, "write_iops": wiops}


def setup():
    TABLES["managed_arrays"] = (
        ("array_name", "vendor", "group_label", "model", "array_serial", "enabled"),
        [
            ("idc-a400-cluster-mgmt", "netapp", "IDC", None, None, 1),   # hand-added, no serial
            ("nabmp01n1-rc", "netapp", "IDC", "AFF-A400", "952206002579", 1),
            ("nabmp01n2-rc", "netapp", "IDC", "AFF-A400", "952206002762", 1),
            ("pure1", "pure", "ODC", "XL-130", "PC1", 1),
            ("oracle-c2", "oracle", "ADC", "ZS7-2", "AK1", 1),           # standby head, stale
            ("old-pure", "pure", "ODC", "FA", "PC2", 0),                 # disabled
            ("00f6", "hpe", "DDC", "Alletra MP", "X", 1),                # never collected
        ],
    )
    TABLES["metrics_current"] = [
        mc("idc-a400-cluster-mgmt", "netapp", 202, 124, dr=28.09, rlat=370, riops=10),
        mc("nabmp01n1-rc", "netapp", 202, 124, dr=28.09, rlat=691, riops=10),
        mc("nabmp01n2-rc", "netapp", 202, 124, dr=28.09, rlat=370, riops=10),
        mc("pure1", "pure", 100, 10, dr=5.0, rlat=500, riops=100),
        mc("hpe-noperf", "hpe", 50, 40, dr=None, rlat=0, riops=0),   # no managed row; perf not reported
        mc("oracle-c2", "oracle", 500, 90, hours=24 * 12),
        mc("old-pure", "pure", 134, 1, hours=24 * 200),
    ]
    TABLES["hardware_inventory"] = [
        ("idc-a400-cluster-mgmt", inv(uuid="e395")),
        ("nabmp01n1-rc", inv(uuid="e395")),
        ("nabmp01n2-rc", inv(uuid=None)),   # written before the UUID was recorded: node-name fallback
    ]
    TABLES["alerts"] = [
        ("idc-a400-cluster-mgmt", "critical", 5), ("nabmp01n1-rc", "critical", 5),
        ("nabmp01n2-rc", "critical", 5), ("pure1", "warning", 2), ("pure1", "info", 1),
        ("oracle-c2", "critical", 1), ("old-pure", "critical", 9),
    ]
    TABLES["volumes"] = [("idc-a400-cluster-mgmt", 100), ("nabmp01n1-rc", 100), ("nabmp01n2-rc", 100),
                         ("pure1", 7), ("old-pure", 3)]
    TABLES["hosts"] = [("pure1", 4), ("nabmp01n1-rc", 2), ("nabmp01n2-rc", 2)]
    fs._cache.clear()


def test_scope_states():
    setup()
    s = fs.load_scope(max_age=0)
    # one identity per cluster; the inventory-backed, lowest-named fresh node wins
    assert s.status("nabmp01n1-rc") == fs.REPORTING
    assert s.get("nabmp01n2-rc").duplicate_of == "nabmp01n1-rc"
    assert s.get("idc-a400-cluster-mgmt").duplicate_of == "nabmp01n1-rc"
    assert s.status("oracle-c2") == fs.STALE
    assert s.status("old-pure") == fs.DISABLED
    assert s.status("00f6") == fs.NEVER
    assert s.status("hpe-noperf") == fs.REPORTING          # metrics row, no managed row: counted
    assert s.excluded == {"nabmp01n2-rc", "idc-a400-cluster-mgmt", "old-pure"}


def test_canonical_falls_over_to_a_fresh_identity():
    setup()
    # node 1's management LIF is down: its row goes stale, the cluster is counted via n2
    TABLES["metrics_current"][1] = mc("nabmp01n1-rc", "netapp", 202, 124, hours=30)
    s = fs.load_scope(max_age=0)
    assert s.status("nabmp01n2-rc") == fs.REPORTING
    assert s.get("nabmp01n1-rc").duplicate_of == "nabmp01n2-rc"
    assert s.get("idc-a400-cluster-mgmt").duplicate_of == "nabmp01n2-rc"


def test_disabled_identity_never_wins():
    setup()
    rows = TABLES["managed_arrays"][1]
    rows[1] = ("nabmp01n1-rc", "netapp", "IDC", "AFF-A400", "952206002579", 0)  # disabled
    s = fs.load_scope(max_age=0)
    assert s.status("nabmp01n1-rc") == fs.DISABLED
    assert s.status("nabmp01n2-rc") == fs.REPORTING
    assert s.get("idc-a400-cluster-mgmt").duplicate_of == "nabmp01n2-rc"


def test_fleet_summary():
    setup()
    out = fs.fleet_summary(fs.load_scope(max_age=0))
    # members: n1, pure1, hpe-noperf, oracle-c2 (stale), 00f6 (never)
    assert out["total_arrays"] == 5, out
    assert out["reporting_arrays"] == 3 and out["stale_arrays"] == 1 and out["never_collected_arrays"] == 1
    assert out["duplicate_identities"] == 2
    # capacity: one copy of the cluster + pure1 + hpe-noperf; stale + disabled left out
    assert abs(out["total_capacity_tb"] - 352) < 1e-6, out["total_capacity_tb"]
    assert abs(out["total_used_tb"] - 174) < 1e-6
    assert abs(out["utilization_pct"] - 174 / 352 * 100) < 1e-6      # weighted, not mean of %
    # capacity policy: 25% reserve -> effective usable 264, utilisation against it
    assert out["capacity_reserve_pct"] == 25
    assert abs(out["effective_usable_tb"] - 352 * 0.75) < 1e-6
    assert abs(out["effective_utilization_pct"] - 174 / (352 * 0.75) * 100) < 1e-6
    # latency ignores the array that stores 0 for "not reported"
    assert abs(out["avg_read_latency_us"] - (691 + 500) / 2) < 1e-6
    assert out["avg_write_latency_us"] is None                          # nobody reported
    # data reduction weighted by used capacity over arrays that report one
    assert abs(out["avg_data_reduction"] - (28.09 * 124 + 5.0 * 10) / 134) < 1e-6
    # alerts / volumes / hosts: duplicates + disabled left out, stale kept
    assert (out["critical_alerts"], out["warning_alerts"], out["info_alerts"]) == (6, 2, 1)
    assert out["active_alerts"] == 9
    assert out["total_volumes"] == 107 and out["total_hosts"] == 6


def test_timefmt():
    assert iso_utc(datetime(2026, 12, 4, 5, 6, 7, 123456)) == "2026-12-04T05:06:07.123456Z"
    assert iso_utc(datetime(2026, 12, 4, 5, 6, 7, tzinfo=timezone(timedelta(hours=-7)))) == "2026-12-04T12:06:07Z"
    assert iso_utc(None) is None and iso_utc("") is None
    assert normalize_ts("2026-12-04 05:06:07.5") == "2026-12-04T05:06:07.5Z"
    assert normalize_ts("2026-12-04T05:06") == "2026-12-04T05:06:00Z"
    assert normalize_ts("Oct 22 2026  2:13PM") == "2026-10-22T14:13:00Z"
    assert normalize_ts("May 18 2026  8:18AM") == "2026-05-18T08:18:00Z"
    for keep in ("2026-12-01", "2026-11-25T01:05:24-07:00", "2026-12-04T05:06:07Z",
                 "vol-2026-12-04", "Sun Apr 05 2026 11:40:24 GMT+0000 (UTC)", "healthy"):
        assert normalize_ts(keep) == keep, keep
    assert normalize_payload({"a": [{"t": "2026-12-04 05:06:07"}], "n": 3}) == {"a": [{"t": "2026-12-04T05:06:07Z"}], "n": 3}


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"{len(tests)} passed")
