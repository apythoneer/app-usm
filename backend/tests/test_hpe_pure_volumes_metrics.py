"""
HPE volume rows (system volumes excluded, snapshot space + created stored) and Pure
read/write bandwidth (v1 monitor: input = written, output = read).

    cd backend && python tests/test_hpe_pure_volumes_metrics.py
"""

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import FakeCursor, fake_cursor, run_tests

from app.collectors.base import CollectorResult
from app.collectors.hpe import volumes as hpev
from app.collectors.pure import metrics as pm
from app.schemas.array import ArrayConfig

MIB = 1048576


def test_hpe_system_volumes_are_not_inventory():
    for name in (".srdata", ".mgmtdata", ".shared.SSD_r6_0", ".shared.anything"):
        assert hpev.volume_row({"name": name, "sizeMiB": 10}, "a") is None
    assert hpev.volume_row({"name": "admin", "policies": {"system": True}}, "a") is None
    assert hpev.volume_row({"name": ""}, "a") is None
    assert hpev.volume_row({"name": "prd_db01", "policies": {"system": False}}, "a")


def test_hpe_row_carries_snapshot_space_bytes_and_created():
    v = hpev.volume_row({"name": "prd_db01", "sizeMiB": 1024, "userSpace": {"usedMiB": 512},
                         "snapshotSpace": {"usedMiB": 3}, "wwn": "60002AC0",
                         "creationTime8601": "2024-05-01T10:00:00-06:00",
                         "creationTimeSec": 1714579200}, "a")
    assert v["size"] == 1024 * MIB and v["used"] == 512 * MIB
    assert v["snapshots"] == 3 * MIB
    assert v["created"] == "2024-05-01T10:00:00-06:00"
    w = hpev.volume_row({"name": "x", "creationTimeSec": 1714579200}, "a")
    assert w["created"] == "2024-05-01T16:00:00Z" and w["snapshots"] is None


def test_hpe_save_inserts_snapshots_and_created():
    c = hpev.HPEVolumesCollector(ArrayConfig(name="09rw", vendor="hpe", cred_key="k"))
    cur = FakeCursor({"SELECT COUNT(*)": [(0,)]})
    hpev.get_fast_cursor = fake_cursor(cur)
    hpev.snapshot_volume_history = lambda c, a: 0
    row = hpev.volume_row({"name": "v1", "sizeMiB": 1, "snapshotSpace": {"usedMiB": 2},
                           "creationTime8601": "2024-01-01T00:00:00Z"}, "09rw")
    assert c.save({"volumes": {"v1": row}, "hosts": {}}, CollectorResult("09rw", "hpe", "volumes"))
    sql, params = cur.sql("INSERT INTO")[0]
    assert "snapshots, created" in sql
    assert params[0][6:8] == (2 * MIB, "2024-01-01T00:00:00Z")


class PureFake:
    def get(self, endpoint, params=None):
        if params == {"action": "monitor"}:
            return [{"input_per_sec": 4_000_000, "output_per_sec": 9_000_000,
                     "reads_per_sec": 345, "writes_per_sec": 548}]
        return None

    def get_v2(self, endpoint, params=None):
        return None


def test_pure_bandwidth_not_swapped():
    c = pm.PureMetricsCollector(ArrayConfig(name="psompa03b", vendor="pure"))
    c.client = PureFake()
    m = c.collect()
    assert m["read_bandwidth"] == 9_000_000     # output_per_sec = bytes read
    assert m["write_bandwidth"] == 4_000_000    # input_per_sec = bytes written


if __name__ == "__main__":
    run_tests(dict(globals()), "hpe/pure volumes+metrics")
