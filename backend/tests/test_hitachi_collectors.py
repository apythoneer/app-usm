"""
Hitachi VSP collectors: LDEV paging (no phantom volumes), per-LDEV used space, pool
capacity / data reduction, and the shrink guard letting a complete run through.

    cd backend && python tests/test_hitachi_collectors.py
"""

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import FakeCursor, fake_cursor, run_tests

from app.collectors.base import CollectorResult
from app.collectors.hitachi import metrics as hm
from app.collectors.hitachi import volumes as hv
from app.schemas.array import ArrayConfig


def ldev(i, emu="OPEN-V-CVS", blocks=2048, **kw):
    d = {"ldevId": i, "emulationType": emu}
    if emu != "NOT DEFINED":
        d["blockCapacity"] = blocks
    d.update(kw)
    return d


class Array:
    """Fake `ldevs` endpoint over a sparse set of LDEV ids (defined or not)."""

    def __init__(self, defined_ids, fail_heads=(), fail_counts=()):
        self.defined = sorted(defined_ids)
        self.fail_heads, self.fail_counts = set(fail_heads), set(fail_counts)
        self.calls = []

    def get(self, params, timeout):
        self.calls.append(dict(params))
        head, count = params["headLdevId"], params["count"]
        if head in self.fail_heads and (not self.fail_counts or count in self.fail_counts):
            return None
        assert params.get("ldevOption") == "defined"
        ids = [i for i in self.defined if i >= head][:count]
        return {"data": [ldev(i) for i in ids]}


def test_pages_past_8191_until_a_short_page():
    ids = list(range(0, 300)) + list(range(20000, 20450)) + [33180]
    arr = Array(ids)
    got, complete, _ = hv.page_defined_ldevs(arr.get, page=250)
    assert complete
    assert [x["ldevId"] for x in got] == ids
    # each page starts after the previous page's highest id
    assert [c["headLdevId"] for c in arr.calls] == [0, 250, 20200, 20450]


def test_exact_multiple_ends_on_an_empty_page():
    arr = Array(range(0, 500))
    got, complete, _ = hv.page_defined_ldevs(arr.get, page=250)
    assert complete and len(got) == 500 and len(arr.calls) == 3


def test_not_defined_slots_are_always_dropped():
    def get(params, timeout):
        return {"data": [ldev(0), ldev(1, emu="NOT DEFINED"), ldev(2, emu=" not defined "),
                         ldev(3, emu="")]}
    got, complete, _ = hv.page_defined_ldevs(get, page=500)
    assert complete and [x["ldevId"] for x in got] == [0]


def test_failed_page_retried_smaller_then_marked_incomplete():
    arr = Array(range(0, 1000), fail_heads={500}, fail_counts={250})
    got, complete, _ = hv.page_defined_ldevs(arr.get, page=250)
    assert complete and len(got) == 1000      # 50-LDEV retry pages carried on
    arr = Array(range(0, 1000), fail_heads={500})
    got, complete, stopped = hv.page_defined_ldevs(arr.get, page=250)
    assert not complete and stopped == 500 and len(got) == 500


def test_dp_volume_used_comes_from_used_blocks():
    v = hv.ldev_to_volume(ldev(130, blocks=419430400, numOfUsedBlock=1548288,
                               label="db01", ports=[{"hostGroupName": "hg1"}]), "HV1")
    assert v["volume_name"] == "LDEV:00130 (db01)"
    assert v["size"] == 419430400 * 512 and v["used"] == 1548288 * 512
    assert v["hosts"] == ["hg1"]
    # pages are 42 MB: a full DP volume can report more used blocks than its size
    full = hv.ldev_to_volume(ldev(128, blocks=419430400, numOfUsedBlock=419500032), "HV1")
    assert full["used"] == full["size"]
    # a pool volume / thick LDEV is fully allocated
    thick = hv.ldev_to_volume(ldev(0, blocks=6012933243, attributes=["CVS", "POOL"]), "HV1")
    assert thick["used"] == thick["size"]


POOL = {  # HVDNP5409 pool 0, probe 2026-12-03 (MB)
    "poolId": 0, "usedCapacityRate": 42, "totalPoolCapacity": 840935256,
    "availableVolumeCapacity": 479816904, "totalPhysicalCapacity": 469147350,
    "availablePhysicalVolumeCapacity": 289543044, "dataReductionRate": 0,
    "compressionRate": 50, "dataReductionAccelerateCompRate": 50,
}


def test_pool_used_from_capacity_fields_not_integer_rate():
    cap = hm.pool_capacity([POOL])
    mb = 1024 * 1024
    assert cap["capacity_total"] == 840935256 * mb
    assert cap["capacity_used"] == (840935256 - 479816904) * mb
    assert cap["capacity_used_pct"] == 42.94          # the integer rate said 42
    old = int(840935256 * mb * 42 / 100)
    assert cap["capacity_used"] - old > 7 * 10 ** 12  # ~7.9 TB the old maths dropped


def test_pool_data_reduction_is_logical_over_physical():
    assert hm.pool_capacity([POOL])["data_reduction"] == 2.01
    # no physical fields: fall back to the reduction rate (50 % saved = 2:1)
    p = {k: v for k, v in POOL.items() if "Physical" not in k}
    assert hm.pool_capacity([p])["data_reduction"] == 2.0
    # nothing reported: no data_reduction key (save keeps its 1.0 default)
    bare = {"totalPoolCapacity": 100, "availableVolumeCapacity": 40}
    assert "data_reduction" not in hm.pool_capacity([bare])
    assert hm.pool_capacity([]) == {}


def collector():
    return hv.HitachiVolumesCollector(ArrayConfig(name="HV1", vendor="hitachi", cred_key="k"))


def vols(n):
    return {f"LDEV:{i:05d}": {"array_name": "HV1", "volume_name": f"LDEV:{i:05d}",
                              "size": 1, "used": 1, "hosts": []} for i in range(n)}


def run_save(data, stored_real):
    cur = FakeCursor({"SELECT COUNT(*)": [(stored_real,)]})
    hv.get_fast_cursor = fake_cursor(cur)
    hv.snapshot_volume_history = lambda c, a: 0
    res = CollectorResult("HV1", "hitachi", "volumes")
    return collector().save(data, res), res, cur


def test_complete_smaller_set_replaces_phantom_inventory():
    ok, res, cur = run_save({"volumes": vols(497), "hosts": {}, "complete": True}, 8192)
    assert ok and not res.errors
    assert cur.sql("DELETE FROM") and len(cur.sql("INSERT INTO")[0][1]) == 497


def test_guard_ignores_phantom_rows_and_still_protects_incomplete_callers():
    # the guard counts only real (size > 0) rows
    ok, res, cur = run_save({"volumes": vols(497), "hosts": {}}, 1000)
    assert not ok and "partial collect" in res.errors[0]
    assert "size > 0" in cur.sql("SELECT COUNT(*)")[0][0]
    assert not cur.sql("DELETE FROM")


def test_incomplete_paging_never_replaces():
    ok, res, cur = run_save({"volumes": vols(500), "hosts": {}, "complete": False,
                             "incomplete_reason": "LDEV paging stopped at headLdevId=500"}, 0)
    assert not ok and "headLdevId=500" in res.errors[0] and not cur.calls


if __name__ == "__main__":
    run_tests(dict(globals()), "hitachi collector")
