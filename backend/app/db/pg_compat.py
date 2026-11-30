"""
Postgres compatibility layer for the SQL Server -> AWS Postgres move
(docs/postgres-migration.md).

Until SQL Server is retired, the app's SQL stays written in T-SQL. With
DB_ENGINE=postgres, app.db.session.get_connection() returns a PgConnection whose
cursors behave like pyodbc cursors, and each distinct statement is translated
once (sqlglot, cached) before it runs:

  - T-SQL -> Postgres dialect (TOP -> LIMIT, ISNULL -> COALESCE, DATEADD,
    WITH (NOLOCK) dropped, ? -> %s, ...), every identifier quoted with its case kept
  - GETDATE() / SYSUTCDATETIME() / GETUTCDATE() -> now() AT TIME ZONE 'utc'.
    Postgres stores naive UTC everywhere (the SQL Server mixed MST and UTC writers).
  - FLOAT -> DOUBLE PRECISION (sqlglot would pick REAL and lose precision)
  - OUTPUT INSERTED.x -> RETURNING x
  - 'text' + x -> 'text' || x (only when one side is a string literal; use CONCAT()
    in code for column + column)
  - the five SQL Server BIT columns are BOOLEAN here: `col = 1` -> `col = TRUE`,
    and a parameter compared/assigned to one is cast int -> boolean
  - dbo.X -> <PG_SOURCE_SCHEMA>."X" (the other teams' shared tables), USM -> DB_SCHEMA

Statements that are already Postgres (the schema files) go through
PgCursor.execute_native() and are not translated.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional

import sqlglot
from sqlglot import exp

from app.core.config import get_settings

logger = logging.getLogger("usm.db.pg")
settings = get_settings()

# SQL Server BIT columns (USM schema) -> boolean in Postgres. T-SQL treats them as
# 0/1; Postgres needs TRUE/FALSE. Re-check when a BIT column is added.
BIT_COLUMNS = frozenset({"active", "enabled", "resolved", "suppressed", "replication_enabled"})

_PH = "__orbits_param__"
_UTC_FUNCS = {"GETDATE", "SYSUTCDATETIME", "GETUTCDATE", "SYSDATETIME", "CURRENT_TIMESTAMP"}


class UntranslatableSQL(ValueError):
    """The T-SQL couldn't be translated; port that statement by hand."""


@dataclass(frozen=True)
class Translated:
    plain: str        # for execute() without parameters (no % escaping)
    with_params: str  # for execute() with parameters (% escaped, %s placeholders)
    params: int       # number of ? placeholders


# ── translation ──────────────────────────────────────────────────────────────

def _utc_now() -> exp.Expression:
    return exp.Paren(this=exp.AtTimeZone(this=exp.Anonymous(this="now", expressions=[]),
                                         zone=exp.Literal.string("utc")))


def _is_bit_col(node: Any) -> bool:
    """A BIT column, or ISNULL/COALESCE(bit_column, ...) which is boolean too."""
    if isinstance(node, exp.Coalesce):
        return _is_bit_col(node.this)
    return isinstance(node, exp.Column) and node.name.lower() in BIT_COLUMNS


def _as_bool(node: exp.Expression) -> exp.Expression:
    """0/1 literal -> FALSE/TRUE; a parameter -> CAST(CAST(? AS INT) AS BOOLEAN) so
    both Python ints and bools work."""
    if isinstance(node, exp.Literal) and not node.is_string and node.this in ("0", "1"):
        return exp.Boolean(this=node.this == "1")
    if isinstance(node, exp.Placeholder):
        return exp.Cast(this=exp.Cast(this=node, to=exp.DataType.build("INT")), to=exp.DataType.build("BOOLEAN"))
    return node


def _is_zero(node: Any) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string and node.this == "0"


def _t1900() -> exp.Expression:
    return exp.Cast(this=exp.Literal.string("1900-01-01 00:00:00"), to=exp.DataType.build("TIMESTAMP"))


def _is_utc_func(node: exp.Expression) -> bool:
    if isinstance(node, exp.CurrentTimestamp):
        return True
    name = ""
    if isinstance(node, exp.Anonymous):
        name = str(node.this)
    elif isinstance(node, exp.Func):
        name = node.sql_name() if hasattr(node, "sql_name") else ""
    return name.upper() in _UTC_FUNCS


def physical_schema() -> str:
    """The Postgres schema that holds ORBITS' objects (PG_TABLE_SCHEMA, else DB_SCHEMA)."""
    return settings.pg_table_schema or settings.db_schema


def physical_name(table: str) -> str:
    """ORBITS object name as stored (PG_TABLE_PREFIX + name)."""
    return f"{settings.pg_table_prefix}{table}"


