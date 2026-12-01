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
    assert "LIKE '%%' || %s || '%%'" in t("SELECT 1 FROM orbits_dev.hosts_cache WHERE host_name LIKE '%' + ? + '%'")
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
