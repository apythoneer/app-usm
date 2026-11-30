"""
Copy ORBITS data from SQL Server (StorMart / USM) into Postgres (docs/postgres-migration.md).

Source = the app's normal SQL Server settings (SQL_SERVER, SQL_CRED_KEY via KeePass, ...).
Target = Postgres given by --pg (a libpq conninfo string, e.g. "host=... dbname=...") or
the PG_* settings + PG_CRED_KEY. The target tables must already exist (start the app
once with DB_ENGINE=postgres, or run init_database() in postgres mode).

    # everything, volume history limited to the last 30 days (the decided cut-over scope)
    python scripts/copy_mssql_to_pg.py --schema orbits_dev --volumes-days 30
    # interim layout (before the DBA creates the schemas): stormart."orbits_dev__<table>"
    python scripts/copy_mssql_to_pg.py --schema stormart --prefix orbits_dev__ --volumes-days 30

    # test database: a slice of the history + the shared dbo tables the app reads
    python scripts/copy_mssql_to_pg.py --pg "host=127.0.0.1 port=15432 dbname=postgres user=postgres" \
        --schema orbits_dev --history-days 2 --volumes-days 1 --with-shared

Re-runnable: each table is TRUNCATEd in the target before it is loaded (--append to skip
that). Rows are streamed with COPY; identity counters are moved past the copied ids.
Verification at the end compares row counts per table (same filter on both sides).
"""

import argparse
import datetime as dt
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ.setdefault("DB_ENGINE", "mssql")  # the source side of this tool is always SQL Server

import psycopg  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.db.session import get_connection  # noqa: E402

settings = get_settings()

# Load order doesn't matter (no FKs), but small tables first gives fast feedback.
TABLES = [
    "app_settings", "managed_arrays", "usm_dictionary", "chat_intent_examples", "chat_log",
    "daily_stats", "hardware_inventory", "metrics_current", "protection_groups_cache",
    "host_groups_cache", "hosts_cache", "volumes_cache", "messages",
    "metrics_history", "volumes_history",
]
# Time-windowed tables: (column, which --*-days option applies)
WINDOWED = {"metrics_history": ("collected_at", "history_days"),
            "volumes_history": ("collected_at", "volumes_days")}
# Shared tables other teams own (dbo in SQL Server, stormart in Postgres). Only copied
# into a TEST database (--with-shared) — production Postgres already has fresh copies.
SHARED = ["DimStorageFinance", "CMSHost", "CMSMalApps", "CMSMal2Server", "CMSMDBs", "CMSMDB2Server",
          "CMSDB2Mal", "AllArrayHostAppDBData", "CMSBackups", "CMSCluster", "CMSHosttoCluster",
          "CMSESX2Host", "CMSESX2VM", "SAN_Host_Switch"]

_MSSQL_TO_PG = {"nvarchar": "text", "varchar": "text", "nchar": "text", "char": "text", "ntext": "text",
                "text": "text", "datetime": "timestamp", "datetime2": "timestamp", "smalldatetime": "timestamp",
                "date": "date", "int": "integer", "bigint": "bigint", "smallint": "smallint", "tinyint": "smallint",
                "bit": "boolean", "float": "double precision", "real": "real", "decimal": "numeric",
                "numeric": "numeric", "money": "numeric", "uniqueidentifier": "text"}


def _pg_connect(args):
    if args.pg:
        return psycopg.connect(args.pg, autocommit=False, options="-c TimeZone=UTC")
    from app.services.keepass import get_credentials
    c = get_credentials(settings.pg_cred_key)
    return psycopg.connect(host=settings.pg_host, port=settings.pg_port, dbname=settings.pg_database,
                           user=c["username"], password=c["password"], sslmode=settings.pg_sslmode,
                           autocommit=False, options="-c TimeZone=UTC")


def _where(table, args):
    if table not in WINDOWED:
        return "", ()
    col, opt = WINDOWED[table]
    days = getattr(args, opt)
    if days is None:
        return "", ()
    since = dt.datetime.now() - dt.timedelta(days=days)
    return f" WHERE {col} >= ?", (since,)


