"""
Capacity policy (app/services/capacity_policy.py): the 25% operating reserve
("effective usable"), effective utilisation, the 65/75 amber/red levels, and the
effective fields the capacity endpoints return. No database: the DB session is
stubbed and the modules under test get canned rows.

    cd backend && python tests/test_capacity_policy.py
"""

import os
import sys
import types
from contextlib import contextmanager
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.setdefault("DB_SCHEMA", "USM")

# ── stub app.db.session (it imports pyodbc, which CI doesn't install) ──────────
# Another test file may already have stubbed it (pytest runs them in one process):
# only fill in what the modules imported here need.
@contextmanager
def _no_db():
    raise AssertionError("no database in this test")
    yield  # pragma: no cover


@contextmanager
def _savepoint(*a, **k):
    yield


def _rows_to_dicts(cursor, rows):
    cols = [c[0] for c in cursor.description]
    return [dict(zip(cols, r)) for r in rows]


def _ensure_session_stub():
    session = sys.modules.get("app.db.session") or types.ModuleType("app.db.session")
    for name, val in {
        "get_db_cursor": _no_db,
        "rows_to_dicts": _rows_to_dicts,
        "row_to_dict": lambda cursor, row: dict(zip([c[0] for c in cursor.description], row)) if row else None,
        "is_postgres": lambda: True,
        "pg_online_index_ready": lambda *a, **k: False,
        "savepoint": _savepoint,
    }.items():
        if not hasattr(session, name):
            setattr(session, name, val)
    sys.modules["app.db.session"] = session


_ensure_session_stub()

from app.core.config import get_settings  # noqa: E402
from app.services import capacity_policy as cp  # noqa: E402
from app.services import capacity_projection  # noqa: E402

S = get_settings()
TIB = 1024 ** 4


def close(a, b, tol=1e-6):
    return a is not None and b is not None and abs(a - b) < tol


class _Cursor:
    def __init__(self, cols, rows):
        self.description = [(c,) for c in cols]
        self._rows = rows

    def execute(self, sql, params=()):
        pass

    def fetchall(self):
        return list(self._rows)


def _fake_db(cols, rows):
    @contextmanager
    def cursor():
        yield _Cursor(cols, rows)
    return cursor


# ── the policy itself ──────────────────────────────────────────────────────────

def test_defaults():
    assert S.capacity_reserve_pct == 25
    assert (S.capacity_warn_pct, S.capacity_crit_pct) == (65, 75)
    assert cp.policy() == {"capacity_reserve_pct": 25.0, "capacity_warn_pct": 65.0, "capacity_crit_pct": 75.0}


def test_effective_usable_and_util():
    # 1 PB usable -> 750 TB effective usable
    assert close(cp.effective_usable(1000), 750)
    assert cp.effective_usable(None) is None
    # 600 used of 1000 usable = 60% vendor, 80% of effective
    assert close(cp.effective_util_pct(600, 1000), 80)
    # past effective usable is reported, not clamped
    assert close(cp.effective_util_pct(900, 1000), 120)
    assert cp.effective_util_pct(1, 0) is None and cp.effective_util_pct(None, 10) is None
    assert close(cp.effective_from_vendor_pct(60), 80)
    # per-array: bytes win; vendor % is the fallback
    assert close(cp.array_effective_util_pct(600, 1000, 99), 80)
    assert close(cp.array_effective_util_pct(None, None, 60), 80)
    assert cp.array_effective_util_pct(None, None, None) is None


def test_levels():
    assert cp.capacity_level(None) is None
    assert cp.capacity_level(0) == cp.OK
    assert cp.capacity_level(64.9) == cp.OK
    assert cp.capacity_level(65) == cp.WARNING
    assert cp.capacity_level(74.9) == cp.WARNING
    assert cp.capacity_level(75) == cp.CRITICAL
    assert cp.capacity_level(130) == cp.CRITICAL


def test_reserve_is_configurable():
    old = S.capacity_reserve_pct
    try:
        S.capacity_reserve_pct = 20
        assert close(cp.effective_usable(1000), 800)
        assert close(cp.effective_util_pct(400, 1000), 50)
        S.capacity_reserve_pct = 0
        assert close(cp.effective_util_pct(400, 1000), 40)   # no reserve = vendor util
    finally:
        S.capacity_reserve_pct = old


