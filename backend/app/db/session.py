"""
Database session management — pyodbc connection pool for SQL Server.
FastAPI uses run_in_threadpool to keep async handlers non-blocking.

Uses pyodbc's built-in connection pooling for efficient connection reuse.
"""

import logging
import threading
import pyodbc
from contextlib import contextmanager
from typing import Generator, Optional

from app.core.config import get_settings
from app.services.keepass import get_sql_credentials

logger = logging.getLogger("usm.db")
settings = get_settings()
SCHEMA = settings.db_schema

# Enable pyodbc's built-in connection pooling
pyodbc.pooling = True

# Cache the connection string (thread-safe, credentials rarely change)
_conn_str_cache: Optional[str] = None
_conn_str_lock = threading.Lock()


def _build_conn_str(username: str, password: str) -> str:
    preferred = [settings.sql_driver, "ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server"]
    available = pyodbc.drivers()
    driver = next((d for d in preferred if d in available), preferred[-1])
    return (
        f"DRIVER={{{driver}}};"
        f"SERVER={settings.sql_server};"
        f"DATABASE={settings.sql_database};"
        f"UID={username};PWD={password};"
        "TrustServerCertificate=yes;Connection Timeout=60;"
    )


def _get_conn_str() -> str:
    """Get cached connection string, building it once from KeePass."""
    global _conn_str_cache
    if _conn_str_cache:
        return _conn_str_cache
    with _conn_str_lock:
        if not _conn_str_cache:
            creds = get_sql_credentials()
            _conn_str_cache = _build_conn_str(creds["username"], creds["password"])
    return _conn_str_cache


def is_postgres() -> bool:
    """DB_ENGINE=postgres: AWS RDS stormart01p via app/db/pg_compat.py."""
    return settings.db_engine.lower() in ("postgres", "postgresql", "pg")


def invalidate_conn_str_cache():
    """Call after credential refresh to rebuild connection string."""
    global _conn_str_cache
    with _conn_str_lock:
        _conn_str_cache = None
    if is_postgres():
        from app.db.pg_compat import reset_pool
        reset_pool()


def get_connection() -> pyodbc.Connection:
    """Get a pooled pyodbc connection (credentials cached from KeePass).

    Pre-ping: pyodbc's built-in pool can return a connection that died while SQL
    Server was down/restarting. The first real query on such a connection hangs or
    errors — which is what turned a brief DB outage into app-wide thrash that only
    a manual container restart cleared. So before handing a connection back, run a
    cheap ``SELECT 1``; if it fails, close the dead connection (which evicts it from
    the ODBC pool) and retry with a fresh one. A DB bounce then self-heals within a
    few requests instead of wedging the single worker. Toggle via DB_PREPING.

    With DB_ENGINE=postgres this returns a pyodbc-shaped PgConnection from a psycopg
    pool instead (the pool pre-pings on checkout); callers don't change.
    """
    if is_postgres():
        from app.db.pg_compat import get_pg_connection
        return get_pg_connection()

    conn_str = _get_conn_str()

    if not settings.db_preping:
        conn = pyodbc.connect(conn_str, autocommit=False)
        conn.timeout = settings.db_query_timeout  # per-query statement timeout (fail fast)
        return conn

    attempts = max(1, settings.db_conn_max_retries)
    last_err: Optional[Exception] = None
    for i in range(attempts):
        conn = pyodbc.connect(conn_str, autocommit=False)
        conn.timeout = settings.db_query_timeout
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            cur.close()
            return conn
        except Exception as e:
            # Dead pooled connection — discard it (close evicts it from the pool)
            # and try again with a fresh one.
            last_err = e
            try:
                conn.close()
            except Exception:
                pass
            logger.warning(
                f"DB pre-ping failed (attempt {i + 1}/{attempts}); "
                f"discarded a stale pooled connection: {str(e)[:120]}"
            )
    # All attempts failed — surface the real error to the caller.
    raise last_err if last_err else pyodbc.Error("get_connection: pre-ping exhausted")


@contextmanager
def get_db_cursor() -> Generator:
    """
    Context manager yielding a cursor with auto commit/rollback.
    Uses connection pooling for efficient reuse.
    Use inside sync functions called via run_in_threadpool.

    Postgres: a failed statement aborts the whole transaction even if the caller
    catches the error. The commit then raises TransactionAborted when the
    transaction held writes, instead of psycopg silently rolling them back
    (PgConnection.commit). Wrap statements whose failure is tolerated in
    savepoint(cursor).
    """
    conn: Optional[pyodbc.Connection] = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        yield cursor
        conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass  # connection may already be dead
        raise
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass  # pooling handles cleanup


@contextmanager
def get_fast_cursor() -> Generator:
    """
    Like get_db_cursor() but enables pyodbc fast_executemany on the cursor.

    Use for bulk INSERT/UPDATE via cursor.executemany(...). Dramatically reduces
    round-trips to SQL Server (10-50x) for large batches like volume inventory.
    """
    conn: Optional[pyodbc.Connection] = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        try:
            cursor.fast_executemany = True
        except Exception:
            pass  # driver may not support it; executemany still works, just slower
        yield cursor
        conn.commit()
    except Exception:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


