"""
Translation rules of app/db/pg_compat.py (docs/postgres-migration.md). No database
needed: these pin the T-SQL -> Postgres output the app depends on.

    cd backend && DB_ENGINE=postgres DB_SCHEMA=orbits_dev python -m pytest tests/test_pg_compat.py -q
    (or: python tests/test_pg_compat.py)
"""

import os
import sys

os.environ.setdefault("DB_ENGINE", "postgres")
os.environ.setdefault("DB_SCHEMA", "orbits_dev")
os.environ.setdefault("PG_SOURCE_SCHEMA", "stormart")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app.db.pg_compat import UntranslatableSQL, translate  # noqa: E402


def t(sql):
    return translate(sql).with_params


def test_top_nolock_params():
    out = t("SELECT TOP 5 array_name FROM orbits_dev.metrics_current WITH (NOLOCK) WHERE vendor = ? ORDER BY x DESC")
    assert out.endswith("LIMIT 5") and "NOLOCK" not in out and '"vendor" = %s' in out


def test_utc_now_everywhere():
    for f in ("GETDATE()", "SYSUTCDATETIME()", "GETUTCDATE()"):
        assert "(NOW() AT TIME ZONE 'utc')" in t(f"SELECT {f}")


def test_float_is_double():
    assert "DOUBLE PRECISION" in t("SELECT CAST(x AS FLOAT) FROM orbits_dev.t")


def test_output_inserted_to_returning():
    assert t("INSERT INTO orbits_dev.chat_log (question) OUTPUT INSERTED.id VALUES (?)").endswith('RETURNING "id"')


def test_bit_columns():
    assert '"resolved" = TRUE' in t("UPDATE orbits_dev.messages SET resolved = 1 WHERE id = ?")
    assert 'COALESCE("suppressed", FALSE) = FALSE' in t("SELECT 1 FROM orbits_dev.messages WHERE ISNULL(suppressed, 0) = 0")
    assert "CAST(CAST(%s AS INT) AS BOOLEAN)" in t("UPDATE orbits_dev.managed_arrays SET enabled = ? WHERE array_name = ?")
    # manual end-of-life flag (services/array_lifecycle)
    assert "CAST(CAST(%s AS INT) AS BOOLEAN)" in t("UPDATE orbits_dev.managed_arrays SET phase_out = ? WHERE array_name = ?")
    tr = translate("INSERT INTO orbits_dev.protection_groups_cache (array_name, replication_enabled) VALUES (?, ?)")
    assert tr.params == 2 and "CAST(CAST(%s AS INT) AS BOOLEAN)" in tr.with_params


def test_bit_column_assigned_case():
    # Pure alerts upsert: a CASE assigned to a BIT column must yield booleans, while a
    # CASE used in arithmetic (occurrence_count + CASE ...) stays integer.
    out = t("UPDATE orbits_dev.messages SET closed = ?, "
            "resolved = CASE WHEN ? IS NOT NULL AND ? != '' THEN 1 ELSE 0 END, "
            "occurrence_count = occurrence_count + CASE WHEN resolved = 1 THEN 1 ELSE 0 END "
            "WHERE array_name = ?")
    assert "THEN TRUE ELSE FALSE END" in out
    assert "CAST(%s AS TEXT) IS NULL" in out  # typed: a bare `$1 IS NULL` can't be inferred
    assert '"occurrence_count" + CASE WHEN "resolved" = TRUE THEN 1 ELSE 0 END' in out
    assert "THEN TRUE ELSE FALSE END" in t("UPDATE orbits_dev.messages SET resolved = (CASE WHEN x > 0 THEN 1 ELSE 0 END)")


def test_string_concat_with_literal():
    assert "'x-' || \"array_name\"" in t("SELECT 'x-' + array_name FROM orbits_dev.t")


