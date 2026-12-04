"""
One-off backfill: Oracle ZFSSA volume compression ratios stored in hundredths.

ZFSSA reports a share's `compressratio` in hundredths (100 = 1.00x, 722 = 7.22x).
Until 2026-12 the Oracle volumes collector stored it as-is, so the Volumes page showed
"722:1". The collector now divides by 100; this fixes the rows already stored.

A row needs fixing when vendor='oracle' AND data_reduction >= 100: a real ratio is
never 100:1 or more, and a hundredths value is never below 100 (1.00x). That makes the
UPDATE idempotent: a fixed row (7.22) no longer matches.

DRY RUN BY DEFAULT: it only counts. Pass --apply to update.

    cd backend && python scripts/backfill_oracle_compressratio.py              # counts
    cd backend && python scripts/backfill_oracle_compressratio.py --history    # + history counts
    cd backend && python scripts/backfill_oracle_compressratio.py --history --apply

Runs against whatever DB the backend settings point at (DB_ENGINE, PG_TABLE_PREFIX):
run it in the target environment's backend/collector pod, after the collector fix is
deployed (otherwise the next volumes run writes hundredths again).
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import get_settings  # noqa: E402
from app.db.session import get_db_cursor  # noqa: E402

SCHEMA = get_settings().db_schema
NEEDS_FIX = "vendor='oracle' AND data_reduction >= 100"


def per_array(table: str) -> list:
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, COUNT(*), MAX(data_reduction) FROM {SCHEMA}.{table} "
                    f"WITH (NOLOCK) WHERE {NEEDS_FIX} GROUP BY array_name ORDER BY array_name")
        return [(r[0], int(r[1]), r[2]) for r in cur.fetchall()]


def fix(table: str, apply: bool) -> int:
    total = 0
    for array_name, n, worst in per_array(table):
        print(f"  {table:16s} {array_name:14s} {n:>9,} rows (max {worst} -> {round(worst / 100, 2)})")
        total += n
        if apply:
            with get_db_cursor() as cur:
                cur.execute(f"UPDATE {SCHEMA}.{table} SET data_reduction = data_reduction / 100.0 "
                            f"WHERE array_name=? AND {NEEDS_FIX}", (array_name,))
                print(f"    updated {cur.rowcount or 0:,}")
    print(f"  {table} total: {total:,}")
    return total


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="update (default: dry run, counts only)")
    ap.add_argument("--history", action="store_true", help="also fix volumes_history")
    args = ap.parse_args()
    print(f"[{'APPLY' if args.apply else 'DRY RUN'}] schema={SCHEMA}")
    fix("volumes_cache", args.apply)
    if args.history:
        fix("volumes_history", args.apply)
    if not args.apply:
        print("Dry run: nothing changed. Re-run with --apply to update.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