def _copy(ms_cur, pg, src_schema, src_table, dst_schema, dst_table, where, params, args, cols=None):
    """Stream one table. cols=None -> intersect source columns with target columns."""
    with pg.cursor() as pc:
        pc.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s "
                   "ORDER BY ordinal_position", (dst_schema, dst_table))
        target_cols = [r[0] for r in pc.fetchall()]
    ms_cur.execute(f"SELECT TOP 0 * FROM {src_schema}.[{src_table}]")
    source_cols = [d[0] for d in ms_cur.description]
    if cols is None:
        lower = {c.lower(): c for c in source_cols}
        cols = [c for c in target_cols if c.lower() in lower]
        src_sel = [lower[c.lower()] for c in cols]
        missing = sorted(set(target_cols) - set(cols))
        if missing:
            print(f"   note: {dst_table}: target columns with no source (left NULL/default): {missing}")
    else:
        src_sel = cols
    if not args.append:
        with pg.cursor() as pc:
            pc.execute(f'TRUNCATE "{dst_schema}"."{dst_table}"')
    col_list = ", ".join(f'"{c}"' for c in cols)
    ms_cur.execute(f"SELECT {', '.join('[' + c + ']' for c in src_sel)} FROM {src_schema}.[{src_table}] WITH (NOLOCK){where}",
                   *params)
    n, t0 = 0, time.time()
    with pg.cursor() as pc:
        with pc.copy(f'COPY "{dst_schema}"."{dst_table}" ({col_list}) FROM STDIN') as cp:
            while True:
                rows = ms_cur.fetchmany(args.batch)
                if not rows:
                    break
                for r in rows:
                    # Postgres text can't hold NUL (0x00); SQL Server text can and does.
                    cp.write_row(tuple(v.replace("\x00", "") if isinstance(v, str) else v for v in r))
                n += len(rows)
                if n % (args.batch * 25) == 0:
                    print(f"   {dst_table}: {n:,} rows ({n / max(time.time() - t0, 0.001):,.0f}/s)", flush=True)
    pg.commit()
    return n, time.time() - t0