def test_string_concat_chains_and_national():
    # whole chains convert, not just the outermost +
    assert '"host_name" || \' (\' || "array_name" || \')\'' in t(
        "SELECT host_name + ' (' + array_name + ')' FROM orbits_dev.hosts_cache")
    assert "ILIKE '%%' || %s || '%%'" in t("SELECT 1 FROM orbits_dev.hosts_cache WHERE host_name LIKE '%' + ? + '%'")
    assert "N'abc' || \"host_name\"" in t("SELECT N'abc' + host_name FROM orbits_dev.hosts_cache")
    # arithmetic stays arithmetic
    assert '"capacity_used" + 1' in t("SELECT capacity_used + 1 FROM orbits_dev.metrics_current")


def test_like_percent_escaped_only_with_params():
    tr = translate("SELECT 1 FROM orbits_dev.messages WHERE event LIKE '%ldap%' AND array_name = ?")
    assert "'%%ldap%%'" in tr.with_params and "'%ldap%'" in tr.plain


def test_dbo_maps_to_source_schema_case_kept():
    assert '"stormart"."DimStorageFinance"' in t("SELECT ArrayNameKey FROM dbo.DimStorageFinance")
    assert '"ArrayNameKey"' in t("SELECT ArrayNameKey FROM dbo.DimStorageFinance")


def test_datediff_zero_bucketing():
    out = t("SELECT DATEADD(MINUTE, (DATEDIFF(MINUTE, 0, collected_at) / 60) * 60, 0) FROM orbits_dev.metrics_history")
    assert "1900-01-01" in out and "MINUTE" in out


def test_datefromparts_int_args():
    assert "MAKE_DATE(CAST(" in t("SELECT DATEFROMPARTS(YEAR(GETDATE()), 1, 1)")


def test_interim_prefix_layout():
    """PG_TABLE_SCHEMA=stormart + PG_TABLE_PREFIX=orbits_dev__ (before the DBA makes schemas)."""
    from app.db import pg_compat
    s = pg_compat.settings
    old = (s.pg_table_schema, s.pg_table_prefix)
    try:
        s.pg_table_schema, s.pg_table_prefix = "stormart", "orbits_dev__"
        translate.cache_clear()
        out = t("SELECT metrics_current.array_name FROM orbits_dev.metrics_current JOIN dbo.DimStorageFinance f ON 1 = 1")
        assert '"stormart"."orbits_dev__metrics_current" AS "metrics_current"' in out
        assert '"stormart"."DimStorageFinance" AS "f"' in out  # shared tables keep their names
        assert '"stormart"."orbits_dev__messages"' in t("UPDATE USM.messages SET resolved = 1 WHERE id = ?")
    finally:
        s.pg_table_schema, s.pg_table_prefix = old
        translate.cache_clear()


def test_unqualified_orbits_tables_are_ours():
    """LLM SQL often omits the schema; it must not fall through to the shared schema."""
    from app.db import pg_compat
    s = pg_compat.settings
    old = (s.pg_table_schema, s.pg_table_prefix)
    try:
        s.pg_table_schema, s.pg_table_prefix = "stormart", "orbits_dev__"
        translate.cache_clear()
        assert '"stormart"."orbits_dev__metrics_current"' in t("SELECT array_name FROM metrics_current")
        # a CTE named like a table stays the CTE
        out = t("WITH messages AS (SELECT 1 AS x) SELECT x FROM messages")
        assert "orbits_dev__messages" not in out
        # unknown unqualified names are left alone (the safety filter rejects them)
        assert '"CVLT_jobSummary"' in t("SELECT 1 FROM CVLT_jobSummary")
    finally:
        s.pg_table_schema, s.pg_table_prefix = old
        translate.cache_clear()


