"""
Compare SQL Server's text sort order with Postgres collations for our name columns
(docs/postgres-migration.md). Paged lists (hosts, volumes) must show the same rows on
the same page after the move, so the Postgres collation has to sort like SQL Server's.

    python scripts/pg_collation_check.py "host=... dbname=... user=..." [schema]
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ["DB_ENGINE"] = "mssql"

import psycopg  # noqa: E402

from app.db.session import get_connection  # noqa: E402

CHECKS = [("hosts_cache", "host_name"), ("volumes_cache", "volume_name"), ("managed_arrays", "array_name"),
          ("messages", "event"), ("hosts_cache", "host_group")]
COLLATIONS = ["default", "und-x-icu", "orbits_sqlserver"]
# SQL Server word sort (SQL_Latin1_General_CP1_CI_AS on nvarchar) ignores hyphens when
# sorting; ICU root with '-' made ignorable gets closest (tested 2026-11-30: arrays and
# host groups identical; hosts 22/2,693 and volumes 144/29,408 positions differ, all
# names with & / or '). Must match ORBITS_COLLATION_RULES in app/db/session.py.
RULES = "&[last tertiary ignorable] = '-' = ''''"


def main() -> None:
    pg = psycopg.connect(sys.argv[1])
    schema = sys.argv[2] if len(sys.argv) > 2 else "orbits_dev"
    ms = get_connection().cursor()
    pg.execute("DROP COLLATION IF EXISTS orbits_sqlserver")
    pg.execute("CREATE COLLATION orbits_sqlserver (provider = icu, locale = 'und', rules = '"
               + RULES.replace("'", "''") + "')")
    pg.commit()
    ms.execute("SELECT CONVERT(varchar(100), DATABASEPROPERTYEX(DB_NAME(), 'Collation'))")
    print("SQL Server collation:", ms.fetchone()[0])
    print("Postgres default:", pg.execute("SELECT datcollate, datlocprovider FROM pg_database "
                                          "WHERE datname = current_database()").fetchone())
    for table, col in CHECKS:
        ms.execute(f"SELECT DISTINCT {col} FROM USM.{table} WITH (NOLOCK) WHERE {col} IS NOT NULL ORDER BY {col}")
        want = [r[0] for r in ms.fetchall()]
        for coll in COLLATIONS:
            clause = "" if coll == "default" else f' COLLATE "{coll}"'
            got = [r[0] for r in pg.execute(
                f'SELECT DISTINCT "{col}"{clause} AS v FROM "{schema}"."{table}" WHERE "{col}" IS NOT NULL ORDER BY 1').fetchall()]
            common = set(want) & set(got)
            a = [x for x in want if x in common]
            b = [x for x in got if x in common]
            diffs = sum(1 for p, q in zip(a, b) if p != q)
            first = next((i for i, (p, q) in enumerate(zip(a, b)) if p != q), None)
            verdict = "SAME ORDER" if first is None else f"{diffs} positions differ, first #{first}: {a[first]!r} vs {b[first]!r}"
            print(f"  {table + '.' + col:28s} {coll:12s} n={len(common):>6}  {verdict}")


if __name__ == "__main__":
    main()