@contextmanager
def savepoint(cursor, name: str = "orbits_sp") -> Generator:
    """Run best-effort statements so their failure doesn't poison the transaction.

    On Postgres any failed statement aborts the transaction (every later statement,
    and the commit, fail). Inside this block a failure rolls back to a SAVEPOINT
    and re-raises, so the caller can catch it and carry on. SQL Server doesn't
    abort the transaction on a statement error, so there it's a no-op.

        try:
            with savepoint(cursor):
                cursor.execute(...)
        except Exception as e:
            logger.warning(...)
    """
    native = getattr(cursor, "execute_native", None)  # PgCursor only
    if native is None:
        yield
        return
    native(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        native(f"ROLLBACK TO SAVEPOINT {name}")
        raise
    native(f"RELEASE SAVEPOINT {name}")


# LIKE with user input: escape the wildcards so `search=%` or `_` match literally.
# `[` is a wildcard on SQL Server. Both engines accept ESCAPE '\'.
LIKE_ESCAPE = "ESCAPE '\\'"


def like_escape(text: str) -> str:
    """text with LIKE's \\ % _ [ escaped, for `col LIKE ? ESCAPE '\\'` (LIKE_ESCAPE)."""
    for ch in ("\\", "%", "_", "["):
        text = text.replace(ch, "\\" + ch)
    return text


def like_contains(text: str) -> str:
    """'%text%' with text matched literally (see like_escape)."""
    return f"%{like_escape(text)}%"


_EXT_METRIC_COLS = ("nic_util_pct", "total_provisioned", "san_latency_us",
                    "queue_latency_us", "nic_errors_per_sec", "hw_temp_c")


def update_extended_metrics(cursor, schema: str, array_name: str, data: dict) -> None:
    """Supplementary UPDATE of the expansion metrics (NIC util, over-subscription,
    latency breakdown, port errors, hw temp) onto metrics_current — so each vendor's
    save() doesn't have to thread all of them through its main upsert. COALESCE keeps
    the last-known value when a metric wasn't collected this cycle. Best-effort."""
    if not any(c in data for c in _EXT_METRIC_COLS):
        return
    sets = ", ".join(f"{c}=COALESCE(?, {c})" for c in _EXT_METRIC_COLS)
    vals = [data.get(c) for c in _EXT_METRIC_COLS]
    try:
        # In a savepoint: on Postgres a failure here would otherwise abort the
        # caller's whole save transaction.
        with savepoint(cursor, "ext_metrics"):
            cursor.execute(
                f"UPDATE {schema}.metrics_current SET {sets} WHERE array_name=?",
                (*vals, array_name),
            )
    except Exception as e:
        logger.debug(f"[{array_name}] extended-metrics update skipped: {e}")


def would_shrink_below(
    cursor,
    table: str,
    array_name: str,
    incoming_count: int,
    min_ratio: float = 0.5,
    extra_where: str = "",
    extra_params: tuple = (),
) -> tuple:
    """
    Decide whether a delete-then-insert replace looks like a PARTIAL collection.

    Returns (blocked, existing_count). `blocked` is True when replacing this
    array's rows would drop the count below `min_ratio` of what is already stored
    — the signature of a failed/partial collect (e.g. an LDEV query that timed out
    mid-pagination), not a real inventory change.

    Never blocks when there is nothing to protect (existing == 0) or when the
    incoming set is empty (that's the caller's separate empty-collect guard).
    A blocked replace should PRESERVE existing data, not delete it.
    """
    if min_ratio <= 0 or incoming_count <= 0:
        return False, incoming_count and -1 or 0
    cursor.execute(
        f"SELECT COUNT(*) FROM {table} WHERE array_name=?{extra_where}",
        (array_name, *extra_params),
    )
    existing = cursor.fetchone()[0]
    if existing == 0:
        return False, 0
    return (incoming_count < existing * min_ratio), existing


def batch_upsert(
    cursor,
    table: str,
    key_cols: tuple,
    update_cols: tuple,
    rows: list,
    *,
    array_name: str,
    delete_missing: bool = True,
    extra_where: str = "",
    extra_params: tuple = (),
    batch_size: int = 1000,
) -> int:
    """
    Set-based upsert for cache tables (volumes_cache, hosts_cache, etc).

    Strategy (avoids the per-row SELECT-then-INSERT/UPDATE N+1 antipattern):
      1. ONE SELECT to load existing key values for this array.
      2. Partition incoming rows into inserts vs updates in memory.
      3. Bulk DELETE rows that no longer exist (optional, chunked).
      4. Bulk INSERT new rows via executemany (fast_executemany).
      5. Bulk UPDATE changed rows via executemany.

    Args:
        cursor:        a cursor from get_fast_cursor().
        table:         fully-qualified table name (e.g. f"{SCHEMA}.volumes_cache").
        key_cols:      columns that uniquely identify a row WITHIN the array
                       (e.g. ("volume_name",)). array_name is always included.
        update_cols:   non-key columns to insert/update (in stable order).
        rows:          list of dicts, each containing key_cols + update_cols values.
        array_name:    the array these rows belong to.
        delete_missing: if True, delete DB rows whose key isn't in `rows`.
        extra_where:   extra SQL appended to the existing-key SELECT / DELETE
                       (e.g. " AND vendor='netapp'"). Must be safe/static.
        extra_params:  params for extra_where placeholders (if any).
        batch_size:    chunk size for executemany / delete batches.

    Returns:
        number of rows written (inserts + updates).
    """
    key_tuple = lambda r: tuple(r[k] for k in key_cols)

    # 1. existing keys for this array
    key_select = ", ".join(key_cols)
    cursor.execute(
        f"SELECT {key_select} FROM {table} WHERE array_name=?{extra_where}",
        (array_name, *extra_params),
    )
    existing = {tuple(row) for row in cursor.fetchall()}
    incoming = {key_tuple(r): r for r in rows}

    # 3. delete rows no longer present
    if delete_missing:
        stale = existing - set(incoming)
        if stale:
            key_pred = " AND ".join(f"{k}=?" for k in key_cols)
            del_sql = f"DELETE FROM {table} WHERE array_name=? AND {key_pred}"
            stale_list = list(stale)
            for i in range(0, len(stale_list), batch_size):
                chunk = stale_list[i:i + batch_size]
                cursor.executemany(del_sql, [(array_name, *k) for k in chunk])

    # 2. partition
    to_insert = []
    to_update = []
    for k, r in incoming.items():
        if k in existing:
            to_update.append(r)
        else:
            to_insert.append(r)

    written = 0

    # 4. bulk INSERT (array_name + key_cols + update_cols)
    if to_insert:
        insert_cols = ("array_name", *key_cols, *update_cols)
        placeholders = ",".join("?" for _ in insert_cols)
        ins_sql = f"INSERT INTO {table} ({','.join(insert_cols)}) VALUES ({placeholders})"
        params = [
            (array_name, *[r[k] for k in key_cols], *[r[c] for c in update_cols])
            for r in to_insert
        ]
        for i in range(0, len(params), batch_size):
            cursor.executemany(ins_sql, params[i:i + batch_size])
        written += len(params)

    # 5. bulk UPDATE (set update_cols + last_updated, key on array_name + key_cols)
    if to_update:
        set_clause = ", ".join(f"{c}=?" for c in update_cols) + ", last_updated=GETDATE()"
        key_pred = " AND ".join(f"{k}=?" for k in key_cols)
        upd_sql = f"UPDATE {table} SET {set_clause} WHERE array_name=? AND {key_pred}"
        params = [
            (*[r[c] for c in update_cols], array_name, *[r[k] for k in key_cols])
            for r in to_update
        ]
        for i in range(0, len(params), batch_size):
            cursor.executemany(upd_sql, params[i:i + batch_size])
        written += len(params)

    return written


def snapshot_volume_history(cursor, array_name: str) -> int:
    """
    Append a timestamped point-in-time snapshot of an array's volumes into
    volumes_history, copied straight from volumes_cache.

    Call this AFTER the volumes_cache upsert (within the same cursor /
    transaction) so the history row reflects exactly what was just persisted.

    One set-based INSERT...SELECT — no per-volume round trips. The collected_at
    column defaults to GETDATE() so every volume in this batch shares the same
    timestamp, which keeps per-collection grouping clean for trend queries.

    Writes one row per volume PER COLLECTION (every 30 min), not per day.

    This granularity is deliberate and load-bearing: the intra-day signal is the
    input for the planned volume anomaly detection (alerting when a volume's
    growth deviates from its own baseline). Daily samples cannot support that —
    they would show only the shape, never the deviation.

    An earlier revision throttled this to one snapshot per array per day, on the
    reasoning that the two current readers (/analytics/volume-growth and
    /top-volume-growers) only consume daily granularity. That reasoning surveyed
    what exists today rather than what the data is FOR, and would have quietly
    destroyed the feature before it was built. Do not re-add that guard without
    checking who consumes volumes_history first.

    The cost is real and must be paid on the retention side instead: ~1.9M
    rows/day at current fleet size (see cleanup_old_history and
    volume_history_retention_days), NOT by throwing away resolution.

    Returns the number of history rows written (== current volume count).
    """
    cursor.execute(
        f"""
        INSERT INTO {SCHEMA}.volumes_history
            (array_name, vendor, volume_name, size, used,
             data_reduction, total_reduction, snapshots, collected_at)
        SELECT
            array_name, vendor, volume_name, size, used,
            data_reduction, total_reduction, snapshots, GETDATE()
        FROM {SCHEMA}.volumes_cache
        WHERE array_name = ?
        """,
        (array_name,),
    )
    try:
        return cursor.rowcount if cursor.rowcount is not None else 0
    except Exception:
        return 0


def row_to_dict(cursor: pyodbc.Cursor, row) -> Optional[dict]:


    if row is None:
        return None
    cols = [c[0] for c in cursor.description]
    return dict(zip(cols, row))


def rows_to_dicts(cursor: pyodbc.Cursor, rows) -> list[dict]:
    if not rows:
        return []
    cols = [c[0] for c in cursor.description]
    return [dict(zip(cols, row)) for row in rows]


def test_connection() -> bool:
    """Health check — returns True if DB is reachable."""
    try:
        with get_db_cursor() as cursor:
            cursor.execute("SELECT 1")
        return True
    except Exception as e:
        logger.error(f"DB health check failed: {e}")
        return False


# ---------------------------------------------------------------------------
# Schema initialization — idempotent (IF NOT EXISTS on every object)
# Safe to call on every startup; creates tables only if they don't exist.
# ---------------------------------------------------------------------------

def init_database() -> None:
    """
    Create the USM schema and all tables if they don't already exist.
    Called once at application startup via the FastAPI lifespan handler.
    Mirrors the exact schema from v1 collectors/common/db.py.
    """
    logger.info(f"Initializing database schema [{SCHEMA}]...")

    if is_postgres():
        _init_postgres()
        init_volume_notes()
        _migrate_arrays_txt_to_db()
        return

    with get_db_cursor() as cursor:

        # Schema
        cursor.execute(f"""
            IF NOT EXISTS (SELECT * FROM sys.schemas WHERE name = '{SCHEMA}')
                EXEC('CREATE SCHEMA [{SCHEMA}]')
        """)

        # ------------------------------------------------------------------
        # messages — alert history + notification tracking
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='messages' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.messages (
                id                INT IDENTITY(1,1) PRIMARY KEY,
                array_name        NVARCHAR(255) NOT NULL,
                vendor            NVARCHAR(50)  NOT NULL DEFAULT 'pure',
                message_id        INT           NOT NULL,
                event             NVARCHAR(500),
                severity          NVARCHAR(50),
                component_type    NVARCHAR(100),
                component_name    NVARCHAR(255),
                opened            NVARCHAR(50),
                closed            NVARCHAR(50),
                expected          NVARCHAR(500),
                actual            NVARCHAR(500),
                collected_at      NVARCHAR(50),
                alerted           NVARCHAR(50),
                teams_notified    DATETIME2,
                snow_ticket       NVARCHAR(100),
                datadog_notified  DATETIME2,
                datadog_event_id  NVARCHAR(120),
                datadog_event_url NVARCHAR(300),
                datadog_resolved  DATETIME2,
                occurrence_count  INT NOT NULL DEFAULT 1,
                first_seen        DATETIME2 DEFAULT GETDATE(),
                last_seen         DATETIME2 DEFAULT GETDATE(),
                suppressed        BIT DEFAULT 0,
                resolved          BIT DEFAULT 0,
                CONSTRAINT UK_messages UNIQUE (array_name, message_id)
            )
        """)

        # ------------------------------------------------------------------
        # metrics_current — latest snapshot per array (upserted every poll)
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='metrics_current' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.metrics_current (
                id                  INT IDENTITY(1,1) PRIMARY KEY,
                array_name          NVARCHAR(255) NOT NULL UNIQUE,
                vendor              NVARCHAR(50)  NOT NULL DEFAULT 'pure',
                purity_version      NVARCHAR(50),
                read_latency_us     INT,
                write_latency_us    INT,
                read_iops           INT,
                write_iops          INT,
                read_bandwidth      BIGINT,
                write_bandwidth     BIGINT,
                controller_load     FLOAT,
                queue_depth         FLOAT,
                capacity_total      BIGINT,
                capacity_used       BIGINT,
                capacity_used_pct   FLOAT,
                data_reduction      FLOAT,
                total_reduction     FLOAT,
                shared_space        BIGINT,
                snapshot_space      BIGINT,
                volume_space        BIGINT,
                array_status        NVARCHAR(50),
                controller_status   NVARCHAR(50),
                network_status      NVARCHAR(50),
                uptime_seconds      BIGINT,
                uptime_str          NVARCHAR(100),
                last_reboot         NVARCHAR(50),
                reboot_count        INT DEFAULT 0,
                collected_at        NVARCHAR(50)
            )
        """)

        # ------------------------------------------------------------------
        # metrics_history — time-series data for analytics
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='metrics_history' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.metrics_history (
                id                BIGINT IDENTITY(1,1) PRIMARY KEY,
                array_name        NVARCHAR(255) NOT NULL,
                vendor            NVARCHAR(50)  NOT NULL DEFAULT 'pure',
                collected_at      DATETIME2     NOT NULL DEFAULT GETDATE(),
                read_latency_us   FLOAT,
                write_latency_us  FLOAT,
                read_iops         FLOAT,
                write_iops        FLOAT,
                read_bandwidth    BIGINT,
                write_bandwidth   BIGINT,
                controller_load   FLOAT,
                queue_depth       FLOAT,
                capacity_total    BIGINT,
                capacity_used     BIGINT,
                capacity_used_pct FLOAT,
                data_reduction    FLOAT
            )
        """)

        # Migration: widen purity_version to hold ONTAP version strings
        cursor.execute(f"""
            ALTER TABLE {SCHEMA}.metrics_current ALTER COLUMN purity_version NVARCHAR(100)
        """)

        # Migration: add vendor column to metrics_current if missing
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.metrics_current')
                AND name = 'vendor'
            )
            ALTER TABLE {SCHEMA}.metrics_current ADD vendor NVARCHAR(50) NOT NULL DEFAULT 'pure'
        """)

        # Migration: add vendor column to metrics_history if missing
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.metrics_history')
                AND name = 'vendor'
            )
            ALTER TABLE {SCHEMA}.metrics_history ADD vendor NVARCHAR(50) NOT NULL DEFAULT 'pure'
        """)

        # Migration: add vendor column to messages if missing
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.messages')
                AND name = 'vendor'
            )
            ALTER TABLE {SCHEMA}.messages ADD vendor NVARCHAR(50) NOT NULL DEFAULT 'pure'
        """)

        # Migration: add datadog_notified column to messages if missing.
        # Timestamp set when an alert is pushed to Datadog (status=error/warn). It is
        # kept after the recovery; datadog_resolved records that (see below).
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.messages')
                AND name = 'datadog_notified'
            )
            ALTER TABLE {SCHEMA}.messages ADD datadog_notified DATETIME2 NULL
        """)

        # Migration: store the Datadog event uid returned by the POST so each alert
        # can be traced/linked back to its Datadog event.
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.messages')
                AND name = 'datadog_event_id'
            )
            ALTER TABLE {SCHEMA}.messages ADD datadog_event_id NVARCHAR(120) NULL
        """)
        # Migration: store the Datadog event deep-link (links.self) for one-click
        # trace-back from an alert to its Datadog event.
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.messages')
                AND name = 'datadog_event_url'
            )
            ALTER TABLE {SCHEMA}.messages ADD datadog_event_url NVARCHAR(300) NULL
        """)
        # Migration: when the Datadog recovery ('ok') event was sent. An alert still
        # needs its recovery pushed while datadog_notified is set and this is NULL,
        # so the send time survives the recovery (it used to be cleared).
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.messages')
                AND name = 'datadog_resolved'
            )
            ALTER TABLE {SCHEMA}.messages ADD datadog_resolved DATETIME2 NULL
        """)

        # Migration: controller load metrics (controller_load = CPU/busy %, e.g.
        # NetApp node CPU; queue_depth = load/pressure, e.g. Pure) on both metrics
        # tables. Nullable — vendors that don't expose them just store NULL.
        # controller_load/queue_depth + the metric-expansion set (NIC util, latency
        # breakdown, port errors, hw temp) as FLOAT; total_provisioned as BIGINT.
        _float_cols = ("controller_load", "queue_depth", "nic_util_pct",
                       "san_latency_us", "queue_latency_us", "nic_errors_per_sec", "hw_temp_c")
        for _tbl in ("metrics_current", "metrics_history"):
            for _col in _float_cols:
                cursor.execute(f"""
                    IF OBJECT_ID('{SCHEMA}.{_tbl}') IS NOT NULL
                       AND NOT EXISTS (SELECT * FROM sys.columns
                           WHERE object_id = OBJECT_ID('{SCHEMA}.{_tbl}') AND name = '{_col}')
                    ALTER TABLE {SCHEMA}.{_tbl} ADD {_col} FLOAT NULL
                """)
            cursor.execute(f"""
                IF OBJECT_ID('{SCHEMA}.{_tbl}') IS NOT NULL
                   AND NOT EXISTS (SELECT * FROM sys.columns
                       WHERE object_id = OBJECT_ID('{SCHEMA}.{_tbl}') AND name = 'total_provisioned')
                ALTER TABLE {SCHEMA}.{_tbl} ADD total_provisioned BIGINT NULL
            """)

        # Migration: unified hardware health — the collector's short reason for
        # array_status ("CTL2 Blocked; 1 drive Failed", "OK: controllers, drives").
        # Current-state only, so metrics_current (not history).
        cursor.execute(f"""
            IF NOT EXISTS (SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.metrics_current') AND name = 'health_detail')
            ALTER TABLE {SCHEMA}.metrics_current ADD health_detail NVARCHAR(500) NULL
        """)
        # health_state + health_checked_at: the canonical state and WHEN it was
        # checked, on the DB clock (SYSUTCDATETIME). Written only by the current
        # collector, so freshness is timezone-proof and unaffected by older
        # collector versions that still overwrite array_status / collected_at.
        cursor.execute(f"""
            IF NOT EXISTS (SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.metrics_current') AND name = 'health_state')
            ALTER TABLE {SCHEMA}.metrics_current ADD health_state NVARCHAR(20) NULL
        """)
        cursor.execute(f"""
            IF NOT EXISTS (SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.metrics_current') AND name = 'health_checked_at')
            ALTER TABLE {SCHEMA}.metrics_current ADD health_checked_at DATETIME2 NULL
        """)

        # Hardware inventory — one JSON document per array (enclosures → drive
        # bays, ports, controllers, PSUs, fans … each with health) for the array
        # wireframe. Current-state only; replaced every metrics cycle.
        cursor.execute(f"""
            IF OBJECT_ID('{SCHEMA}.hardware_inventory') IS NULL
            CREATE TABLE {SCHEMA}.hardware_inventory (
                array_name    NVARCHAR(255) NOT NULL PRIMARY KEY,
                vendor        NVARCHAR(50)  NULL,
                inventory     NVARCHAR(MAX) NOT NULL,
                collected_at  NVARCHAR(50)  NULL
            )
        """)

        # Migration: recurrence tracking on messages.
        #   occurrence_count — bumped when a same-identity alert clears then
        #     reappears (a genuine recurrence). Defaults to 1 for existing rows.
        #   first_seen / last_seen — platform observation window (distinct from
        #     `opened`, which is the ARRAY-reported time, and `collected_at`, the
        #     crawl that saw it). Backfilled to now for existing rows.
        cursor.execute(f"""
            IF NOT EXISTS (SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.messages') AND name = 'occurrence_count')
            ALTER TABLE {SCHEMA}.messages ADD occurrence_count INT NOT NULL
                CONSTRAINT DF_messages_occ DEFAULT 1
        """)
        cursor.execute(f"""
            IF NOT EXISTS (SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.messages') AND name = 'first_seen')
            ALTER TABLE {SCHEMA}.messages ADD first_seen DATETIME2
                CONSTRAINT DF_messages_first DEFAULT GETDATE()
        """)
        cursor.execute(f"""
            IF NOT EXISTS (SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.messages') AND name = 'last_seen')
            ALTER TABLE {SCHEMA}.messages ADD last_seen DATETIME2
                CONSTRAINT DF_messages_last DEFAULT GETDATE()
        """)

        # Migration: add vendor column to volumes_cache if missing.
        # These cache tables are CREATEd later in init_database, so on a FRESH DB
        # OBJECT_ID(...) is NULL and the column check ("no column") would pass and
        # run the ALTER against a non-existent table — crash-looping startup and
        # taking all collectors down. Guard on the table existing first.
        cursor.execute(f"""
            IF OBJECT_ID('{SCHEMA}.volumes_cache') IS NOT NULL
               AND NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.volumes_cache')
                AND name = 'vendor'
            )
            ALTER TABLE {SCHEMA}.volumes_cache ADD vendor NVARCHAR(50) NOT NULL DEFAULT 'pure'
        """)

        # Migration: add vendor column to hosts_cache if missing (same fresh-DB guard).
        cursor.execute(f"""
            IF OBJECT_ID('{SCHEMA}.hosts_cache') IS NOT NULL
               AND NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.hosts_cache')
                AND name = 'vendor'
            )
            ALTER TABLE {SCHEMA}.hosts_cache ADD vendor NVARCHAR(50) NOT NULL DEFAULT 'pure'
        """)

        # ------------------------------------------------------------------
        # daily_stats — aggregated daily summary across all arrays
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='daily_stats' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.daily_stats (
                id                   INT IDENTITY(1,1) PRIMARY KEY,
                stat_date            DATE    NOT NULL UNIQUE,
                total_arrays         INT,
                total_volumes        INT,
                total_hosts          INT,
                total_capacity_tb    FLOAT,
                total_used_tb        FLOAT,
                avg_utilization_pct  FLOAT,
                avg_data_reduction   FLOAT,
                critical_alerts      INT,
                warning_alerts       INT,
                info_alerts          INT,
                resolved_alerts      INT,
                avg_read_latency_us  FLOAT,
                avg_write_latency_us FLOAT,
                avg_total_iops       FLOAT,
                collected_at         DATETIME2 DEFAULT GETDATE()
            )
        """)

        # ------------------------------------------------------------------
        # volumes_cache — volume inventory (refreshed every ~15 min)
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='volumes_cache' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.volumes_cache (
                id                 INT IDENTITY(1,1) PRIMARY KEY,
                array_name         NVARCHAR(255) NOT NULL,
                vendor             NVARCHAR(50)  NOT NULL DEFAULT 'pure',
                volume_name        NVARCHAR(255) NOT NULL,
                size               BIGINT  DEFAULT 0,
                used               BIGINT  DEFAULT 0,
                data_reduction     FLOAT   DEFAULT 1.0,
                total_reduction    FLOAT   DEFAULT 1.0,
                thin_provisioning  FLOAT   DEFAULT 0,
                snapshots          INT     DEFAULT 0,
                created            NVARCHAR(50),
                serial             NVARCHAR(100),
                hosts              NVARCHAR(MAX),
                host_groups        NVARCHAR(MAX),
                protection_groups  NVARCHAR(MAX),
                notes              NVARCHAR(MAX),
                last_updated       DATETIME2 DEFAULT GETDATE(),
                CONSTRAINT UK_volumes UNIQUE (array_name, volume_name)
            )
        """)

        # ------------------------------------------------------------------
        # volumes_history — per-volume time-series (append-only)
        # One row per volume per collection. Powers volume growth/decline
        # analytics (mirrors metrics_history but at volume granularity).
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='volumes_history' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.volumes_history (
                id                 BIGINT IDENTITY(1,1) PRIMARY KEY,
                array_name         NVARCHAR(255) NOT NULL,
                vendor             NVARCHAR(50)  NOT NULL DEFAULT 'pure',
                volume_name        NVARCHAR(255) NOT NULL,
                collected_at       DATETIME2     NOT NULL DEFAULT GETDATE(),
                size               BIGINT  DEFAULT 0,
                used               BIGINT  DEFAULT 0,
                data_reduction     FLOAT   DEFAULT 1.0,
                total_reduction    FLOAT   DEFAULT 1.0,
                -- BIGINT, not INT: `snapshots` is snapshot space in BYTES (not a
                -- count — that's snap_count), so it routinely exceeds 2^31. It must
                -- match volumes_cache.snapshots, which snapshot_volume_history()
                -- copies from via INSERT...SELECT. See the migration below.
                snapshots          BIGINT  DEFAULT 0
            )
        """)

        # Migration: widen volumes_history.snapshots INT -> BIGINT.
        #
        # This column shipped as INT in f1cfbcb while volumes_cache.snapshots is
        # BIGINT. snapshot_volume_history() does
        #     INSERT INTO volumes_history (... snapshots ...)
        #     SELECT ... snapshots ... FROM volumes_cache
        # so any volume with >2GiB of snapshot space made SQL Server fail the
        # server-side conversion with:
        #     22003 Arithmetic overflow error converting expression to data type int
        # That aborted the whole transaction — including the volumes_cache upsert
        # that ran just before it in the same cursor — so the array's ENTIRE volume
        # inventory silently failed to save.
        #
        # Only Pure was affected: it is the sole vendor reporting non-zero
        # snapshots (max ~1.45e12 across 311 volumes); every other vendor reports 0
        # and so never crossed the INT boundary. It ran ~912x/day from 2026-06-19
        # (the day volumes_history shipped) until 2026-07-15.
        #
        # GUARDED, unlike the unconditional purity_version ALTER above — that one is
        # only safe because metrics_current holds ~90 rows. volumes_history is
        # 41.8M rows / 5.5 GB and grows ~1.9M rows/day, and int->bigint is a
        # SIZE-OF-DATA operation: SQL Server rewrites every row and holds a
        # schema-modification lock for the duration. Running that unconditionally on
        # every container start would block startup for minutes, every time.
        #
        # The IF EXISTS check makes it fire exactly once, then cost nothing.
        # system_type_id 56 = int; 127 = bigint.
        #
        # The DROP/re-ADD of the DEFAULT is REQUIRED, not tidiness. `snapshots INT
        # DEFAULT 0` created an auto-named default constraint, and SQL Server
        # refuses to alter a column a default depends on:
        #     5074: The object 'DF__volumes_h__snaps__599D9929' is dependent on
        #           column 'snapshots'
        # The generated name differs per database, so it must be looked up, never
        # hardcoded. The default is re-added under a deterministic name.
        #
        # Wrapped in try/except because init_database() is called UNGUARDED from
        # main.py's lifespan: any exception here does not just skip a migration, it
        # aborts application startup and the container crash-loops — taking every
        # collector down with it. A migration that cannot complete must degrade to
        # a loud log line, not an outage. (The bare ALTER, without the default
        # handling above, did exactly this in testing.)
        try:
            cursor.execute(f"""
                IF EXISTS (
                    SELECT 1 FROM sys.columns
                    WHERE object_id = OBJECT_ID('{SCHEMA}.volumes_history')
                      AND name = 'snapshots'
                      AND system_type_id = 56
                )
                BEGIN
                    DECLARE @df sysname;
                    SELECT @df = dc.name
                    FROM sys.default_constraints dc
                    JOIN sys.columns c
                      ON dc.parent_object_id = c.object_id
                     AND dc.parent_column_id = c.column_id
                    WHERE dc.parent_object_id = OBJECT_ID('{SCHEMA}.volumes_history')
                      AND c.name = 'snapshots';

                    IF @df IS NOT NULL
                        EXEC('ALTER TABLE {SCHEMA}.volumes_history DROP CONSTRAINT [' + @df + ']');

                    ALTER TABLE {SCHEMA}.volumes_history ALTER COLUMN snapshots BIGINT;

                    ALTER TABLE {SCHEMA}.volumes_history
                        ADD CONSTRAINT DF_volumes_history_snapshots DEFAULT 0 FOR snapshots;
                END
            """)
        except Exception as e:
            logger.error(
                "volumes_history.snapshots INT->BIGINT migration failed: %s. "
                "Pure volume saves will keep failing with 22003 arithmetic overflow "
                "until this is applied by hand. Startup continues deliberately — a "
                "failed migration must not crash the app.", e
            )

        # ------------------------------------------------------------------
        # hosts_cache — host inventory
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='hosts_cache' AND schema_id = SCHEMA_ID('{SCHEMA}')

            )
            CREATE TABLE {SCHEMA}.hosts_cache (
                id           INT IDENTITY(1,1) PRIMARY KEY,
                array_name   NVARCHAR(255) NOT NULL,
                vendor       NVARCHAR(50)  NOT NULL DEFAULT 'pure',
                host_name    NVARCHAR(255) NOT NULL,
                iqn          NVARCHAR(500),
                wwn          NVARCHAR(500),
                nqn          NVARCHAR(500),
                host_group   NVARCHAR(255),
                volumes      NVARCHAR(MAX),
                last_updated DATETIME2 DEFAULT GETDATE(),
                CONSTRAINT UK_hosts UNIQUE (array_name, host_name)
            )
        """)

        # ------------------------------------------------------------------
        # host_groups_cache — host group inventory
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='host_groups_cache' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.host_groups_cache (
                id           INT IDENTITY(1,1) PRIMARY KEY,
                array_name   NVARCHAR(255) NOT NULL,
                vendor       NVARCHAR(50)  NOT NULL DEFAULT 'pure',
                hgroup_name  NVARCHAR(255) NOT NULL,
                hosts        NVARCHAR(MAX),
                volumes      NVARCHAR(MAX),
                last_updated DATETIME2 DEFAULT GETDATE(),
                CONSTRAINT UK_hgroups UNIQUE (array_name, hgroup_name)
            )
        """)

        # ------------------------------------------------------------------
        # protection_groups_cache — replication / protection group inventory
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='protection_groups_cache' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.protection_groups_cache (
                id                  INT IDENTITY(1,1) PRIMARY KEY,
                array_name          NVARCHAR(255) NOT NULL,
                vendor              NVARCHAR(50)  NOT NULL DEFAULT 'pure',
                pgroup_name         NVARCHAR(255) NOT NULL,
                volumes             NVARCHAR(MAX),
                hosts               NVARCHAR(MAX),
                host_groups         NVARCHAR(MAX),
                targets             NVARCHAR(MAX),
                replication_enabled BIT DEFAULT 0,
                last_updated        DATETIME2 DEFAULT GETDATE(),
                CONSTRAINT UK_pgroups UNIQUE (array_name, pgroup_name)
            )
        """)

        # ------------------------------------------------------------------
        # managed_arrays — array inventory managed via Settings UI
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='managed_arrays' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.managed_arrays (
                id             INT IDENTITY(1,1) PRIMARY KEY,
                array_name     NVARCHAR(255) NOT NULL UNIQUE,
                vendor         NVARCHAR(50)  NOT NULL DEFAULT 'pure',
                group_label    NVARCHAR(100),
                enabled        BIT DEFAULT 1,
                created_at     DATETIME2 DEFAULT GETDATE(),
                updated_at     DATETIME2 DEFAULT GETDATE()
            )
        """)

        # Migration: add cred_key column if missing (added for NetApp support)
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.columns
                WHERE object_id = OBJECT_ID('{SCHEMA}.managed_arrays')
                AND name = 'cred_key'
            )
            ALTER TABLE {SCHEMA}.managed_arrays ADD cred_key NVARCHAR(255) NULL
        """)

        # Migration: add DimStorageFinance inventory columns to managed_arrays
        _dim_columns = [
            ("array_fqdn",       "NVARCHAR(255)"),
            ("array_serial",     "NVARCHAR(150)"),
            ("model",            "NVARCHAR(150)"),
            ("site",             "NVARCHAR(50)"),
            ("technology",       "NVARCHAR(50)"),
            ("category",         "NVARCHAR(50)"),
            ("usage_label",      "NVARCHAR(100)"),
            ("disposition",      "NVARCHAR(50)"),
            ("oem",              "NVARCHAR(100)"),
            ("support_provider", "NVARCHAR(100)"),
            ("install_date",     "DATE"),
            ("eosl_date",        "DATE"),
            ("maint_end_date",   "DATE"),
            ("mgmt_ip",          "NVARCHAR(50)"),
            ("collector_zone",   "NVARCHAR(20)"),   # COLLECTOR_ZONE routing; NULL = home zone
            ("dim_sync_at",      "DATETIME2"),
            ("monitoring_status","NVARCHAR(50) DEFAULT 'unknown'"),
            ("phase_out",        "BIT DEFAULT 0"),      # manual end-of-life: totals count used only
        ]
        for col_name, col_type in _dim_columns:
            cursor.execute(f"""
                IF NOT EXISTS (
                    SELECT * FROM sys.columns
                    WHERE object_id = OBJECT_ID('{SCHEMA}.managed_arrays')
                    AND name = '{col_name}'
                )
                ALTER TABLE {SCHEMA}.managed_arrays ADD {col_name} {col_type} NULL
            """)

        # ------------------------------------------------------------------
        # app_settings — key/value store for runtime config (webhook URLs, etc.)
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='app_settings' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.app_settings (
                setting_key    NVARCHAR(255) NOT NULL PRIMARY KEY,
                setting_value  NVARCHAR(MAX),
                updated_at     DATETIME2 DEFAULT GETDATE()
            )
        """)

        # ------------------------------------------------------------------
        # usm_dictionary — semantic layer for the Text-to-SQL chatbot (additive;
        # pure metadata ABOUT the schema, never touches the described tables).
        # Seeded from app/services/dictionary.py. See docs/chatbot-performance.md.
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='usm_dictionary' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.usm_dictionary (
                id              INT IDENTITY(1,1) PRIMARY KEY,
                entry_type      NVARCHAR(20)  NOT NULL,   -- 'table' | 'column'
                table_name      NVARCHAR(128) NOT NULL,
                column_name     NVARCHAR(128) NULL,       -- NULL for table-level entries
                description     NVARCHAR(MAX) NOT NULL,
                unit            NVARCHAR(50)  NULL,
                synonyms        NVARCHAR(MAX) NULL,        -- comma-separated
                example_values  NVARCHAR(MAX) NULL,
                source_version  NVARCHAR(40)  NOT NULL,
                updated_at      DATETIME2 DEFAULT GETDATE(),
                CONSTRAINT UQ_usm_dictionary UNIQUE (table_name, column_name)
            )
        """)

        # ------------------------------------------------------------------
        # chat_log + chat_intent_examples — Storage AI feedback loop (additive).
        # chat_log: one row per answered question with how it was routed and
        # the user's 👍/👎. chat_intent_examples: phrasings learned from that
        # feedback, merged into the intent router's built-in examples
        # (app/services/chat_feedback.py).
        # ------------------------------------------------------------------
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='chat_log' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.chat_log (
                id            BIGINT IDENTITY(1,1) PRIMARY KEY,
                asked_at      DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                question      NVARCHAR(1000) NOT NULL,
                route         NVARCHAR(50)  NULL,   -- intent name | sql | forecast
                route_how     NVARCHAR(30)  NULL,   -- embedding | llm-verify | ...
                route_score   FLOAT         NULL,
                sql_text      NVARCHAR(MAX) NULL,
                answer        NVARCHAR(4000) NULL,
                row_count     INT           NULL,
                duration_ms   INT           NULL,
                error         NVARCHAR(1000) NULL,
                rating        SMALLINT      NULL,   -- 1 = 👍, -1 = 👎
                rated_at      DATETIME2     NULL,
                wanted_intent NVARCHAR(50)  NULL,   -- user's pick after 👎 ('none' = no fit)
                comment       NVARCHAR(1000) NULL
            )
        """)
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='chat_intent_examples' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.chat_intent_examples (
                id           INT IDENTITY(1,1) PRIMARY KEY,
                question     NVARCHAR(1000) NOT NULL,
                intent       NVARCHAR(50)  NOT NULL,
                polarity     SMALLINT      NOT NULL,  -- 1 = route here, -1 = never route here
                source       NVARCHAR(30)  NOT NULL,  -- thumbs_up | thumbs_down | user_pick | admin
                chat_log_id  BIGINT        NULL,
                active       BIT           NOT NULL DEFAULT 1,
                created_at   DATETIME2     NOT NULL DEFAULT SYSUTCDATETIME()
            )
        """)

        # ------------------------------------------------------------------
        # Indexes — only created if missing
        # ------------------------------------------------------------------
        indexes = [
            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_messages_array') "
            f"  CREATE INDEX IX_messages_array ON {SCHEMA}.messages(array_name)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_messages_severity') "
            f"  CREATE INDEX IX_messages_severity ON {SCHEMA}.messages(severity, resolved)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_history_array') "
            f"  CREATE INDEX IX_history_array ON {SCHEMA}.metrics_history(array_name)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_history_time') "
            f"  CREATE INDEX IX_history_time ON {SCHEMA}.metrics_history(collected_at DESC)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_volumes_array') "
            f"  CREATE INDEX IX_volumes_array ON {SCHEMA}.volumes_cache(array_name)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_hosts_array') "
            f"  CREATE INDEX IX_hosts_array ON {SCHEMA}.hosts_cache(array_name)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_managed_arrays_vendor') "
            f"  CREATE INDEX IX_managed_arrays_vendor ON {SCHEMA}.managed_arrays(vendor, enabled)",

            # Performance indexes for large tables
            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_volumes_vendor') "
            f"  CREATE INDEX IX_volumes_vendor ON {SCHEMA}.volumes_cache(vendor)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_volumes_array_name') "
            f"  CREATE INDEX IX_volumes_array_name ON {SCHEMA}.volumes_cache(array_name, volume_name)",

            # volumes_history — supports per-array / per-volume trailing-window scans
            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_volhist_array_time') "
            f"  CREATE INDEX IX_volhist_array_time ON {SCHEMA}.volumes_history(array_name, collected_at DESC)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_volhist_vol') "
            f"  CREATE INDEX IX_volhist_vol ON {SCHEMA}.volumes_history(array_name, volume_name, collected_at DESC)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_volhist_time') "
            f"  CREATE INDEX IX_volhist_time ON {SCHEMA}.volumes_history(collected_at DESC)",


            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_hosts_vendor') "
            f"  CREATE INDEX IX_hosts_vendor ON {SCHEMA}.hosts_cache(vendor)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_hosts_name') "
            f"  CREATE INDEX IX_hosts_name ON {SCHEMA}.hosts_cache(host_name)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_metrics_current_array') "
            f"  CREATE INDEX IX_metrics_current_array ON {SCHEMA}.metrics_current(array_name)",

            f"IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_messages_resolved') "
            f"  CREATE INDEX IX_messages_resolved ON {SCHEMA}.messages(resolved, array_name)",
        ]
        for idx_sql in indexes:
            try:
                cursor.execute(idx_sql)
            except Exception as e:
                logger.warning(f"Index creation skipped: {e}")

    logger.info("Database schema initialization complete.")

    init_volume_notes()

    # Seed managed_arrays from arrays.txt if table is empty (uses its own connection)
    _migrate_arrays_txt_to_db()