def test_sql_safety_allow_list():
    from app.services.sql_safety import validate_sql
    ok = lambda q: validate_sql(q)[0]  # noqa: E731
    assert ok("SELECT pgroup_name FROM orbits_dev.protection_groups_cache WHERE replication_enabled = 0")
    assert ok("SELECT TOP 5 array_name FROM USM.metrics_current ORDER BY capacity_used_pct DESC")
    assert ok("SELECT array_name FROM metrics_current")
    assert ok("WITH g AS (SELECT array_name FROM USM.metrics_current) SELECT * FROM g")
    assert not ok("SELECT * FROM CVLT_jobSummary")           # other team's table, unqualified
    assert not ok("SELECT * FROM stormart.DT_SIDToEmail")    # other schema
    assert not ok("SELECT * FROM dbo.DimStorageFinance")
    assert not ok("SELECT * FROM pg_catalog.pg_roles")


def _refused(sql):
    try:
        translate(sql)
    except UntranslatableSQL:
        return True
    return False


def test_update_top_limits_via_ctid():
    # sqlglot can't parse UPDATE TOP (n): the NetApp auto-resolve failed every cycle.
    tr = translate("UPDATE TOP (5000) orbits_dev.messages SET resolved = 1 "
                   "WHERE vendor = 'netapp' AND array_name = ? AND resolved = 0")
    out = tr.with_params
    assert out.startswith('UPDATE "orbits_dev"."messages" SET "resolved" = TRUE WHERE "ctid" IN (SELECT "ctid" FROM')
    assert out.endswith('"array_name" = %s AND "resolved" = FALSE LIMIT 5000)')
    assert tr.params == 1 and tr.writes and "TOP" not in out


def test_delete_top_limits_via_ctid():
    # was: DELETE "TOP" AS _t0("50000") FROM ...
    out = t("DELETE TOP (50000) FROM orbits_dev.volumes_history WHERE collected_at < DATEADD(DAY, -?, GETDATE())")
    assert out.startswith('DELETE FROM "orbits_dev"."volumes_history" WHERE "ctid" IN (SELECT "ctid" FROM "orbits_dev"."volumes_history" WHERE')
    assert out.endswith("LIMIT 50000)") and '"TOP"' not in out
    assert t("DELETE TOP (10) FROM orbits_dev.messages").endswith('WHERE "ctid" IN (SELECT "ctid" FROM "orbits_dev"."messages" LIMIT 10)')
    # parameter order is unchanged: SET's parameters still come before WHERE's
    out = t("UPDATE TOP (5) orbits_dev.messages SET closed = ? WHERE array_name = ?")
    assert out.index('"closed" = %s') < out.index('"array_name" = %s')


def test_dml_top_needs_literal_count():
    assert _refused("DELETE TOP (?) FROM orbits_dev.messages WHERE id = 1")


def test_top_percent_refused():
    assert _refused("SELECT TOP 10 PERCENT array_name FROM orbits_dev.metrics_current")
    assert t("SELECT TOP 10 array_name FROM orbits_dev.metrics_current").endswith("LIMIT 10")


def test_try_cast_datetime_is_guarded():
    # A strict CAST aborted the whole alert purge on one Oracle JS date in messages.opened.
    out = t("SELECT 1 FROM orbits_dev.messages WHERE TRY_CAST(opened AS DATETIME2) < GETDATE()")
    assert out.count("CASE WHEN") == 1 and "TRY_CAST" not in out
    assert "AS TIMESTAMPTZ) AT TIME ZONE 'UTC'" in out  # Z / +00:00 / -07:00 converted to UTC
    assert "GMT[+-][0-9]{4}" in out                    # Wed Sep 16 2026 13:59:25 GMT+0000 (UTC)
    assert "END < (NOW() AT TIME ZONE 'utc')" in out    # no ELSE: anything else is NULL
    assert "CAST(CASE WHEN" in t("SELECT TRY_CAST(opened AS DATE) FROM orbits_dev.messages")


