"""
Alerts list API (app/api/v1/alerts.py): the Datadog "paged" filter and the
datadog_paged flag. No database: the cursor is a recording FakeCursor.

    cd backend && python tests/test_alerts_api.py
"""

import types

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import FakeCursor, fake_cursor, run_tests

from app.api.v1 import alerts as api


def _run(**kw):
    """Call _fetch_alerts with a fake cursor and no excluded arrays; return the
    (count sql, data sql, data params)."""
    cur = FakeCursor({"SELECT COUNT(*)": [(0,)]})
    orig = (api.get_db_cursor, api.fleet_scope.load_scope)
    api.get_db_cursor = fake_cursor(cur)
    api.fleet_scope.load_scope = lambda: types.SimpleNamespace(excluded=set())
    try:
        args = dict(array_name=None, severity=None, vendor=None, resolved=None,
                    suppressed=False, limit=50, offset=0)
        args.update(kw)
        api._fetch_alerts(**args)
    finally:
        api.get_db_cursor, api.fleet_scope.load_scope = orig
    (count_sql, _), (data_sql, data_params) = cur.calls
    return count_sql, data_sql, data_params


def test_no_paged_filter_by_default():
    count_sql, data_sql, _ = _run()
    assert "datadog_notified" not in count_sql and "datadog_notified" not in data_sql


def test_paged_true_filters_on_any_datadog_trace():
    count_sql, data_sql, params = _run(paged=True)
    for sql in (count_sql, data_sql):
        assert api.PAGED_SQL in sql and f"NOT {api.PAGED_SQL}" not in sql
    # the paged filter adds no bind parameters
    assert tuple(params) == (0, 0, 50)


def test_paged_false_is_the_complement():
    count_sql, _, _ = _run(paged=False, resolved=True)
    assert f"NOT {api.PAGED_SQL}" in count_sql


def test_active_view_applies_paged_after_collapsing():
    count_sql, _, _ = _run(paged=True, resolved=False)
    inner, outer = count_sql.split(") m WHERE m.grp_rn = 1")
    assert api.PAGED_SQL not in inner and api.PAGED_SQL in outer


def test_resolved_column_is_sortable():
    _, data_sql, _ = _run(sort_by="closed", sort_dir="asc")
    assert "ORDER BY m.closed ASC, m.id DESC" in data_sql


def test_datadog_paged_survives_the_recovery():
    base = {"id": 1, "array_name": "a1", "vendor": "pure", "severity": "critical"}
    assert not api._row_to_alert(base).datadog_paged
    assert api._row_to_alert({**base, "datadog_notified": "2026-12-08 10:00:00"}).datadog_paged
    # recovery sent now: the send time stays and datadog_resolved is stamped
    now = api._row_to_alert({**base, "resolved": 1, "datadog_notified": "2026-12-08 10:00:00",
                             "datadog_resolved": "2026-12-08 11:00:00"})
    assert now.datadog_paged and now.datadog_notified and now.datadog_resolved
    # recovered before datadog_resolved existed: datadog_notified was cleared, id / link stay
    recovered = api._row_to_alert({**base, "resolved": 1, "datadog_notified": None,
                                   "datadog_event_id": "7712", "datadog_event_url": ""})
    assert recovered.datadog_paged and recovered.datadog_notified is None
    assert not api._row_to_alert({**base, "datadog_event_id": "", "datadog_event_url": None}).datadog_paged


if __name__ == "__main__":
    run_tests(dict(globals()), "alerts API")
