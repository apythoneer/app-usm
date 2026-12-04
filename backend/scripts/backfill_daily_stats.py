"""
Recompute past daily_stats capacity rows with the current fleet definition.

daily_stats feeds the Capacity page's fleet trend, the growth projection and the
fleet forecast. Until the fleet-scope change (app/services/fleet_scope.py) each
day's row counted every NetApp AFF-A400 cluster three times (cluster-mgmt name +
both node names) and averaged per-array utilisation unweighted. New rows use one
identity per cluster and used/usable. Left alone, the old rows would put a step of
about -1,000 TiB used / -2,600 TiB usable into the trend on the deploy date, and
the 90-day projection would flip to "declining".

For each day in the window this rebuilds, from metrics_history:
    total_capacity_tb, total_used_tb   sum of each array's daily-average capacity,
                                       over arrays sampled that day, leaving out the
                                       duplicate NetApp identities (TiB)
    avg_utilization_pct                total_used_tb / total_capacity_tb * 100
Other columns (array count, alert counts, latency, data reduction) are untouched.
Today's row is skipped (calculate_daily_stats owns it).

Dry run by default — prints old vs new per day and writes nothing:

    cd backend
    DB_ENGINE=postgres DB_SCHEMA=orbits PG_TABLE_SCHEMA=stormart PG_TABLE_PREFIX=orbits__ \\
        PG_CRED_KEY=postgres_db_creds python scripts/backfill_daily_stats.py --days 400
    ... --apply      # write the new values (run once per environment, after the
                     # fleet-scope release has collected at least one NetApp cycle)
"""

import argparse
import os
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("RUN_SCHEDULER", "false")

from app.core.config import get_settings  # noqa: E402
from app.db.session import get_db_cursor  # noqa: E402
from app.services import fleet_scope  # noqa: E402

SCHEMA = get_settings().db_schema
TIB = fleet_scope.TIB
CHUNK_DAYS = 31  # one GROUP BY per month keeps each statement well inside the query timeout


def _as_date(v) -> date:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()


def recompute(days: int) -> dict:
    """{date: (capacity_tb, used_tb, util_pct, arrays)} from metrics_history."""
    scope = fleet_scope.load_scope(max_age=0)
    dupes = set(scope.names(fleet_scope.DUPLICATE))
    print(f"leaving out duplicate NetApp identities: {', '.join(sorted(dupes)) or '(none)'}")
    sums: dict = {}
    end = datetime.utcnow().date()
    start = end - timedelta(days=days)
    lo = start
    while lo < end:
        hi = min(lo + timedelta(days=CHUNK_DAYS), end)
        with get_db_cursor() as cursor:
            cursor.execute(
                f"""SELECT CAST(collected_at AS DATE) AS d, array_name,
                           AVG(CAST(capacity_total AS FLOAT)) AS total,
                           AVG(CAST(capacity_used AS FLOAT))  AS used
                    FROM {SCHEMA}.metrics_history WITH (NOLOCK)
                    WHERE collected_at >= ? AND collected_at < ? AND capacity_total > 0
                    GROUP BY CAST(collected_at AS DATE), array_name""",
                (datetime.combine(lo, datetime.min.time()), datetime.combine(hi, datetime.min.time())),
            )
            for d, name, total, used in cursor.fetchall():
                if name in dupes:
                    continue
                s = sums.setdefault(_as_date(d), [0.0, 0.0, 0])
                s[0] += float(total or 0)
                s[1] += float(used or 0)
                s[2] += 1
        lo = hi
    return {d: (t / TIB, u / TIB, (u / t * 100.0) if t else 0.0, n) for d, (t, u, n) in sums.items()}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=400, help="trailing window to rebuild (default 400)")
    ap.add_argument("--apply", action="store_true", help="write the new values (default: dry run)")
    args = ap.parse_args()

    new = recompute(args.days)
    with get_db_cursor() as cursor:
        cursor.execute(
            f"SELECT stat_date, total_capacity_tb, total_used_tb, avg_utilization_pct "
            f"FROM {SCHEMA}.daily_stats WITH (NOLOCK) ORDER BY stat_date"
        )
        old = {_as_date(r[0]): r[1:] for r in cursor.fetchall()}

    today = datetime.utcnow().date()
    todo = []
    print(f"{'date':<11} {'old usable':>11} {'new usable':>11} {'old used':>10} {'new used':>10} "
          f"{'old util':>8} {'new util':>8} {'arrays':>6}")
    for d in sorted(old):
        if d >= today or d not in new:
            continue
        o_cap, o_used, o_util = (float(x or 0) for x in old[d])
        n_cap, n_used, n_util, n = new[d]
        print(f"{d.isoformat():<11} {o_cap:>11.1f} {n_cap:>11.1f} {o_used:>10.1f} {n_used:>10.1f} "
              f"{o_util:>7.1f}% {n_util:>7.1f}% {n:>6}")
        todo.append((n_cap, n_used, n_util, d))
    skipped = sorted(d for d in old if d < today and d not in new)
    if skipped:
        print(f"{len(skipped)} daily_stats day(s) have no metrics_history in the window — left unchanged")

    if not args.apply:
        print(f"\nDRY RUN — {len(todo)} row(s) would be updated. Re-run with --apply to write.")
        return
    with get_db_cursor() as cursor:
        for n_cap, n_used, n_util, d in todo:
            cursor.execute(
                f"UPDATE {SCHEMA}.daily_stats SET total_capacity_tb=?, total_used_tb=?, "
                f"avg_utilization_pct=? WHERE stat_date=?",
                (n_cap, n_used, n_util, d),
            )
    print(f"\nUpdated {len(todo)} daily_stats row(s).")


if __name__ == "__main__":
    main()