def test_try_cast_regexes_match_the_data_formats():
    import re
    from app.db import pg_compat as pc
    naive, zoned, js = (re.compile(r) for r in (pc._RX_NAIVE, pc._RX_ZONED, pc._RX_JS))
    for s in ("2026-10-30T21:37:24", "2026-11-21T02:22:21.702699", "2026-12-01 07:37:20", "2026-12-01"):
        assert naive.search(s), s
    for s in ("2026-11-04T02:47:34.528Z", "2026-10-15T18:16:19+00:00", "2026-10-30T22:49:17-06:00", "2022-01-11T14:16:25Z"):
        assert zoned.search(s) and not naive.search(s), s
    assert js.search("Wed Sep 16 2026 13:59:25 GMT+0000 (UTC)")
    for s in ("", "n/a", "2026-13-01T00:00:00", "2026-02-31x", "16/09/2026 13:59"):
        assert not (naive.search(s) or zoned.search(s) or js.search(s)), s


def test_try_cast_numbers_and_fallbacks():
    assert "~ '^[+-]?[0-9]{1,9}$' THEN CAST(TRIM(CAST(\"x\" AS TEXT)) AS INT)" in t("SELECT TRY_CAST(x AS INT) FROM orbits_dev.t")
    assert "AS DOUBLE PRECISION) END" in t("SELECT TRY_CAST(x AS FLOAT) FROM orbits_dev.t")
    # a parameter can't be repeated inside a CASE -> plain cast
    assert t("SELECT TRY_CAST(? AS DATETIME2)") == "SELECT CAST(%s AS TIMESTAMP)"


def test_try_convert_and_try_parse_get_the_same_guard():
    # Chat-written T-SQL uses TRY_CONVERT; sqlglot alone made it a strict CAST.
    out = t("SELECT TRY_CONVERT(DATETIME2, opened) FROM orbits_dev.messages")
    assert out.count("CASE WHEN") == 1 and "TRY_" not in out and "GMT[+-][0-9]{4}" in out
    assert "AS DOUBLE PRECISION) END" in t("SELECT TRY_CONVERT(FLOAT, x) FROM orbits_dev.t")
    assert "CAST(CASE WHEN" in t("SELECT TRY_CONVERT(DATE, closed) FROM orbits_dev.messages")
    out = t("SELECT TRY_PARSE(opened AS DATETIME2) FROM orbits_dev.messages")
    assert out.count("CASE WHEN") == 1 and "TRY_PARSE" not in out
    # plain CONVERT stays a strict cast
    assert t("SELECT CONVERT(INT, x) FROM orbits_dev.t") == 'SELECT CAST("x" AS INT) FROM "orbits_dev"."t"'


def test_try_convert_logs_no_sqlglot_warning():
    import logging
    seen = []
    h = logging.Handler(); h.emit = lambda r: seen.append(r.getMessage())
    lg = logging.getLogger("sqlglot"); lg.addHandler(h)
    try:
        t("SELECT TRY_CONVERT(DATETIME2, opened), TRY_CAST(closed AS DATE), CONVERT(INT, x) "
          "FROM orbits_dev.messages")
    finally:
        lg.removeHandler(h)
    assert not [m for m in seen if "TRY_CAST" in m], seen


def test_round_with_digits_casts_to_numeric():
    # Postgres has no round(double precision, int)
    out = t("SELECT ROUND(capacity_used * 1.0 / capacity_total, 2) FROM orbits_dev.metrics_current")
    assert out.startswith('SELECT CAST(ROUND(CAST("capacity_used" * 1.0 / "capacity_total" AS DECIMAL), 2) AS DOUBLE PRECISION)')
    assert 'ROUND(CAST(AVG("x") AS DECIMAL), 1)' in t("SELECT ROUND(AVG(x), 1) FROM orbits_dev.t")
    assert t("SELECT ROUND(x) FROM orbits_dev.t") == 'SELECT ROUND("x") FROM "orbits_dev"."t"'


