"""
Oracle ZFSSA collectors: standby heads (all pools served by the partner), one capacity
accounting per cluster, takeover/failback passing the shrink guard, compressratio.

    cd backend && python tests/test_oracle_collectors.py
"""

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import FakeCursor, fake_cursor, run_tests

from app.collectors.base import CollectorResult
from app.collectors.oracle import metrics as om
from app.collectors.oracle import volumes as ov
from app.schemas.array import ArrayConfig

# oromp5585 during a takeover (probe 2026-12-03): c1 has imported both pools.
C1_POOLS = {"pools": [
    {"name": "Pool1", "status": "online", "owner": "oromp5585-c1", "peer": "oromp5585-c2"},
    {"name": "Pool2", "status": "online", "owner": "oromp5585-c2", "peer": "oromp5585-c2"},
]}
C2_POOLS = {"pools": [
    {"name": "Pool1", "status": "exported", "owner": "oromp5585-c1", "peer": "oromp5585-c1"},
    {"name": "Pool2", "status": "exported", "owner": "oromp5585-c2", "peer": "oromp5585-c1"},
]}
USAGE = {"pool": {"usage": {"total": 437605627854848, "used": 145250785841152, "compression": 3.14}}}


def test_active_head_counts_every_pool_it_serves():
    cap = om.pool_capacity(C1_POOLS, {"Pool1": USAGE, "Pool2": USAGE})
    assert cap["capacity_total"] == 2 * 437605627854848
    assert cap["capacity_used"] == 2 * 145250785841152
    assert cap["data_reduction"] == 3.14 and "standby" not in cap


def test_standby_head_reports_zero_and_is_flagged():
    cap = om.pool_capacity(C2_POOLS, {})
    assert cap["standby"] is True
    assert cap["capacity_total"] == 0 and cap["capacity_used"] == 0
    assert cap["capacity_used_pct"] is None and cap["data_reduction"] is None
    assert "served by oromp5585-c1" in cap["standby_detail"]


def test_unknown_capacity_when_a_listing_fails():
    assert om.pool_capacity(None, {}) == {}                      # pool list failed
    assert om.pool_capacity({"pools": []}, {}) == {}
    assert om.pool_capacity(C1_POOLS, {"Pool1": USAGE}) == {}   # one detail failed


def test_nested_pool_entries():
    nested = {"pools": [{"pool": p} for p in C2_POOLS["pools"]]}
    assert om.pool_capacity(nested, {})["standby"] is True


def test_metrics_save_writes_zero_capacity_and_null_ratio_for_standby():
    c = om.OracleMetricsCollector(ArrayConfig(name="oromp5585-c2", vendor="oracle", cred_key="k"))
    cur = FakeCursor({"SELECT id FROM": [(7,)]})
    om.get_db_cursor = fake_cursor(cur)
    data = {"array_name": "oromp5585-c2", "collected_at": "2026-12-03T00:00:00",
            **om.pool_capacity(C2_POOLS, {})}
    assert c.save(data, CollectorResult("oromp5585-c2", "oracle", "metrics"))
    sql, params = cur.sql("UPDATE")[0]
    assert params[2:6] == (0, 0, None, None)   # total, used, pct, data_reduction


def test_compressratio_is_hundredths():
    assert ov.compress_ratio(722) == 7.22
    assert ov.compress_ratio(100) == 1.0
    assert ov.compress_ratio(None) == 1.0 and ov.compress_ratio("bad") == 1.0
    fs = ov.filesystem_to_volume({"name": "fs1", "quota": 10, "space_data": 4,
                                  "compressratio": 141}, "proj", "a")
    assert fs["volume_name"] == "proj/fs1" and fs["data_reduction"] == 1.41
    lun = ov.lun_to_volume({"name": "l1", "volsize": 8, "compressratio": 200}, "proj", "a")
    assert lun["data_reduction"] == 2.0
    assert ov.lun_to_volume({"name": "l2"}, "p", "a")["data_reduction"] == 1.0


class FakeClient:
    def __init__(self, answers):
        self.answers = answers

    def get(self, endpoint, params=None):
        return self.answers.get(endpoint)


def vcollector(answers):
    c = ov.OracleVolumesCollector(ArrayConfig(name="h", vendor="oracle", cred_key="k"))
    c.client = FakeClient(answers)
    return c


FS = {"filesystems": [{"name": f"fs{i}", "quota": 1, "space_data": 1, "compressratio": 150}
                      for i in range(3)]}


def test_collect_marks_standby_and_complete():
    d = vcollector({"storage/v1/pools": C2_POOLS}).collect()
    assert d["standby"] and d["complete"] and d["volumes"] == {}


def test_collect_marks_incomplete_when_a_listing_fails():
    ok = {"storage/v1/pools": {"pools": [{"name": "P", "status": "online"}]},
          "storage/v1/pools/P/projects": {"projects": [{"name": "proj"}]},
          "storage/v1/pools/P/projects/proj/luns": {"luns": []},
          "storage/v1/pools/P/projects/proj/filesystems": FS}
    d = vcollector(ok).collect()
    assert d["complete"] and not d["standby"] and len(d["volumes"]) == 3
    assert d["volumes"]["proj/fs0"]["data_reduction"] == 1.5
    broken = dict(ok)
    del broken["storage/v1/pools/P/projects/proj/luns"]
    assert vcollector(broken).collect()["complete"] is False


def run_save(data, stored):
    cur = FakeCursor({"SELECT COUNT(*)": [(stored,)]})
    ov.get_fast_cursor = fake_cursor(cur)
    ov.snapshot_volume_history = lambda c, a: 0
    res = CollectorResult("h", "oracle", "volumes")
    c = ov.OracleVolumesCollector(ArrayConfig(name="h", vendor="oracle", cred_key="k"))
    return c.save(data, res), res, cur


def vols(n):
    return {f"p/v{i}": {"array_name": "h", "volume_name": f"p/v{i}"} for i in range(n)}


def test_standby_head_drops_its_stale_rows():
    ok, res, cur = run_save({"volumes": {}, "complete": True, "standby": True}, 17)
    assert ok and cur.sql("DELETE FROM") and not cur.sql("INSERT")


def test_failback_shrink_passes_when_listing_complete():
    ok, res, cur = run_save({"volumes": vols(3), "complete": True, "standby": False}, 7)
    assert ok and not res.errors and len(cur.sql("INSERT INTO")[0][1]) == 3


def test_incomplete_shrink_still_blocked_and_empty_failure_keeps_rows():
    ok, res, cur = run_save({"volumes": vols(3), "complete": False, "standby": False}, 7)
    assert not ok and res.errors == ["partial collect: 3 of ~7 volumes"]
    ok, res, cur = run_save({"volumes": {}}, 7)          # pools list failed
    assert ok and not cur.calls


if __name__ == "__main__":
    run_tests(dict(globals()), "oracle collector")
