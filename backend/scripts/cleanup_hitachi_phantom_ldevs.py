"""
One-off cleanup: delete the phantom Hitachi "volumes" stored before the LDEV paging fix.

Until 2026-12 the Hitachi volumes collector fell back to an UNFILTERED
`ldevs?count=8192` query, which returns LDEV *slots* 0-8191 whether or not a volume is
defined there. Every empty slot was stored as a zero-size volume named "LDEV:nnnnn"
(no label): ~7,800 per VSP F900, 38,692 rows in volumes_cache across the five arrays,
and the same again in volumes_history every 30 minutes.

The fixed collector replaces an array's rows on its first complete run, so normally
only volumes_history still holds phantoms after deploy. This script removes them from
volumes_cache (any array whose first run hasn't happened or failed) and, with
--history, from volumes_history.

A phantom row is: vendor='hitachi', size = 0, volume_name LIKE 'LDEV:%' with no
" (label)" suffix. Defined LDEVs always have a capacity, so no real volume matches.

DRY RUN BY DEFAULT: it only counts. Pass --apply to delete.

    cd backend && python scripts/cleanup_hitachi_phantom_ldevs.py              # counts
    cd backend && python scripts/cleanup_hitachi_phantom_ldevs.py --history    # + history counts
    cd backend && python scripts/cleanup_hitachi_phantom_ldevs.py --history --apply

Runs against whatever DB the backend settings point at (DB_ENGINE, PG_TABLE_PREFIX):
run it in the target environment's backend/collector pod. History deletes go per array
in --window-hours slices so no transaction is huge; it is safe to stop and re-run.
"""

import argparse
import os
import sys
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import get_settings  # noqa: E402
from app.db.session import get_db_cursor  # noqa: E402

SCHEMA = get_settings().db_schema
PHANTOM = ("vendor='hitachi' AND size=0 AND volume_name LIKE 'LDEV:%' "
           "AND volume_name NOT LIKE '% (%'")


def per_array(table: str) -> list:
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, COUNT(*) FROM {SCHEMA}.{table} WITH (NOLOCK) "
                    f"WHERE {PHANTOM} GROUP BY array_name ORDER BY array_name")
        return [(r[0], int(r[1])) for r in cur.fetchall()]


def history_span(array_name: str):
    with get_db_cursor() as cur:
        cur.execute(f"SELECT MIN(collected_at), MAX(collected_at) FROM {SCHEMA}.volumes_history "
                    f"WITH (NOLOCK) WHERE array_name=? AND {PHANTOM}", (array_name,))
        return cur.fetchone()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="delete (default: dry run, counts only)")
    ap.add_argument("--history", action="store_true", help="also clean volumes_history")
    ap.add_argument("--window-hours", type=int, default=6, help="history delete slice (default 6h)")
    args = ap.parse_args()
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"[{mode}] schema={SCHEMA}")

    total = 0
    for array_name, n in per_array("volumes_cache"):
        print(f"  volumes_cache    {array_name:14s} {n:>10,} phantom rows")
        total += n
        if args.apply:
            with get_db_cursor() as cur:
                cur.execute(f"DELETE FROM {SCHEMA}.volumes_cache WHERE array_name=? AND {PHANTOM}",
                            (array_name,))
                print(f"    deleted {cur.rowcount or 0:,}")
    print(f"  volumes_cache total: {total:,}")

    if args.history:
        htotal = 0
        for array_name, n in per_array("volumes_history"):
            print(f"  volumes_history  {array_name:14s} {n:>10,} phantom rows")
            htotal += n
            if not args.apply:
                continue
            lo, hi = history_span(array_name)
            if lo is None:
                continue
            step = timedelta(hours=max(args.window_hours, 1))
            t, done = lo, 0
            while t <= hi:
                with get_db_cursor() as cur:
                    cur.execute(f"DELETE FROM {SCHEMA}.volumes_history WHERE array_name=? "
                                f"AND collected_at >= ? AND collected_at < ? AND {PHANTOM}",
                                (array_name, t, t + step))
                    done += cur.rowcount or 0
                t += step
            print(f"    deleted {done:,}")
        print(f"  volumes_history total: {htotal:,}")

    if not args.apply:
        print("Dry run: nothing changed. Re-run with --apply to delete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
