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
  - UPDATE/DELETE TOP (n) -> ... WHERE ctid IN (SELECT ctid ... LIMIT n)
  - TRY_CAST(x AS <date/time or number>) (also TRY_CONVERT(type, x) and TRY_PARSE(x AS type))
    -> a regex-guarded CASE that yields NULL, not an
    error, for text that doesn't parse (Postgres' CAST is strict)
  - ROUND(x, n) -> ROUND(CAST(x AS NUMERIC), n) (Postgres has no round(double, int))
  - <datetime> +/- <number> -> +/- that many days as an interval
  - LIKE -> ILIKE (SQL Server's collation compared case-insensitively)
  - TOP n PERCENT is refused (no Postgres equivalent)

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
BIT_COLUMNS = frozenset({"active", "enabled", "resolved", "suppressed", "replication_enabled", "phase_out"})

_PH = "__orbits_param__"
_UTC_FUNCS = {"GETDATE", "SYSUTCDATETIME", "GETUTCDATE", "SYSDATETIME", "CURRENT_TIMESTAMP"}


class UntranslatableSQL(ValueError):
    """The T-SQL couldn't be translated; port that statement by hand."""


class TransactionAborted(RuntimeError):
    """commit() on a Postgres transaction that an earlier (caught) statement error had
    aborted. psycopg would silently roll it back; the writes are lost, so say so."""


@dataclass(frozen=True)
class Translated:
    plain: str        # for execute() without parameters (no % escaping)
    with_params: str  # for execute() with parameters (% escaped, %s placeholders)
    params: int       # number of ? placeholders
    writes: bool = True  # anything but a query (UPDATE/INSERT/DELETE/DDL/...)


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
    both Python ints and bools work; CASE ... THEN 1 ELSE 0 END -> each result converted."""
    if isinstance(node, exp.Literal) and not node.is_string and node.this in ("0", "1"):
        return exp.Boolean(this=node.this == "1")
    if isinstance(node, exp.Placeholder):
        return exp.Cast(this=exp.Cast(this=node, to=exp.DataType.build("INT")), to=exp.DataType.build("BOOLEAN"))
    if isinstance(node, exp.Paren):
        node.set("this", _as_bool(node.this))
        return node
    if isinstance(node, exp.Case):
        for branch in node.args.get("ifs") or []:
            if branch.args.get("true") is not None:
                branch.set("true", _as_bool(branch.args["true"]))
        if node.args.get("default") is not None:
            node.set("default", _as_bool(node.args["default"]))
        return node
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


_DATETIME_TYPES = {exp.DataType.Type.DATETIME, exp.DataType.Type.DATETIME2, exp.DataType.Type.SMALLDATETIME,
                   exp.DataType.Type.TIMESTAMP}
_NUMERIC_TYPES = {exp.DataType.Type.INT, exp.DataType.Type.BIGINT, exp.DataType.Type.SMALLINT,
                  exp.DataType.Type.TINYINT, exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE,
                  exp.DataType.Type.DECIMAL, exp.DataType.Type.MONEY, exp.DataType.Type.SMALLMONEY}


def _is_datetime_expr(node: Any) -> bool:
    """An expression that is certainly a datetime: GETDATE() & co, DATEADD(...), or a
    CAST to a datetime type. (Columns aren't trusted: several `collected_at` are text.)"""
    if isinstance(node, exp.Paren):
        return _is_datetime_expr(node.this)
    if _is_utc_func(node) or isinstance(node, (exp.DateAdd, exp.TsOrDsAdd)):
        return True
    return isinstance(node, exp.Cast) and node.to is not None and node.to.this in _DATETIME_TYPES


def _is_day_count(node: Any) -> bool:
    """A number literal or a parameter: what T-SQL adds to a datetime as days."""
    if isinstance(node, (exp.Paren, exp.Neg)):
        return _is_day_count(node.this)
    return isinstance(node, exp.Placeholder) or (isinstance(node, exp.Literal) and not node.is_string)


def _one_day() -> exp.Expression:
    return exp.Interval(this=exp.Literal.string("1"), unit=exp.Var(this="DAY"))


def physical_schema() -> str:
    """The Postgres schema that holds ORBITS' objects (PG_TABLE_SCHEMA, else DB_SCHEMA)."""
    return settings.pg_table_schema or settings.db_schema


def physical_name(table: str) -> str:
    """ORBITS object name as stored (PG_TABLE_PREFIX + name)."""
    return f"{settings.pg_table_prefix}{table}"


# ORBITS' own tables and views. An UNQUALIFIED reference to one of these (LLM-written SQL
# often omits the schema) is mapped to ORBITS' physical object; otherwise it would resolve
# through the login's search_path to the shared `stormart` schema, which holds other
# teams' tables and stale copies of ours.
ORBITS_OBJECTS = frozenset({
    "app_settings", "chat_intent_examples", "chat_log", "daily_stats", "hardware_inventory",
    "host_groups_cache", "hosts_cache", "managed_arrays", "messages", "metrics_current",
    "metrics_history", "protection_groups_cache", "usm_dictionary", "volumes_cache", "volumes_history",
    "vw_cms_app_to_server", "vw_cms_app_to_database", "vw_cms_database_to_server",
    "vw_cms_app_to_database_to_server", "vw_cms_server_to_cluster", "vw_cms_vm_to_host",
    "vw_cms_server_to_backups", "vw_cms_array_to_app_db", "vw_cms_switch_to_host_app_db",
})

_CTE_NAMES: "threading.local" = threading.local()


def _rewrite(node: exp.Expression) -> exp.Expression:
    # Schemas: dbo -> shared source schema; ours (DB_SCHEMA, or a hard-coded USM, or an
    # unqualified ORBITS object) -> the physical schema + prefix (stormart."orbits_dev__x").
    if isinstance(node, exp.Table):
        db = node.db or ""
        unqualified_ours = (not db and node.name.lower() in ORBITS_OBJECTS
                            and node.name.lower() not in getattr(_CTE_NAMES, "names", ()))
        if db.lower() == "dbo":
            node.set("db", exp.to_identifier(settings.pg_source_schema))
        elif unqualified_ours or db.lower() == settings.db_schema.lower() or db.upper() == "USM":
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

    # T-SQL `<datetime> - 7` means 7 days; Postgres has no timestamp - integer.
    if isinstance(node, (exp.Add, exp.Sub)) and _is_datetime_expr(node.left) and _is_day_count(node.right):
        node.set("expression", exp.Mul(this=_one_day(), expression=node.right.copy()))
        return node

    # OUTPUT INSERTED.id -> RETURNING id
    if isinstance(node, exp.Column) and (node.table or "").upper() in ("INSERTED", "DELETED"):
        return exp.column(node.name)

    # `? IS [NOT] NULL`: Postgres can't infer a type for a parameter used only there
    # (psycopg sends str as "unknown") -> IndeterminateDatatype. Give it one.
    if isinstance(node, exp.Is) and isinstance(node.this, exp.Placeholder):
        node.set("this", exp.Cast(this=node.this, to=exp.DataType.build("TEXT")))
        return node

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

    return node


_TEXT_TYPES = {exp.DataType.Type.VARCHAR, exp.DataType.Type.NVARCHAR, exp.DataType.Type.CHAR,
               exp.DataType.Type.NCHAR, exp.DataType.Type.TEXT}


def _is_text(node: Any) -> bool:
    """Something T-SQL's + would treat as text: a string literal, N'...', a cast to a text
    type, or an already-converted || chain."""
    if isinstance(node, exp.Literal) and node.is_string:
        return True
    if isinstance(node, (exp.National, exp.DPipe, exp.Concat)):
        return True
    if isinstance(node, exp.Cast) and node.to is not None and node.to.this in _TEXT_TYPES:
        return True
    if isinstance(node, exp.Paren):
        return _is_text(node.this)
    return False


def _fix_concat(tree: exp.Expression) -> exp.Expression:
    """T-SQL joins text with +; Postgres needs ||. Convert every + that has a text side,
    innermost first, so whole chains ('%' + name + '%', a + ' (' + b + ')') convert.
    (A separate pass: sqlglot's transform doesn't revisit a replaced node's children.)
    Column + column with no text literal anywhere can't be told apart from arithmetic;
    write CONCAT() in code for that."""
    adds = list(tree.find_all(exp.Add))
    for node in reversed(adds):  # find_all is top-down; reversed handles children first
        if _is_text(node.left) or _is_text(node.right):
            node.replace(exp.DPipe(this=node.left.copy(), expression=node.right.copy(), safe=True))
    return tree


# TRY_CAST: Postgres' CAST raises on bad input, which aborts the whole statement (one
# odd `messages.opened` value failed every alert purge). Only text these patterns accept
# is cast; anything else is NULL, as TRY_CAST gives on SQL Server. Bracket classes, not
# backslashes, so the literals survive both dialects. A regex can't rule out a
# well-formed impossible date (Feb 30); array APIs don't produce those.
_RX_DATE = "[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
_RX_TIME = "([01]?[0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9]([.][0-9]+)?)?"
_RX_ZONE = "(Z|[+-]([01][0-9]|2[0-3])(:?[0-5][0-9])?)"
_RX_NAIVE = f"^{_RX_DATE}([ T]{_RX_TIME})?$"
_RX_ZONED = f"^{_RX_DATE}[ T]{_RX_TIME} ?{_RX_ZONE}$"
# JavaScript Date.toString(), e.g. Oracle ZFS: "Wed Sep 16 2026 13:59:25 GMT+0000 (UTC)"
_RX_JS = ("^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
          "(0[1-9]|[12][0-9]|3[01]) [0-9]{4} ([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9] GMT[+-][0-9]{4}")
_TRY_DATETIME_SQL = f"""CASE
  WHEN __v ~ '{_RX_NAIVE}' THEN CAST(__v AS TIMESTAMP)
  WHEN __v ~ '{_RX_ZONED}' THEN CAST(CAST(__v AS TIMESTAMPTZ) AT TIME ZONE 'UTC' AS TIMESTAMP)
  WHEN __v ~ '{_RX_JS}'
    THEN CAST(CAST(SUBSTRING(__v, 5, 20) || ' ' || SUBSTRING(__v, 29, 5) AS TIMESTAMPTZ) AT TIME ZONE 'UTC' AS TIMESTAMP)
END"""
_RX_INT = "^[+-]?[0-9]{1,9}$"  # fits INT; longer digit strings go NULL rather than overflow
_RX_BIGINT = "^[+-]?[0-9]{1,18}$"
_RX_NUMBER = "^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]{1,3})?$"
_INT_TYPES = {exp.DataType.Type.INT, exp.DataType.Type.SMALLINT, exp.DataType.Type.TINYINT}


def _try_cast_expr(node: exp.TryCast) -> Optional[exp.Expression]:
    """The NULL-on-failure replacement for TRY_CAST(x AS type), or None to keep a plain CAST
    (types without a guard, or an x holding a parameter, which can't be repeated)."""
    to = node.to.this if node.to is not None else None
    if node.this.find(exp.Placeholder) is not None:
        return None
    v = exp.Trim(this=exp.Cast(this=node.this.copy(), to=exp.DataType.build("TEXT")))
    if to in _DATETIME_TYPES or to == exp.DataType.Type.DATE:
        case = sqlglot.parse_one(_TRY_DATETIME_SQL, read="postgres")
        if to == exp.DataType.Type.DATE:
            case = exp.Cast(this=case, to=exp.DataType.build("DATE"))
    elif to in _NUMERIC_TYPES:
        rx = _RX_INT if to in _INT_TYPES else _RX_BIGINT if to == exp.DataType.Type.BIGINT else _RX_NUMBER
        target = exp.DataType.build("DOUBLE PRECISION") if to == exp.DataType.Type.FLOAT else node.to.copy()
        case = sqlglot.parse_one(f"CASE WHEN __v ~ '{rx}' THEN CAST(__v AS INT) END", read="postgres")
        case.find(exp.Cast).set("to", target)
    else:
        return None
    for col in list(case.find_all(exp.Column)):
        if col.name == "__v":
            col.replace(v.copy())
    return case


def _as_try_cast(tree: exp.Expression) -> exp.Expression:
    """The other NULL-on-failure conversions, as TRY_CAST so they get the same guard:
    (plain CONVERT becomes an explicit strict CAST)
    TRY_CONVERT(type, x) (sqlglot: a safe Convert) and TRY_PARSE(x AS type). Left
    alone, sqlglot turns TRY_CONVERT into a strict CAST (logging "TRY_CAST is
    unsupported") and passes TRY_PARSE through to Postgres, which has no such function.
    A styled TRY_CONVERT(type, x, style) is parsed into a format conversion and isn't
    a Convert node here."""
    for node in reversed(list(tree.find_all(exp.Convert))):
        if node.args.get("style") is not None or not isinstance(node.this, exp.DataType):
            continue
        # Plain CONVERT(type, x) is a strict CAST. Made explicit here because sqlglot
        # builds an internal TRY_CAST for it, which also logs "TRY_CAST is unsupported".
        kind = exp.TryCast if node.args.get("safe") else exp.Cast
        node.replace(kind(this=node.expression.copy(), to=node.this.copy()))
    for node in reversed(list(tree.find_all(exp.Anonymous))):
        args = node.expressions
        if (str(node.this).upper() == "TRY_PARSE" and len(args) == 1
                and isinstance(args[0], exp.Alias) and args[0].alias):
            try:
                to = exp.DataType.build(args[0].alias, dialect="tsql")
            except Exception:
                continue
            node.replace(exp.TryCast(this=args[0].this.copy(), to=to))
    return tree


def _fix_try_cast(tree: exp.Expression) -> exp.Expression:
    tree = _as_try_cast(tree)
    for node in reversed(list(tree.find_all(exp.TryCast))):
        new = _try_cast_expr(node)
        # No guard for this type/operand: a plain (strict) CAST, as sqlglot would emit.
        node.replace(new if new is not None else exp.Cast(this=node.this.copy(), to=node.to.copy()))
    return tree


def _fix_round(tree: exp.Expression) -> exp.Expression:
    """ROUND(x, n): Postgres only has round(numeric, int), and most of our measures are
    DOUBLE PRECISION -> ROUND(CAST(x AS NUMERIC), n), cast back to DOUBLE PRECISION so
    callers get a float as from SQL Server's FLOAT (not a Decimal)."""
    for node in reversed(list(tree.find_all(exp.Round))):
        if node.args.get("decimals") is None:
            continue  # round(double) exists
        inner = exp.Round(this=exp.Cast(this=node.this.copy(), to=exp.DataType.build("NUMERIC")),
                          decimals=node.args["decimals"].copy())
        node.replace(exp.Cast(this=inner, to=exp.DataType.build("DOUBLE PRECISION")))
    return tree


def _fix_like(tree: exp.Expression) -> exp.Expression:
    """LIKE -> ILIKE: SQL Server's collation (CI_AS) made LIKE case-insensitive, and the
    app (search boxes, chat SQL) relies on it. NOT LIKE and ESCAPE carry over."""
    for node in reversed(list(tree.find_all(exp.Like))):
        node.replace(exp.ILike(**{k: (v.copy() if isinstance(v, exp.Expression) else v)
                                  for k, v in node.args.items()}))
    return tree


def _refuse_top_percent(tree: exp.Expression, sql: str) -> None:
    for opts in tree.find_all(exp.LimitOptions):
        if opts.args.get("percent"):
            raise UntranslatableSQL(f"TOP/FETCH ... PERCENT has no Postgres equivalent: {sql[:200]!r}")


# UPDATE TOP (n) / DELETE TOP (n): sqlglot can't parse the first and mangles the second
# into DELETE "TOP" AS _t0("50000"). Strip the TOP before parsing, then cap the rows with
# a ctid subquery (Postgres has no LIMIT on UPDATE/DELETE).
_DML_TOP = re.compile(r"^(\s*(?:UPDATE|DELETE))\s+TOP\s*\(\s*([^)]*?)\s*\)", re.I)


def _strip_dml_top(sql: str) -> tuple[str, Optional[int]]:
    m = _DML_TOP.match(sql)
    if not m:
        return sql, None
    if not m.group(2).isdigit():
        raise UntranslatableSQL(f"UPDATE/DELETE TOP needs a literal row count: {sql[:200]!r}")
    return m.group(1) + sql[m.end():], int(m.group(2))


def _limit_dml(tree: exp.Expression, n: int, sql: str) -> exp.Expression:
    """UPDATE/DELETE ... WHERE w -> ... WHERE ctid IN (SELECT ctid FROM t WHERE w LIMIT n)."""
    if not isinstance(tree, (exp.Update, exp.Delete)) or not isinstance(tree.this, exp.Table):
        raise UntranslatableSQL(f"TOP (n) is only translated on a plain UPDATE/DELETE: {sql[:200]!r}")
    if tree.args.get("from_") or tree.args.get("from") or tree.args.get("using") or tree.args.get("tables"):
        raise UntranslatableSQL(f"UPDATE/DELETE TOP (n) with FROM/USING needs a hand port: {sql[:200]!r}")
    sub = exp.select(exp.column("ctid")).from_(tree.this.copy())
    where = tree.args.get("where")
    if where is not None:
        sub = sub.where(where.this.copy())
    sub = sub.limit(n)
    tree.set("where", exp.Where(this=exp.column("ctid").isin(query=sub)))
    return tree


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
    body, dml_top = _strip_dml_top(sql)
    try:
        trees = [t for t in sqlglot.parse(body, read="tsql") if t is not None]
    except sqlglot.errors.ParseError as e:
        raise UntranslatableSQL(f"cannot parse T-SQL: {str(e).splitlines()[0][:160]} | {sql[:200]!r}") from e
    if not trees:
        raise UntranslatableSQL(f"empty statement: {sql[:200]!r}")
    parts = []
    writes = False
    for i, tree in enumerate(trees):
        if isinstance(tree, exp.Command):
            # sqlglot couldn't model it (IF/BEGIN/DECLARE/procedural T-SQL): refuse
            # rather than send something half-translated.
            raise UntranslatableSQL(f"procedural T-SQL needs a hand port: {sql[:200]!r}")
        _refuse_top_percent(tree, sql)
        writes = writes or not isinstance(tree, exp.Query)
        if i == 0 and dml_top is not None:
            tree = _limit_dml(tree, dml_top, sql)
        # CTE names look like unqualified tables; don't map them to ORBITS objects.
        _CTE_NAMES.names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
        try:
            tree = tree.transform(_rewrite)
        finally:
            _CTE_NAMES.names = ()
        # Separate passes: transform() doesn't revisit the children of a replaced node.
        tree = _fix_try_cast(tree)
        tree = _fix_round(tree)
        tree = _fix_like(tree)
        tree = _fix_concat(tree)
        tree = tree.transform(_placeholders_to_sentinel)
        parts.append(tree.sql(dialect="postgres", identify=True))
    pg = ";\n".join(parts)
    n = pg.count(f'"{_PH}"')
    # The sentinel contains no '%', so escape literal % first, then drop in %s.
    return Translated(
        plain=pg.replace(f'"{_PH}"', "%s"),
        with_params=pg.replace("%", "%%").replace(f'"{_PH}"', "%s"),
        params=n,
        writes=writes,
    )


# ── connections ──────────────────────────────────────────────────────────────

_pool = None
_pool_lock = threading.Lock()
_TX_INERROR = 3  # psycopg.pq.TransactionStatus.INERROR: a statement failed, transaction aborted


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


# Native statements that change nothing (for PgConnection.wrote).
_NATIVE_READ = re.compile(r"^\s*(SELECT|WITH|SHOW|EXPLAIN|SAVEPOINT|RELEASE|ROLLBACK)\b", re.I)


class PgCursor:
    """pyodbc-shaped cursor over a psycopg cursor."""

    def __init__(self, raw, connection: "PgConnection" = None):
        self._c = raw
        self.connection = connection  # pyodbc attribute: callers set connection.timeout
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

    def _mark(self, writes: bool) -> None:
        if writes and self.connection is not None:
            self.connection.wrote = True

    def execute(self, sql: str, *params: Any) -> "PgCursor":
        p = self._params(params)
        t = translate(sql)
        self._mark(t.writes)
        self._c.execute(t.with_params if p else t.plain, p)
        return self

    def execute_native(self, sql: str, params: Optional[tuple] = None) -> "PgCursor":
        """Run Postgres SQL as-is (no translation)."""
        self._mark(not _NATIVE_READ.match(sql))
        self._c.execute(sql, params)
        return self

    def executemany(self, sql: str, seq_of_params) -> "PgCursor":
        t = translate(sql)
        self._mark(True)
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
        self._timeout = settings.db_query_timeout  # the pool's statement_timeout
        self.wrote = False  # a write was sent in the current transaction

    @property
    def timeout(self) -> int:
        return self._timeout

    @timeout.setter
    def timeout(self, seconds: int) -> None:
        """pyodbc's per-connection query timeout. On Postgres: SET LOCAL statement_timeout,
        which lasts until this transaction ends (commit/rollback in get_db_cursor), so the
        pooled connection goes back with the pool default. The chatbot uses this to cap
        LLM-written SQL at CHAT_QUERY_TIMEOUT."""
        self._timeout = int(seconds)
        if seconds and self._conn is not None:
            self._conn.execute(f"SET LOCAL statement_timeout = {max(1, int(seconds)) * 1000}")

    def cursor(self) -> PgCursor:
        return PgCursor(self._conn.cursor(), self)

    def commit(self) -> None:
        """Commit. On Postgres a failed statement aborts the whole transaction, even when
        the caller caught the error, and psycopg's commit() then silently rolls back. So if
        the transaction is aborted: roll back, and raise when it held writes (they are
        lost). A read-only transaction has nothing to lose; that only logs."""
        if self._conn.info.transaction_status == _TX_INERROR:
            wrote, self.wrote = self.wrote, False
            self._conn.rollback()
            if wrote:
                raise TransactionAborted(
                    "a statement in this transaction failed (and was caught), so Postgres "
                    "aborted it and its writes were rolled back; wrap best-effort statements "
                    "in app.db.session.savepoint()")
            logger.debug("read-only transaction had a failed statement; rolled back")
            return
        self.wrote = False
        self._conn.commit()

    def rollback(self) -> None:
        self.wrote = False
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