def _rewrite(node: exp.Expression) -> exp.Expression:
    # Schemas: dbo -> shared source schema; ours (DB_SCHEMA, or a hard-coded USM) ->
    # the physical schema + prefix (interim layout: stormart."orbits_dev__x").
    if isinstance(node, exp.Table):
        db = node.db or ""
        if db.lower() == "dbo":
            node.set("db", exp.to_identifier(settings.pg_source_schema))
        elif db.lower() == settings.db_schema.lower() or db.upper() == "USM":
            node.set("db", exp.to_identifier(physical_schema()))
            if settings.pg_table_prefix:
                original = node.name
                node.set("this", exp.to_identifier(physical_name(original)))
                # Keep `metrics_current.col` references valid: alias the renamed
                # table back to its logical name unless the SQL already aliased it.
                if not node.alias:
                    node.set("alias", exp.TableAlias(this=exp.to_identifier(original)))
        return node

    if _is_utc_func(node):
        return _utc_now()

    if isinstance(node, exp.DataType) and node.this == exp.DataType.Type.FLOAT:
        return exp.DataType.build("DOUBLE PRECISION")

    # T-SQL's date 0 = 1900-01-01, used by the bucketing idiom
    # DATEADD(MINUTE, (DATEDIFF(MINUTE, 0, x) / N) * N, 0). Postgres has no integer
    # date, so make the epoch explicit; the arithmetic (and integer division) is unchanged.
    if isinstance(node, exp.DateDiff) and _is_zero(node.expression):
        node.set("expression", _t1900())
        return node
    if isinstance(node, (exp.DateAdd, exp.TsOrDsAdd)) and _is_zero(node.this):
        node.set("this", _t1900())
        return node

    # DATEFROMPARTS(YEAR(x), 1, 1): EXTRACT returns numeric, make_date wants int.
    if isinstance(node, exp.DateFromParts):
        for k in ("year", "month", "day"):
            v = node.args.get(k)
            if v is not None:
                node.set(k, exp.Cast(this=v, to=exp.DataType.build("INT")))
        return node

    # OUTPUT INSERTED.id -> RETURNING id
    if isinstance(node, exp.Column) and (node.table or "").upper() in ("INSERTED", "DELETED"):
        return exp.column(node.name)

    # BIT columns compared/assigned to 0/1 or a parameter
    if isinstance(node, (exp.EQ, exp.NEQ)):
        if _is_bit_col(node.left):
            node.set("expression", _as_bool(node.right))
        elif _is_bit_col(node.right):
            node.set("this", _as_bool(node.left))
        return node
    if isinstance(node, exp.Coalesce) and _is_bit_col(node.this):
        node.set("expressions", [_as_bool(e) for e in node.expressions])
        return node
    if isinstance(node, exp.Insert) and isinstance(node.this, exp.Schema) and isinstance(node.expression, exp.Values):
        cols = [c.name.lower() for c in node.this.expressions]
        bit_pos = [i for i, c in enumerate(cols) if c in BIT_COLUMNS]
        if bit_pos:
            for row in node.expression.expressions:
                vals = list(row.expressions)
                for i in bit_pos:
                    if i < len(vals):
                        vals[i] = _as_bool(vals[i])
                row.set("expressions", vals)
        return node

    # 'literal' + x  ->  'literal' || x
    if isinstance(node, exp.Add) and (
        (isinstance(node.left, exp.Literal) and node.left.is_string)
        or (isinstance(node.right, exp.Literal) and node.right.is_string)
        or isinstance(node.left, exp.DPipe) or isinstance(node.right, exp.DPipe)
    ):
        return exp.DPipe(this=node.left, expression=node.right, safe=True)

    return node


def _placeholders_to_sentinel(node: exp.Expression) -> exp.Expression:
    if isinstance(node, exp.Placeholder):
        return exp.to_identifier(_PH, quoted=True)
    return node


# Procedural T-SQL that sqlglot "parses" into something half-right. Refuse it so the
# statement gets a hand port instead of silently doing the wrong thing.
_PROCEDURAL = re.compile(r"^\s*(IF|DECLARE|BEGIN|EXEC|EXECUTE|WHILE|PRINT|SET\s+NOCOUNT|GO)\b", re.I)


@lru_cache(maxsize=8192)
def translate(sql: str) -> Translated:
    """Translate one T-SQL statement (or batch) to Postgres. Cached per string."""
    if _PROCEDURAL.match(sql):
        raise UntranslatableSQL(f"procedural T-SQL needs a hand port: {sql.strip()[:200]!r}")
    try:
        trees = [t for t in sqlglot.parse(sql, read="tsql") if t is not None]
    except sqlglot.errors.ParseError as e:
        raise UntranslatableSQL(f"cannot parse T-SQL: {str(e).splitlines()[0][:160]} | {sql[:200]!r}") from e
    if not trees:
        raise UntranslatableSQL(f"empty statement: {sql[:200]!r}")
    parts = []
    for tree in trees:
        if isinstance(tree, exp.Command):
            # sqlglot couldn't model it (IF/BEGIN/DECLARE/procedural T-SQL): refuse
            # rather than send something half-translated.
            raise UntranslatableSQL(f"procedural T-SQL needs a hand port: {sql[:200]!r}")
        tree = tree.transform(_rewrite)
        tree = tree.transform(_placeholders_to_sentinel)
        parts.append(tree.sql(dialect="postgres", identify=True))
    pg = ";\n".join(parts)
    n = pg.count(f'"{_PH}"')
    # The sentinel contains no '%', so escape literal % first, then drop in %s.
    return Translated(
        plain=pg.replace(f'"{_PH}"', "%s"),
        with_params=pg.replace("%", "%%").replace(f'"{_PH}"', "%s"),
        params=n,
    )


