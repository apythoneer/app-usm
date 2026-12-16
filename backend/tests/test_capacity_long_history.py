"""
Capacity history since 2020 (app/services/capacity_long_history.py): the storage-ops
platform's daily pool capacity, calibrated per array to ORBITS. No database: a
recording cursor answers each SELECT.

    cd backend && python tests/test_capacity_long_history.py
"""

import asyncio
from datetime import date, timedelta

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from fastapi import HTTPException

from app.api.v1 import analytics
from app.services import capacity_long_history as lh

TIB = lh.TIB
TODAY = date.today()
RECENT = [TODAY - timedelta(days=i) for i in range(1, 15)]


def months_back(n):
    """First day of the month n months before this one."""
    y, m = divmod(TODAY.year * 12 + TODAY.month - 1 - n, 12)
    return date(y, m + 1, 1)


class Cursor:
    """execute() answers the managed_arrays lookup; execute_native() the three
    native queries, recognised by an SQL substring."""

    def __init__(self, managed, monthly, recent, orbits):
        self.managed, self.monthly, self.recent, self.orbits = managed, monthly, recent, orbits
        self.calls, self._rows = [], []

    def execute(self, sql, params=None):
        self.calls.append(" ".join(sql.split()))
        self._rows = list(self.managed)
        return self

    def execute_native(self, sql, params=None):
        self.calls.append(" ".join(sql.split()))
        if "metrics_history" in sql:
            self._rows = list(self.orbits)
        elif "date_trunc('month'" in sql:
            self._rows = list(self.monthly)
        else:
            self._rows = list(self.recent)
        return self

    def fetchall(self):
        return list(self._rows)


def fixture():
    """alpha: platform == ORBITS, 24 months. hpe1: usable x1.44 / used x1.6.
    gappy: a 3-month gap (filled) and an older 9-month gap (not filled).
    hpe-odd: used factor 4x usable factor. lonely: no ORBITS data. offline: disabled."""
    managed = [("alpha", "pure", 1), ("hpe1", "hpe", 1), ("gappy", "netapp", 1),
               ("hpe-odd", "hpe", 1), ("lonely", "dell", 1), ("offline", "pure", 0),
               ("missing", "hitachi", 1)]
    monthly, recent, orbits = [], [], []

    def add(arr, months, usable, used, k_u=1.0, k_d=1.0, skip=()):
        for n in months:
            if n in skip:
                continue
            m = months_back(n)
            day = TODAY if n == 0 else date(m.year, m.month, 28)
            monthly.append((arr, day, usable + (24 - n), used + (24 - n) * 2))
        for d in RECENT:
            recent.append((arr, d, usable + 24, used + 48))
            orbits.append((arr, d, (usable + 24) * k_u * TIB, (used + 48) * k_d * TIB))

    add("alpha", range(24), 100.0, 40.0)
    add("hpe1", range(24), 200.0, 100.0, k_u=1.44, k_d=1.6)
    add("gappy", range(30), 50.0, 10.0, skip=(2, 3, 4) + tuple(range(14, 23)))
    add("hpe-odd", range(12), 300.0, 30.0, k_u=1.3, k_d=4.7)
    for d in RECENT:                      # in the platform, never collected by ORBITS
        recent.append(("lonely", d, 10.0, 5.0))
    monthly.append(("lonely", TODAY, 10.0, 5.0))
    monthly.append(("offline", TODAY, 10.0, 5.0))
    return Cursor(managed, monthly, recent, orbits)


def _with(cur, fn):
    orig = lh.get_db_cursor
    lh.get_db_cursor = fake_cursor(cur)
    lh._cache.clear()
    try:
        return fn()
    finally:
        lh.get_db_cursor = orig
        lh._cache.clear()


def test_each_array_is_scaled_to_orbits_and_ends_at_orbits_numbers():
    d = _with(fixture(), lh._collect)
    assert set(d["arrays"]) == {"alpha", "hpe1", "gappy"}
    hpe = d["arrays"]["hpe1"]
    assert (hpe["k_usable"], hpe["k_used"]) == (1.44, 1.6)
    last = hpe["points"][-1]
    assert last["usable_tb"] == round(224 * 1.44, 2) and last["used_tb"] == round(148 * 1.6, 2)
    assert d["arrays"]["alpha"]["points"][-1]["usable_tb"] == 124.0
    fleet_now = d["fleet"][-1]
    assert fleet_now["arrays"] == 3
    assert fleet_now["usable_tb"] == round(sum(a["points"][-1]["usable_tb"] for a in d["arrays"].values()), 2)


def test_arrays_that_cannot_be_calibrated_are_listed_with_a_reason():
    d = _with(fixture(), lh._collect)
    why = {e["array_name"]: e["reason"] for e in d["excluded"]}
    assert "offline" not in why and "offline" not in d["arrays"]          # disabled: not ORBITS's fleet
    assert why["lonely"] == "no ORBITS data in the last 30 days"
    assert why["missing"] == "not in the platform's capacity history"
    assert why["hpe-odd"].startswith("used space is counted differently from ORBITS (factor 4.70 vs 1.30")


def test_short_gaps_are_bridged_and_flagged_long_gaps_are_not():
    d = _with(fixture(), lh._collect)
    pts = {p["month"]: p for p in d["arrays"]["gappy"]["points"]}
    for n in (2, 3, 4):
        p = pts[months_back(n).isoformat()]
        assert p["filled"] and p["day"] is None
        assert p["used_tb"] == pts[months_back(5).isoformat()]["used_tb"]     # carried forward
    for n in range(14, 23):                                                  # 9 months: past the limit
        m = months_back(n).isoformat()
        assert (m in pts) == (n >= 23 - lh.MAX_FILL_MONTHS)
    assert not pts[months_back(0).isoformat()]["filled"]


