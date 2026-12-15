"""
Capacity Excel export summaries (app/api/v1/analytics._summarize): grouping by
one or more keys (vendor x model, vendor x model x location), case-folded keys,
blank -> "Unknown", stale arrays left out, end-of-life arrays counted at used.
No database.

    cd backend && python tests/test_capacity_export_summary.py
"""

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import run_tests


def test_export_summary_by_model_and_location():
    from app.api.v1 import analytics as an
    from app.services import fleet_scope
    R = fleet_scope.REPORTING
    def row(model, loc, usable, used, eol=None, status=R):
        return {"vendor": "hpe", "model": model, "location": loc, "data_status": status, "eol": eol,
                "usable_tb": usable, "used_tb": used, "counted_usable_tb": used if eol else usable,
                "exempt_tb": used if eol else 0.0}
    rows = [row("Primera A670", "DDC", 100, 40), row("primera a670", "DDC", 100, 60),
            row("Primera A670", "IDC", 50, 10), row("3par 8400", "ADC", 80, 20, eol="eosl"),
            row("", "", 10, 1), row("Primera A670", "DDC", 999, 1, status="stale")]
    by_model = {r["model"]: r for r in an._summarize(rows, "vendor", "model")}
    assert set(by_model) == {"Primera A670", "3par 8400", "Unknown"}      # case folded, blank -> Unknown
    p = by_model["Primera A670"]
    assert (p["arrays"], p["usable_tb"], p["used_tb"]) == (3, 250, 110)    # stale row left out
    e = by_model["3par 8400"]
    assert (e["eol_arrays"], e["usable_tb"], e["eol_excluded_tb"]) == (1, 20, 60)
    cells = {(r["model"], r["location"]): r["arrays"] for r in an._summarize(rows, "vendor", "model", "location")}
    assert cells == {("Primera A670", "DDC"): 2, ("Primera A670", "IDC"): 1, ("3par 8400", "ADC"): 1,
                     ("Unknown", "Unknown"): 1}



if __name__ == "__main__":
    run_tests(dict(globals()), "capacity export summary")