def test_effective_projection():
    # 1000 usable -> 750 effective; 700 used; +5/day -> 10 days
    p = cp.effective_projection(700, 1000, 5, 0.01)
    assert p["effective_usable_tb"] == 750 and p["effective_headroom_tb"] == 50
    assert p["effective_days_to_full"] == 10
    assert p["effective_projected_full_date"] == (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")
    # already past effective usable: full now, even when shrinking
    p = cp.effective_projection(800, 1000, -1, 0.01)
    assert p["effective_days_to_full"] == 0 and p["effective_headroom_tb"] == 0
    # flat and under: not filling
    p = cp.effective_projection(100, 1000, 0, 0.01)
    assert p["effective_days_to_full"] is None and p["effective_projected_full_date"] is None


# ── endpoints carry the effective fields ───────────────────────────────────────

def _daily_rows(n=30, usable=1000.0, start_used=600.0, per_day=2.0):
    today = datetime.now().date()
    rows = []
    for i in range(n):   # newest first, like the ORDER BY stat_date DESC query
        d = today - timedelta(days=i)
        used = start_used + per_day * (n - 1 - i)
        rows.append((d, 10, usable, used, used / usable * 100, 3.0, datetime.now()))
    return ("stat_date", "total_arrays", "total_capacity_tb", "total_used_tb",
            "avg_utilization_pct", "avg_data_reduction", "collected_at"), rows


def test_daily_trend_and_forecast():
    cols, rows = _daily_rows()
    capacity_projection.get_db_cursor = _fake_db(cols, rows)
    out = capacity_projection.compute_daily_trend(30)
    last = out["data"][-1]
    # last day: 658 used of 1000 usable -> 750 effective, 87.7% effective
    assert last["effective_capacity_tb"] == 750
    assert close(last["effective_utilization_pct"], 87.7, 0.05)
    pr = out["projection"]
    assert pr["capacity_reserve_pct"] == 25 and pr["effective_usable_tb"] == 750
    assert close(pr["effective_headroom_tb"], 92, 0.01)
    assert pr["effective_days_to_full"] == 46          # 92 TB / 2 TB/day
    assert pr["days_to_full"] == 171                   # vendor usable: unchanged (342 / 2)

    fc = capacity_projection.forecast_capacity(None, None, 30)
    assert fc["effective_usable_tb"] == 750 and fc["usable_tb"] == 1000
    assert close(fc["effective_current_pct"], 87.7, 0.05)
    assert fc["effective_days_to_full"] == 46 and fc["days_to_full"] == 171
    target = (datetime.now() + timedelta(days=100)).strftime("%Y-%m-%d")
    fc = capacity_projection.forecast_capacity(None, target, 30)
    # projected used ~ 658 + 2*99 = 856 -> 114% of effective (not clamped at 100)
    assert fc["effective_projected_pct"] > 100 and fc["projected_pct"] < 100


def test_array_rows():
    _ensure_session_stub()
    from app.api.v1 import arrays
    row = {"array_name": "a1", "vendor": "pure", "capacity_total": 1000 * TIB,
           "capacity_used": 600 * TIB, "capacity_used_pct": 60.0, "collected_at": None,
           "data_status": "never"}
    for conv in (arrays._row_to_table, lambda r: arrays._row_to_summary(r, {}),
                 lambda r: arrays._row_to_metrics(r, {})):
        out = conv(dict(row))
        assert out.capacity_used_pct == 60.0                       # vendor figure unchanged
        assert out.effective_usable_bytes == 750 * TIB
        assert close(out.effective_util_pct, 80)
    blank = arrays._row_to_table({"array_name": "never", "data_status": "never"})
    assert blank.effective_usable_bytes is None and blank.effective_util_pct is None


def test_policy_endpoint():
    import asyncio
    _ensure_session_stub()
    from app.api.v1 import analytics
    assert asyncio.run(analytics.get_capacity_policy()) == cp.policy()


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"ok  {t.__name__}")
    print(f"{len(tests)} passed")