def test_calibration_rules():
    days = {d: (10.0, 5.0) for d in RECENT}
    same = {d: (10.0 * TIB, 5.0 * TIB) for d in RECENT}
    assert lh.calibrate("a", days, same)["k_usable"] == 1.0
    assert lh.calibrate("a", days, {}) == {"ok": False, "reason": "no ORBITS data in the last 30 days"}
    few = dict(list(same.items())[:3])
    assert lh.calibrate("a", days, few)["reason"] == "only 3 day(s) overlap with ORBITS data"
    no_used = {d: (10.0, 0.0) for d in RECENT}
    assert lh.calibrate("a", no_used, same)["reason"] == "the platform reports no used capacity for it"
    swinging = {d: (10.0 * TIB * (1 + 2 * (i % 2)), 5.0 * TIB) for i, d in enumerate(RECENT)}
    assert lh.calibrate("a", days, swinging)["reason"].startswith("usable does not track ORBITS")
    tiny = {d: (10.0 * TIB * 0.1, 5.0 * TIB * 0.1) for d in RECENT}
    assert lh.calibrate("a", days, tiny)["reason"] == "usable differs from ORBITS by a factor of 0.10"


def test_history_that_would_be_overfull_is_excluded_slight_overshoot_is_capped():
    cur = fixture()
    # 'tight': nearly full two years ago; ORBITS's used factor (1.1) a little above usable (1.0)
    cur.managed.append(("tight", "hpe", 1))
    cur.monthly += [("tight", date(months_back(24).year, months_back(24).month, 28), 100.0, 98.0),
                    ("tight", TODAY, 100.0, 50.0)]
    # 'over': same shape, used factor 1.4 -> 137 % used at the start
    cur.managed.append(("over", "hpe", 1))
    cur.monthly += [("over", date(months_back(24).year, months_back(24).month, 28), 100.0, 98.0),
                    ("over", TODAY, 100.0, 50.0)]
    for d in RECENT:
        cur.recent += [("tight", d, 100.0, 50.0), ("over", d, 100.0, 50.0)]
        cur.orbits += [("tight", d, 100.0 * TIB, 55.0 * TIB), ("over", d, 100.0 * TIB, 70.0 * TIB)]
    d = _with(cur, lh._collect)
    first = d["arrays"]["tight"]["points"][0]
    assert first["capped"] and first["used_tb"] == first["usable_tb"] == 100.0
    assert not d["arrays"]["tight"]["points"][-1]["capped"]
    assert "over" not in d["arrays"]
    assert next(e["reason"] for e in d["excluded"] if e["array_name"] == "over") == \
        "scaled to ORBITS, its history would show up to 137% used"


def test_yearly_growth_is_like_for_like_and_new_arrays_are_counted_apart():
    series = {
        "a": [{"month": "2023-12-01", "used_tb": 100.0, "usable_tb": 200.0},
              {"month": "2024-12-01", "used_tb": 130.0, "usable_tb": 200.0},
              {"month": "2025-03-01", "used_tb": 120.0, "usable_tb": 200.0}],
        "b": [{"month": "2024-06-01", "used_tb": 40.0, "usable_tb": 100.0},
              {"month": "2024-12-01", "used_tb": 50.0, "usable_tb": 100.0},
              {"month": "2025-03-01", "used_tb": 60.0, "usable_tb": 100.0}],
    }
    y23, y24, y25 = lh.yearly(series)
    assert (y23["year"], y23["growth_tb"], y23["partial"]) == (2023, 0.0, True)
    assert y24["growth_tb"] == 30.0 and y24["growth_pct"] == 30.0
    assert y24["joined_tb"] == 50.0 and y24["joined_arrays"] == 1                 # b appeared in 2024
    assert y24["used_end_tb"] == 180.0 and not y24["partial"]
    assert y25["to_month"] == "2025-03-01" and y25["partial"]
    assert y25["growth_tb"] == 0.0 and y25["growth_pct"] == 0.0                   # -10 on a, +10 on b
    assert lh.yearly({}) == []


def test_views_fleet_and_one_array():
    cur = fixture()
    fleet = _with(cur, lambda: lh.view())
    assert fleet["scope"] == "fleet" and "points" not in fleet["arrays"][0]
    assert [a["array_name"] for a in fleet["arrays"]] == ["alpha", "gappy", "hpe1"]
    one = _with(fixture(), lambda: lh.view("HPE1"))
    assert one["available"] and one["array_name"] == "hpe1" and one["points"][-1]["effective_usable_tb"] > 0
    assert one["yearly"][-1]["used_end_tb"] == one["points"][-1]["used_tb"]
    out = _with(fixture(), lambda: lh.view("lonely"))
    assert not out["available"] and out["reason"] == "no ORBITS data in the last 30 days"
    assert _with(fixture(), lambda: lh.view("nope"))["reason"] == "not an enabled ORBITS array"


def test_queries_are_read_only_and_cached():
    cur = fixture()
    a, b = _with(cur, lambda: (lh.get(), lh.get()))
    assert a is b
    assert all(sql.upper().startswith(("SELECT", "WITH")) for sql in cur.calls)
    assert len(cur.calls) == 4                                  # second get() came from the cache
    assert any("DISTINCT ON (\"Array\"" in s and "\"ActiveRecord\" = 1" in s for s in cur.calls)


def test_endpoint_needs_postgres():
    orig = analytics.is_postgres
    analytics.is_postgres = lambda: False
    try:
        asyncio.run(analytics.long_history(None))
        raise AssertionError("served without Postgres")
    except HTTPException as e:
        assert e.status_code == 503
    finally:
        analytics.is_postgres = orig


if __name__ == "__main__":
    run_tests(dict(globals()), "capacity long history")
