"""
End-of-life capacity rule (app/services/array_lifecycle.py): an on-prem array past
its EOSL date, or one marked "Phasing out", adds only its used capacity to fleet
totals (no free space, no reserve). Reuses the canned fleet of test_fleet_scope.

    cd backend && python tests/test_eol_capacity.py
"""

from datetime import date, timedelta

import test_fleet_scope as tfs   # stubs app.db.session with canned tables
from app.services import array_lifecycle as al, capacity_policy as cp

fs = tfs.fs
PAST = (date.today() - timedelta(days=30)).isoformat()
FUTURE = (date.today() + timedelta(days=200)).isoformat()
COLS = ("array_name", "vendor", "group_label", "model", "array_serial", "enabled",
        "site", "technology", "eosl_date", "phase_out")


def _fleet(pure1=(None, 0), group="ODC", drop_phase_out=False):
    """The test_fleet_scope fleet with lifecycle columns; pure1 gets (eosl_date, phase_out)."""
    tfs.setup()
    _, rows = tfs.TABLES["managed_arrays"]
    out = []
    for r in rows:
        eosl, po = pure1 if r[0] == "pure1" else (None, 0)
        g = group if r[0] == "pure1" else r[2]
        out.append((r[0], r[1], g, r[3], r[4], r[5], None, None, eosl, po))
    tfs.TABLES["managed_arrays"] = (COLS, out)
    if drop_phase_out:   # column not migrated yet: the query naming it fails
        orig = tfs.FakeCursor.execute

        def execute(self, sql, params=()):
            if "phase_out" in sql:
                raise RuntimeError("column phase_out does not exist")
            if "FROM USM.managed_arrays" in " ".join(sql.split()):
                self.description = [(c,) for c in COLS[:-1]]
                self._rows = [r[:-1] for r in out]
                return
            return orig(self, sql, params)
        tfs.FakeCursor.execute = execute
        try:
            return fs.fleet_summary(fs.load_scope(max_age=0))
        finally:
            tfs.FakeCursor.execute = orig
    return fs.fleet_summary(fs.load_scope(max_age=0))


def test_classify_and_reason():
    assert al.classify_cloud("ODC", None, None) == ("On-Prem", "On-Prem")
    assert al.classify_cloud("Cloud-AWS-UE2", None, None)[0] == "Cloud"
    assert al.eol_reason("ODC", None, None, PAST, False) == al.EOSL
    assert al.eol_reason("ODC", None, None, FUTURE, False) is None
    assert al.eol_reason("Cloud-AZU-EUS", None, None, PAST, False) is None      # cloud: EOSL doesn't apply
    assert al.eol_reason("Cloud-AZU-EUS", None, None, None, True) == al.PHASE_OUT  # manual flag always does
    assert al.eol_reason("ODC", None, None, None, 0) is None
    assert al.counted_usable(100, 10, al.EOSL) == 10 and al.counted_usable(100, 10, None) == 100


def test_policy_exempt():
    # 252 regular usable at 75% + 10 EOL used in full
    assert abs(cp.effective_usable(262, 10) - (252 * 0.75 + 10)) < 1e-9
    assert abs(cp.effective_util_pct(174, 262, 10) - 174 / (252 * 0.75 + 10) * 100) < 1e-9
    assert cp.effective_usable(100) == 75 and cp.effective_usable(10, 50) == 10      # exempt capped at usable
    out = cp.effective_projection(100, 262, 0.0, 0.1, 10)
    assert out["effective_usable_tb"] == round(252 * 0.75 + 10, 2)


def test_active_fleet_unchanged():
    out = _fleet()
    assert out["eol_arrays"] == 0 and out["eol_array_names"] == []
    assert abs(out["total_capacity_tb"] - 352) < 1e-6 and abs(out["vendor_capacity_tb"] - 352) < 1e-6
    assert abs(out["effective_usable_tb"] - 352 * 0.75) < 1e-6


def test_past_eosl_on_prem_counts_used_only():
    out = _fleet(pure1=(PAST, 0))
    # pure1: 100 usable, 10 used -> counts 10; 90 of free space left out
    assert out["eol_arrays"] == 1 and out["eol_array_names"] == ["pure1"]
    assert abs(out["vendor_capacity_tb"] - 352) < 1e-6
    assert abs(out["total_capacity_tb"] - 262) < 1e-6
    assert abs(out["eol_excluded_tb"] - 90) < 1e-6 and abs(out["eol_used_tb"] - 10) < 1e-6
    assert abs(out["total_used_tb"] - 174) < 1e-6                       # used is unchanged
    assert abs(out["effective_usable_tb"] - (252 * 0.75 + 10)) < 1e-6   # no reserve on the EOL part
    assert abs(out["utilization_pct"] - 174 / 262 * 100) < 1e-6


def test_future_eosl_and_cloud_are_not_eol():
    assert _fleet(pure1=(FUTURE, 0))["eol_arrays"] == 0
    assert _fleet(pure1=(PAST, 0), group="Cloud-AWS-UE2")["eol_arrays"] == 0


def test_phasing_out_flag():
    out = _fleet(pure1=(None, 1), group="Cloud-AWS-UE2")
    assert out["eol_arrays"] == 1 and abs(out["total_capacity_tb"] - 262) < 1e-6


def test_missing_phase_out_column_falls_back_to_eosl():
    out = _fleet(pure1=(PAST, 1), drop_phase_out=True)
    assert out["eol_arrays"] == 1                      # EOSL still applies
    out = _fleet(pure1=(None, 1), drop_phase_out=True)
    assert out["eol_arrays"] == 0                      # flag unreadable: not applied, no error


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"{len(tests)} eol capacity tests passed")