def _pg_statements(filename: str) -> list:
    """Statements from a generated Postgres DDL file, with the schemas filled in."""
    import os
    import re
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)
    text = open(path, encoding="utf-8").read()
    from app.db.pg_compat import physical_schema
    text = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("--"))
    text = (text.replace("{schema}", f'"{physical_schema()}"')
                .replace("{prefix}", settings.pg_table_prefix)
                .replace("{source_schema}", f'"{settings.pg_source_schema}"'))
    return [s.strip() for s in re.split(r";\s*\n", text) if s.strip()]


# Text sort order. SQL Server's collation (SQL_Latin1_General_CP1_CI_AS, word sort on
# nvarchar) ignores hyphens; Postgres' default ignores ALL punctuation, which reorders
# paged lists (".mgmtdata" vs "admin"). ICU root with '-' made ignorable is the closest
# match (scripts/pg_collation_check.py). Deterministic, so LIKE and = still work.
ORBITS_COLLATION_RULES = "&[last tertiary ignorable] = '-' = ''''"


def _init_postgres() -> None:
    """Postgres schema: generated from the live SQL Server catalog
    (scripts/gen_postgres_schema.py) plus ORBITS' own CMS bridge views
    (scripts/gen_postgres_cms_views.py). Idempotent; runs on every startup.

    Objects go to PG_TABLE_SCHEMA (default: DB_SCHEMA) with PG_TABLE_PREFIX on every
    name, e.g. the interim layout stormart."orbits_dev__metrics_current"."""
    from app.db.pg_compat import physical_name, physical_schema
    schema, collation = physical_schema(), physical_name("orbits_sqlserver")
    with get_db_cursor() as cursor:
        cursor.execute_native("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,))
        if not cursor.fetchone():
            # Normally the DBA creates it (only the database owner can).
            cursor.execute_native(f'CREATE SCHEMA "{schema}"')
        cursor.execute_native(
            "SELECT 1 FROM pg_collation c JOIN pg_namespace n ON n.oid = c.collnamespace "
            "WHERE n.nspname = %s AND c.collname = %s", (schema, collation))
        if not cursor.fetchone():
            rules = ORBITS_COLLATION_RULES.replace("'", "''")
            cursor.execute_native(f'CREATE COLLATION "{schema}"."{collation}" '
                                  f"(provider = icu, locale = 'und', rules = '{rules}')")
        for stmt in _pg_statements("postgres_schema.sql"):
            cursor.execute_native(stmt)
        # Columns added after the schema file was generated (no-op once it includes them).
        managed = f'"{schema}"."{physical_name("managed_arrays")}"'
        cursor.execute_native(f'ALTER TABLE {managed} ADD COLUMN IF NOT EXISTS "collector_zone" '
                              f'varchar(20) COLLATE "{schema}"."{collation}"')
        # manual end-of-life flag (services/array_lifecycle): totals count used only
        cursor.execute_native(f'ALTER TABLE {managed} ADD COLUMN IF NOT EXISTS "phase_out" boolean DEFAULT false')
        messages = f'"{schema}"."{physical_name("messages")}"'
        cursor.execute_native(f'ALTER TABLE {messages} ADD COLUMN IF NOT EXISTS "datadog_resolved" timestamp')
    # Views over the shared CMS tables: optional (the chat explains without them),
    # and they need SELECT on the source schema, so a failure here isn't fatal.
    for stmt in _pg_statements("postgres_cms_views.sql"):
        try:
            with get_db_cursor() as cursor:
                cursor.execute_native(stmt)
        except Exception as e:
            logger.warning("CMS view skipped: %s", str(e).splitlines()[0][:160])
    logger.info("Postgres objects [%s.%s*] initialization complete.", schema, settings.pg_table_prefix)
    threading.Thread(target=ensure_pg_online_indexes, name="pg-online-indexes", daemon=True).start()


# Indexes added after go-live, on tables that are written continuously and are big
# (metrics_history ~7M rows): a plain CREATE INDEX at startup would block the
# collectors' writes for the whole build. These are built with CREATE INDEX
# CONCURRENTLY (no write lock) in a background thread after startup instead.
# (table, index suffix, columns); the name follows postgres_schema.sql's
# "<prefix><table>__<name>".
PG_ONLINE_INDEXES = (
    # alerts list: event_occurrences = SUM(occurrence_count) per (array, event)
    ("messages", "IX_messages_array_event", '("array_name", "event")'),
    # per-array history reads and top-growers' first/last sample per array
    ("metrics_history", "IX_history_array_time", '("array_name", "collected_at")'),
)


_index_ready: dict = {}  # (table, suffix) -> (ready, checked_at)


def pg_online_index_ready(table: str, suffix: str) -> bool:
    """Whether a PG_ONLINE_INDEXES index exists and is valid, for queries that are only
    fast with it (they keep their old form until then). Postgres only; a ready index
    is cached for good, a missing one re-checked every minute."""
    if not is_postgres():
        return False
    import time
    ready, at = _index_ready.get((table, suffix), (False, 0.0))
    if ready or time.monotonic() - at < 60:
        return ready
    from app.db.pg_compat import physical_name, physical_schema
    try:
        with get_db_cursor() as cursor:
            cursor.execute_native(
                "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relname = %s",
                (physical_schema(), f"{physical_name(table)}__{suffix}"))
            row = cursor.fetchone()
        ready = bool(row and row[0])
    except Exception:
        ready = False
    _index_ready[(table, suffix)] = (ready, time.monotonic())
    return ready


def ensure_pg_online_indexes() -> None:
    """Create PG_ONLINE_INDEXES that are missing (or rebuild one an interrupted
    CONCURRENTLY build left INVALID). Own autocommit connection (CONCURRENTLY can't
    run in a transaction), no statement timeout, and an advisory lock so only one
    process (API or collector) builds at a time. Best-effort: failures only log."""
    if not is_postgres():
        return
    import time
    import psycopg
    from app.db.pg_compat import _get_pool, physical_name, physical_schema
    schema = physical_schema()
    lock_key = f"orbits-online-indexes:{schema}:{settings.pg_table_prefix}"
    try:
        kwargs = dict(_get_pool().kwargs)
        kwargs["autocommit"] = True
        kwargs["application_name"] = f"orbits-{settings.db_schema}-indexes"
        with psycopg.connect(**kwargs) as conn:
            if not conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (lock_key,)).fetchone()[0]:
                logger.info("Online indexes: another process is building them; skipped")
                return
            conn.execute("SET statement_timeout = 0")
            for table, suffix, cols in PG_ONLINE_INDEXES:
                tbl, idx = physical_name(table), f"{physical_name(table)}__{suffix}"
                row = conn.execute(
                    "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relname = %s",
                    (schema, idx)).fetchone()
                if row and row[0]:
                    continue
                if row:  # INVALID leftover of an interrupted build
                    conn.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{schema}"."{idx}"')
                t0 = time.monotonic()
                logger.info("Online index %s: building (CONCURRENTLY)...", idx)
                conn.execute(f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{idx}" ON "{schema}"."{tbl}" {cols}')
                logger.info("Online index %s: built in %.0fs", idx, time.monotonic() - t0)
    except Exception as e:
        logger.warning("Online index build failed (non-fatal; retried next startup): %s",
                       str(e).splitlines()[0][:200])


def _migrate_arrays_txt_to_db() -> None:
    """One-time import: if managed_arrays is empty AND arrays.txt exists, seed from file."""
    import os
    path = settings.arrays_config_file
    if not os.path.exists(path):
        return

    with get_db_cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM {SCHEMA}.managed_arrays")
        count = cur.fetchone()[0]
        if count > 0:
            return  # already populated

        inserted = 0
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                name = parts[0]
                vendor = parts[1] if len(parts) > 1 else "pure"
                group = parts[2] if len(parts) > 2 else None
                cur.execute(
                    f"INSERT INTO {SCHEMA}.managed_arrays (array_name, vendor, group_label) VALUES (?, ?, ?)",
                    (name, vendor, group),
                )
                inserted += 1

        if inserted:
            logger.info(f"Migrated {inserted} arrays from arrays.txt into managed_arrays table")


# ---------------------------------------------------------------------------
# volume_notes — user notes on volumes, kept OUT of volumes_cache
# ---------------------------------------------------------------------------
# The Dell, Hitachi, HPE and Oracle volume collectors replace an array's
# volumes_cache rows (DELETE + INSERT) every 30 minutes, which erased
# volumes_cache.notes each cycle. Notes live in their own table, keyed by
# (array_name, volume_name), and the volumes API reads/writes only this table.
# Idempotent: creates the table if missing and copies any notes still in
# volumes_cache that aren't in volume_notes yet. Non-fatal.

def init_volume_notes() -> None:
    try:
        if is_postgres():
            _init_volume_notes_postgres()
        else:
            _init_volume_notes_sqlserver()
    except Exception as e:
        logger.warning(f"volume_notes init skipped (non-fatal): {e}")


_VOLUME_NOTES_COPY = """
    INSERT INTO {notes} (array_name, volume_name, note, updated_at)
    SELECT vc.array_name, vc.volume_name, MAX(vc.notes), {now}
    FROM {cache} vc
    WHERE vc.notes IS NOT NULL AND vc.notes <> ''
      AND NOT EXISTS (SELECT 1 FROM {notes} n
                      WHERE n.array_name = vc.array_name AND n.volume_name = vc.volume_name)
    GROUP BY vc.array_name, vc.volume_name
"""


def _init_volume_notes_sqlserver() -> None:
    with get_db_cursor() as cursor:
        cursor.execute(f"""
            IF NOT EXISTS (
                SELECT * FROM sys.tables
                WHERE name='volume_notes' AND schema_id = SCHEMA_ID('{SCHEMA}')
            )
            CREATE TABLE {SCHEMA}.volume_notes (
                id           INT IDENTITY(1,1) PRIMARY KEY,
                array_name   NVARCHAR(255) NOT NULL,
                volume_name  NVARCHAR(255) NOT NULL,
                note         NVARCHAR(MAX),
                updated_at   DATETIME2 DEFAULT GETDATE(),
                CONSTRAINT UK_volume_notes UNIQUE (array_name, volume_name)
            )
        """)
        cursor.execute(_VOLUME_NOTES_COPY.format(
            notes=f"{SCHEMA}.volume_notes", cache=f"{SCHEMA}.volumes_cache", now="GETDATE()"))
        if cursor.rowcount and cursor.rowcount > 0:
            logger.info(f"volume_notes: copied {cursor.rowcount} notes from volumes_cache")


def _init_volume_notes_postgres() -> None:
    from app.db.pg_compat import physical_name, physical_schema
    schema = physical_schema()
    notes = f'"{schema}"."{physical_name("volume_notes")}"'
    cache = f'"{schema}"."{physical_name("volumes_cache")}"'
    coll = f'"{schema}"."{physical_name("orbits_sqlserver")}"'
    uk = physical_name("volume_notes__UK_volume_notes")
    with get_db_cursor() as cursor:
        cursor.execute_native(f"""
            CREATE TABLE IF NOT EXISTS {notes} (
                "id" integer GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                "array_name" varchar(255) COLLATE {coll} NOT NULL,
                "volume_name" varchar(255) COLLATE {coll} NOT NULL,
                "note" text COLLATE {coll},
                "updated_at" timestamp DEFAULT (now() AT TIME ZONE 'utc'),
                CONSTRAINT "{uk}" UNIQUE ("array_name", "volume_name")
            )
        """)
        cursor.execute_native(_VOLUME_NOTES_COPY.format(
            notes=notes, cache=cache, now="(now() AT TIME ZONE 'utc')"))
        if cursor.rowcount and cursor.rowcount > 0:
            logger.info(f"volume_notes: copied {cursor.rowcount} notes from volumes_cache")
