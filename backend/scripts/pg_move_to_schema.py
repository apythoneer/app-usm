"""
Move ORBITS' interim objects (stormart."orbits_dev__<name>") into a real schema
(orbits_dev."<name>") once the DBA has created it (docs/postgres-migration.md).

Metadata only, no data is copied: ALTER TABLE / ALTER COLLATION ... SET SCHEMA, then
RENAME to drop the prefix (tables, their indexes and constraints; identity sequences
move with their tables). The interim vw_cms_* views are dropped; the app recreates them
in the new schema at startup. Everything runs in ONE transaction.

    # print the plan (default)
    python scripts/pg_move_to_schema.py --from-schema stormart --prefix orbits_dev__ --to-schema orbits_dev
    # do it (stop the app first), then set PG_TABLE_SCHEMA= / PG_TABLE_PREFIX= (empty) and DB_SCHEMA=orbits_dev
    python scripts/pg_move_to_schema.py ... --apply

Connection: --pg "<libpq conninfo>" or the PG_* settings + PG_CRED_KEY.
"""

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import psycopg  # noqa: E402

from app.core.config import get_settings  # noqa: E402

settings = get_settings()


def _connect(conninfo):
    if conninfo:
        return psycopg.connect(conninfo)
    from app.services.keepass import get_credentials
    c = get_credentials(settings.pg_cred_key)
    return psycopg.connect(host=settings.pg_host, port=settings.pg_port, dbname=settings.pg_database,
                           user=c["username"], password=c["password"], sslmode=settings.pg_sslmode)


def plan(cur, src, prefix, dst):
    like = prefix.replace("_", r"\_") + "%"
    sql = []
    cur.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (dst,))
    if not cur.fetchone():
        raise SystemExit(f"target schema {dst!r} doesn't exist yet (the DBA creates it)")
    # views first: they depend on the tables' names, and the app recreates them
    cur.execute("SELECT viewname FROM pg_views WHERE schemaname = %s AND viewname LIKE %s", (src, like))
    for (v,) in cur.fetchall():
        sql.append(f'DROP VIEW "{src}"."{v}";')
    cur.execute("""SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname = %s AND c.relkind = 'r' AND c.relname LIKE %s ORDER BY 1""", (src, like))
    tables = [r[0] for r in cur.fetchall()]
    for t in tables:
        new = t[len(prefix):]
        sql.append(f'ALTER TABLE "{src}"."{t}" SET SCHEMA "{dst}";')
        sql.append(f'ALTER TABLE "{dst}"."{t}" RENAME TO "{new}";')
    # indexes + constraints (pk) carry the prefix too
    cur.execute("""SELECT i.relname, EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.oid) AS is_con,
                          t.relname
                   FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class t ON t.oid = x.indrelid
                   JOIN pg_namespace n ON n.oid = t.relnamespace
                   WHERE n.nspname = %s AND t.relname LIKE %s ORDER BY 1""", (src, like))
    for idx, is_con, t in cur.fetchall():
        if not idx.startswith(prefix):
            continue
        new = idx[len(prefix):]
        if is_con:
            sql.append(f'ALTER TABLE "{dst}"."{t[len(prefix):]}" RENAME CONSTRAINT "{idx}" TO "{new}";')
        else:
            sql.append(f'ALTER INDEX "{dst}"."{idx}" RENAME TO "{new}";')
    cur.execute("""SELECT c.collname FROM pg_collation c JOIN pg_namespace n ON n.oid = c.collnamespace
                   WHERE n.nspname = %s AND c.collname LIKE %s""", (src, like))
    for (coll,) in cur.fetchall():
        sql.append(f'ALTER COLLATION "{src}"."{coll}" SET SCHEMA "{dst}";')
        sql.append(f'ALTER COLLATION "{dst}"."{coll}" RENAME TO "{coll[len(prefix):]}";')
    return tables, sql


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pg")
    ap.add_argument("--from-schema", default=settings.pg_table_schema or "stormart")
    ap.add_argument("--prefix", default=settings.pg_table_prefix or "orbits_dev__")
    ap.add_argument("--to-schema", required=True)
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    if not a.prefix:
        raise SystemExit("--prefix is required (the interim objects are identified by it)")
    conn = _connect(a.pg)
    with conn.cursor() as cur:
        tables, sql = plan(cur, a.from_schema, a.prefix, a.to_schema)
    print(f"-- {len(tables)} tables: {a.from_schema}.{a.prefix}* -> {a.to_schema}.*")
    print("\n".join(sql))
    if not a.apply:
        print("\n-- dry run; add --apply to execute (one transaction)")
        return 0
    with conn.cursor() as cur:
        for s in sql:
            cur.execute(s)
    conn.commit()
    print(f"\n-- applied. Now set DB_SCHEMA={a.to_schema}, PG_TABLE_SCHEMA= and PG_TABLE_PREFIX= (empty) and restart.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
