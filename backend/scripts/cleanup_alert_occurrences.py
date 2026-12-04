"""
One-off cleanup: Oracle and Dell alert history inflated by unstable alert ids.

Until 2026-12 the Oracle and Dell alert collectors built message_id with Python's
hash(), which is salted per process. While several collectors (sandbox, dev, prod)
wrote the same SQL Server table, each process had its own id for the same alert:
every poll one process re-opened "its" row (occurrence_count + 1) and resolved the
other process's row, and every pod restart inserted a fresh copy. Result: one Oracle
"phone home service" problem carries ~32,000 occurrences on a single row and 317
copies, so the Alerts page showed "77,243x". Stable md5 ids (PR #131) and one writer
per table stopped it; this script repairs the rows already stored.

For each vendor (default: oracle, dell) it groups rows by alert episode
  (array_name, event, component_name, opened normalised to ISO UTC)
and in each group
  * keeps one row: the newest open row, else the newest row
  * deletes the other copies -- only ever RESOLVED rows (an open row is never deleted)
  * sets the kept row's occurrence_count to 1 and widens its first_seen / last_seen
    to cover the group
Rows outside a duplicate group with occurrence_count > 1 are reset to 1 as well (the
counts from that period came from the id churn, not from the array).

Idempotent: a second run finds nothing to do.

DRY RUN BY DEFAULT: prints what it would change. Pass --apply to write.

    cd backend && python scripts/cleanup_alert_occurrences.py
    cd backend && python scripts/cleanup_alert_occurrences.py --apply

Runs against whatever DB the backend settings point at (DB_ENGINE, PG_TABLE_PREFIX):
run it in the target environment's backend pod, after PR #131 (stable ids) is deployed.
"""

import argparse
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.collectors.alert_utils import to_iso_utc  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.db.session import get_db_cursor  # noqa: E402

SCHEMA = get_settings().db_schema
CHUNK = 500


def _truthy(v) -> bool:
    return bool(v) and str(v).lower() not in ("0", "false")


def plan(vendor: str) -> dict:
    with get_db_cursor() as cur:
        cur.execute(
            f"SELECT id, array_name, event, component_name, opened, resolved, occurrence_count, "
            f"first_seen, last_seen FROM {SCHEMA}.messages WITH (NOLOCK) WHERE vendor=?",
            (vendor,),
        )
        rows = cur.fetchall()

    groups = defaultdict(list)
    for r in rows:
        key = (r[1], r[2] or "", r[3] or "", to_iso_utc(r[4]))
        groups[key].append(r)

    deletes, keepers, resets = [], [], []
    for g in groups.values():
        open_rows = [r for r in g if not _truthy(r[5])]
        keep = max(open_rows or g, key=lambda r: r[0])
        for r in g:
            if r is not keep and _truthy(r[5]):
                deletes.append(r[0])
        firsts = [r[7] for r in g if r[7] is not None]
        lasts = [r[8] for r in g if r[8] is not None]
        if len(g) > 1 or (keep[6] or 1) > 1:
            keepers.append((keep[0], min(firsts) if firsts else None, max(lasts) if lasts else None))
        if (keep[6] or 1) > 1:
            resets.append(keep[0])

    top = sorted(rows, key=lambda r: -(r[6] or 0))[:3]
    return {
        "rows": len(rows),
        "episodes": len(groups),
        "deletes": deletes,
        "keepers": keepers,
        "resets": resets,
        "sum_before": sum(int(r[6] or 0) for r in rows),
        "top": [(r[1], (r[2] or "")[:50], int(r[6] or 0)) for r in top],
    }


def apply(p: dict) -> None:
    ids = p["deletes"]
    for i in range(0, len(ids), CHUNK):
        chunk = ids[i:i + CHUNK]
        with get_db_cursor() as cur:
            cur.execute(f"DELETE FROM {SCHEMA}.messages WHERE resolved=1 AND id IN "
                        f"({','.join('?' * len(chunk))})", tuple(chunk))
    for kid, first, last in p["keepers"]:
        with get_db_cursor() as cur:
            cur.execute(
                f"UPDATE {SCHEMA}.messages SET occurrence_count=1, "
                f"first_seen=COALESCE(?, first_seen), last_seen=COALESCE(?, last_seen) WHERE id=?",
                (first, last, kid),
            )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vendor", action="append", help="vendor to clean (repeatable; default oracle and dell)")
    ap.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    args = ap.parse_args()

    for vendor in args.vendor or ["oracle", "dell"]:
        p = plan(vendor)
        print(f"{vendor}: {p['rows']:,} rows = {p['episodes']:,} alert episodes; "
              f"delete {len(p['deletes']):,} resolved copies; "
              f"reset occurrence_count on {len(p['resets']):,} kept rows; "
              f"total occurrences {p['sum_before']:,} -> {p['episodes']:,}")
        for a, e, n in p["top"]:
            print(f"    worst before: {a} '{e}' occurrence_count={n:,}")
        if args.apply and (p["deletes"] or p["keepers"]):
            apply(p)
            print(f"    applied")
    if not args.apply:
        print("\nDRY RUN - nothing written. Re-run with --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