def _ensure_shared_table(ms_cur, pg, name, schema):
    """Create stormart."<name>" in a TEST database from the SQL Server column types."""
    ms_cur.execute("""SELECT c.name, t.name FROM sys.columns c JOIN sys.types t ON t.user_type_id = c.user_type_id
                      WHERE c.object_id = OBJECT_ID(?) ORDER BY c.column_id""", f"dbo.{name}")
    cols = ms_cur.fetchall()
    ddl = ", ".join(f'"{c}" {_MSSQL_TO_PG.get(t, "text")}' for c, t in cols)
    with pg.cursor() as pc:
        pc.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        pc.execute(f'CREATE TABLE IF NOT EXISTS "{schema}"."{name}" ({ddl})')
    pg.commit()
    return [c for c, _ in cols]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pg", help="libpq conninfo for the target (default: PG_* settings + PG_CRED_KEY)")
    ap.add_argument("--schema", default=settings.pg_table_schema or (settings.db_schema if settings.db_schema != "USM" else "orbits_dev"),
                    help="target schema (orbits / orbits_dev; interim: stormart). Default: PG_TABLE_SCHEMA or DB_SCHEMA")
    ap.add_argument("--prefix", default=settings.pg_table_prefix,
                    help="target table-name prefix (interim: orbits_dev__ / orbits__). Default: PG_TABLE_PREFIX")
    ap.add_argument("--source-schema", default="USM")
    ap.add_argument("--tables", default="all", help="comma list, or 'all'")
    ap.add_argument("--history-days", type=int, default=None, help="metrics_history window (default: all)")
    ap.add_argument("--volumes-days", type=int, default=30, help="volumes_history window (default: 30)")
    ap.add_argument("--with-shared", action="store_true", help="TEST DB ONLY: also copy dbo shared tables")
    ap.add_argument("--shared-schema", default=settings.pg_source_schema)
    ap.add_argument("--append", action="store_true", help="don't TRUNCATE target tables first")
    ap.add_argument("--batch", type=int, default=5000)
    ap.add_argument("--verify-only", action="store_true")
    args = ap.parse_args()

    tables = TABLES if args.tables == "all" else [t.strip() for t in args.tables.split(",")]
    ms = get_connection()
    ms_cur = ms.cursor()
    pg = _pg_connect(args)
    host = pg.info.host
    print(f"source: SQL Server {settings.sql_server}/{settings.sql_database}.{args.source_schema}")
    print(f"target: Postgres {host}/{pg.info.dbname}.{args.schema}.{args.prefix}*")
    dst = lambda t: f"{args.prefix}{t}"  # noqa: E731

    results = {}
    if not args.verify_only:
        if args.with_shared:
            for name in SHARED:
                cols = _ensure_shared_table(ms_cur, pg, name, args.shared_schema)
                n, secs = _copy(ms_cur, pg, "dbo", name, args.shared_schema, name, "", (), args, cols=cols)
                print(f"OK  shared {name:28s} {n:>11,} rows  {secs:6.1f}s")
        for t in tables:
            where, params = _where(t, args)
            n, secs = _copy(ms_cur, pg, args.source_schema, t, args.schema, dst(t), where, params, args)
            results[t] = n
            print(f"OK  {t:35s} {n:>11,} rows  {secs:6.1f}s  {where.strip()}")

    # identity counters past the copied ids (idempotent; also runs with --verify-only)
    with pg.cursor() as pc:
        pc.execute("""SELECT table_name FROM information_schema.columns
                      WHERE table_schema = %s AND column_name = 'id' AND is_identity = 'YES'""", (args.schema,))
        targets = {dst(t): t for t in tables}
        for (t,) in pc.fetchall():
            if t not in targets:
                continue
            pc.execute("SELECT pg_get_serial_sequence(%s, 'id')", (f'"{args.schema}"."{t}"',))
            seq = pc.fetchone()[0]
            pc.execute(f'SELECT setval(%s, GREATEST(COALESCE((SELECT MAX(id) FROM "{args.schema}"."{t}"), 0), 1))',
                       (seq,))
    pg.commit()

    # verify: same filter on both sides
    print("\nverify (rows source -> target):")
    bad = 0
    for t in tables:
        where, params = _where(t, args)
        if t in WINDOWED:
            # Compare exactly the time range that was copied (the "last N days" window
            # moves while a long copy runs): source rows between the target's first and
            # last copied timestamp vs the target's rows.
            col = WINDOWED[t][0]
            with pg.cursor() as pc:
                pc.execute(f'SELECT MIN("{col}"), MAX("{col}") FROM "{args.schema}"."{dst(t)}"')
                lo, hi = pc.fetchone()
            if lo is not None:
                where, params = f" WHERE {col} >= ? AND {col} <= ?", (lo, hi)
        ms_cur.execute(f"SELECT COUNT_BIG(*) FROM {args.source_schema}.[{t}] WITH (NOLOCK){where}", *params)
        src = ms_cur.fetchone()[0]
        with pg.cursor() as pc:
            pg_where = where.replace("?", "%s")
            pc.execute(f'SELECT COUNT(*) FROM "{args.schema}"."{dst(t)}"{pg_where}', params or None)
            got = pc.fetchone()[0]
        # Collectors keep writing to SQL Server unless they're paused (the real cutover
        # pauses them). A few NEW source rows on append-only tables are expected then.
        growing = t in WINDOWED or t in ("messages", "chat_log")
        ok = got == src or (growing and 0 < src - got <= max(src * 0.01, 50))
        bad += not ok
        note = f"  (+{src - got:,} new on source since the copy)" if ok and src != got else ""
        print(f"  {'OK ' if ok else 'BAD'} {t:35s} {src:>11,} -> {got:>11,}{note}")
    ms.close()
    pg.close()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