def test_datetime_plus_number_is_days():
    assert "(NOW() AT TIME ZONE 'utc') - INTERVAL '1 DAY' * 7" in t("SELECT GETDATE() - 7")
    assert "(NOW() AT TIME ZONE 'utc') + INTERVAL '1 DAY' * %s" in t("SELECT 1 FROM orbits_dev.t WHERE x > GETDATE() + ?")
    assert "INTERVAL '1 DAY' * 1" in t("SELECT CAST(x AS DATETIME2) - 1 FROM orbits_dev.t")
    # columns aren't trusted (messages.collected_at is text): arithmetic stays as written
    assert '"collected_at" - 1' in t("SELECT collected_at - 1 FROM orbits_dev.t")
    assert '"capacity_used" - 1' in t("SELECT capacity_used - 1 FROM orbits_dev.t")


def test_like_is_case_insensitive():
    out = t("SELECT 1 FROM orbits_dev.volumes_cache WHERE volume_name LIKE ? ESCAPE '\\' AND vendor NOT LIKE 'pure%'")
    assert "\"volume_name\" ILIKE %s ESCAPE '\\'" in out
    assert "\"vendor\" NOT ILIKE 'pure%%'" in out


def test_writes_flag():
    assert not translate("SELECT 1 FROM orbits_dev.messages").writes
    assert not translate("WITH x AS (SELECT 1 AS a) SELECT a FROM x").writes
    assert translate("UPDATE orbits_dev.messages SET resolved = 1").writes
    assert translate("DELETE FROM orbits_dev.messages WHERE id = ?").writes
    assert translate("INSERT INTO orbits_dev.chat_log (question) VALUES (?)").writes


def test_commit_of_aborted_transaction():
    """A caught statement error leaves a Postgres transaction aborted; psycopg's commit()
    would then roll back silently. With writes it must raise; read-only just rolls back."""
    from app.db.pg_compat import PgConnection, PgCursor, TransactionAborted

    class Raw:
        def __init__(self, status):
            self.info = type("I", (), {"transaction_status": status})()
            self.calls = []

        def commit(self):
            self.calls.append("commit")

        def rollback(self):
            self.calls.append("rollback")

    def conn(status, wrote):
        c = PgConnection.__new__(PgConnection)
        c._conn, c.wrote = Raw(status), wrote
        return c

    c = conn(3, True)  # INERROR, after a write
    try:
        c.commit()
        raise AssertionError("no TransactionAborted")
    except TransactionAborted:
        pass
    assert c._conn.calls == ["rollback"] and c.wrote is False
    c = conn(3, False)  # INERROR, read-only
    c.commit()
    assert c._conn.calls == ["rollback"]
    c = conn(2, True)  # INTRANS: normal commit
    c.commit()
    assert c._conn.calls == ["commit"] and c.wrote is False

    # the cursor marks writes on its connection (native SAVEPOINT etc. don't count)
    class RawCur:
        def execute(self, *a):
            pass
    c = conn(2, False)
    cur = PgCursor(RawCur(), c)
    cur.execute("SELECT 1 FROM orbits_dev.messages")
    cur.execute_native("SAVEPOINT sp")
    assert c.wrote is False
    cur.execute("UPDATE orbits_dev.messages SET resolved = 1")
    assert c.wrote is True


def test_like_escape_helper():
    try:
        from app.db.session import like_contains, like_escape
    except ImportError:  # CI installs only sqlglot + pydantic (no pyodbc)
        return
    assert like_contains("50%_off") == "%50\\%\\_off%"
    assert like_escape("a[b]\\c") == "a\\[b]\\\\c"


def test_procedural_refused():
    for bad in ("IF NOT EXISTS (SELECT 1 FROM x) INSERT INTO x VALUES (1)", "DECLARE @a INT = 1", "SET NOCOUNT ON; SELECT 1"):
        try:
            translate(bad)
        except UntranslatableSQL:
            continue
        raise AssertionError(f"not refused: {bad}")


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    print(f"{n} translation tests passed")