# ── connections ──────────────────────────────────────────────────────────────

_pool = None
_pool_lock = threading.Lock()


def _credentials() -> tuple[str, str]:
    """PG_CRED_KEY (KeePass) wins; PG_USER / PG_PASSWORD env are for local tests."""
    if settings.pg_cred_key:
        from app.services.keepass import get_credentials
        c = get_credentials(settings.pg_cred_key)
        return c["username"], c["password"]
    user, pw = os.environ.get("PG_USER", ""), os.environ.get("PG_PASSWORD", "")
    if not user:
        raise RuntimeError("DB_ENGINE=postgres needs PG_CRED_KEY (KeePass) or PG_USER/PG_PASSWORD")
    return user, pw


def _get_pool():
    global _pool
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is None:
            from psycopg_pool import ConnectionPool
            user, pw = _credentials()
            timeout_ms = max(1, int(settings.db_query_timeout)) * 1000
            _pool = ConnectionPool(
                kwargs=dict(
                    host=settings.pg_host, port=settings.pg_port, dbname=settings.pg_database,
                    user=user, password=pw, sslmode=settings.pg_sslmode, connect_timeout=15,
                    application_name=f"orbits-{settings.db_schema}",
                    options=f"-c TimeZone=UTC -c statement_timeout={timeout_ms}",
                    autocommit=False,
                ),
                min_size=1, max_size=max(2, settings.pg_pool_max), timeout=30,
                check=ConnectionPool.check_connection,  # pre-ping on checkout (like DB_PREPING)
                open=True, name="orbits",
            )
            logger.info("Postgres pool open: %s/%s schema=%s", settings.pg_host.split(".")[0],
                        settings.pg_database, settings.db_schema)
    return _pool


def reset_pool() -> None:
    """Close the pool (after a credential rotation); the next get_connection() reopens it."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            try:
                _pool.close()
            finally:
                _pool = None


class PgCursor:
    """pyodbc-shaped cursor over a psycopg cursor."""

    def __init__(self, raw):
        self._c = raw
        self.fast_executemany = False  # accepted for pyodbc compatibility; psycopg pipelines anyway

    @staticmethod
    def _clean(v: Any) -> Any:
        # Postgres text can't hold NUL (0x00); SQL Server accepted it, and array
        # APIs occasionally return it in names and alert text.
        return v.replace("\x00", "") if isinstance(v, str) and "\x00" in v else v

    @classmethod
    def _params(cls, params: tuple) -> Optional[tuple]:
        if len(params) == 1 and isinstance(params[0], (list, tuple)):
            params = tuple(params[0])
        return tuple(cls._clean(v) for v in params) or None

    def execute(self, sql: str, *params: Any) -> "PgCursor":
        p = self._params(params)
        t = translate(sql)
        self._c.execute(t.with_params if p else t.plain, p)
        return self

    def execute_native(self, sql: str, params: Optional[tuple] = None) -> "PgCursor":
        """Run Postgres SQL as-is (no translation)."""
        self._c.execute(sql, params)
        return self

    def executemany(self, sql: str, seq_of_params) -> "PgCursor":
        t = translate(sql)
        self._c.executemany(t.with_params, [tuple(self._clean(v) for v in p) for p in seq_of_params])
        return self

    def fetchone(self):
        return self._c.fetchone()

    def fetchall(self):
        return self._c.fetchall()

    def fetchmany(self, size: int = 1):
        return self._c.fetchmany(size)

    @property
    def description(self):
        return self._c.description

    @property
    def rowcount(self) -> int:
        return self._c.rowcount

    def close(self) -> None:
        self._c.close()

    def __iter__(self):
        return iter(self._c)


class PgConnection:
    """pyodbc-shaped connection; close() returns it to the pool."""

    def __init__(self, pool):
        self._pool = pool
        self._conn = pool.getconn()
        self.timeout = settings.db_query_timeout  # pyodbc attribute; statement_timeout is set per pool

    def cursor(self) -> PgCursor:
        return PgCursor(self._conn.cursor())

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        if self._conn is not None:
            try:
                if self._conn.info.transaction_status != 0:  # not idle -> discard open work
                    self._conn.rollback()
            except Exception:
                pass
            self._pool.putconn(self._conn)
            self._conn = None


def get_pg_connection() -> PgConnection:
    return PgConnection(_get_pool())
