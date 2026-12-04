"""
SQL Safety Validator — ensures LLM-generated SQL is read-only and scoped to USM schema.
Defense-in-depth: regex blocklist + structural validation.
"""

import re
import logging
from typing import Tuple

logger = logging.getLogger("usm.chat.safety")

# Patterns that MUST NOT appear in generated SQL
_BLOCKED_PATTERNS = [
    r'\b(DROP|DELETE|UPDATE|INSERT|ALTER|CREATE|TRUNCATE|MERGE)\b',
    r'\b(EXEC|EXECUTE|CALL)\b',
    r'\b(xp_|sp_)\w+',
    r'\b(OPENROWSET|OPENDATASOURCE|OPENQUERY|BULK)\b',
    r'\b(BACKUP|RESTORE|SHUTDOWN|RECONFIGURE)\b',
    r'\b(GRANT|REVOKE|DENY)\b',
    # Block ALL INTO: T-SQL `SELECT ... INTO newtable` creates a table (a write in
    # a supposedly read-only path), plus INTO OUTFILE. No legitimate read-only
    # SELECT needs INTO, so blocking the bare keyword closes the bypass.
    r'\bINTO\b',
    r'\b(LOAD_FILE|LOAD\s+DATA)\b',
    r'\bWAITFOR\b',
    r';\s*\S',           # Multiple statements (after semicolon)
]

# Only these schemas are allowed: USM (SQL Server, and what the chat prompt has used)
# and the configured DB_SCHEMA (orbits_dev / orbits on Postgres). On Postgres the
# translator maps both to ORBITS' physical tables (app/db/pg_compat.py).
_ALLOWED_SCHEMA = "USM"


def _allowed_schemas() -> set:
    from app.core.config import get_settings
    return {_ALLOWED_SCHEMA, get_settings().db_schema.upper()}

_ALLOWED_TABLES = {
    # USM core
    "metrics_current", "metrics_history", "messages",
    "volumes_cache", "hosts_cache", "host_groups_cache",
    "protection_groups_cache", "managed_arrays",
    "daily_stats",
    # app_settings is deliberately NOT here: it holds the Teams webhook URL, whose
    # sig= is a credential. The assistant has no reason to read runtime config.
    # Per-volume time-series (described in the chat schema; without this entry
    # every volume-growth question is rejected by validate_sql).
    "volumes_history",
    # CMS/CMDB bridge views (USM.vw_cms_*). Read-only views over dbo.CMS*, with
    # the ASSIGNMENT filters and joins baked in — see backend/sql/cms_views.sql.
    # They expose no credential columns.
    "vw_cms_array_to_app_db",
    "vw_cms_app_to_server",
    "vw_cms_app_to_database",
    "vw_cms_database_to_server",
    "vw_cms_app_to_database_to_server",
    "vw_cms_server_to_cluster",
    "vw_cms_vm_to_host",
    "vw_cms_server_to_backups",
    "vw_cms_switch_to_host_app_db",
}


def validate_sql(sql: str) -> Tuple[bool, str]:
    """
    Validate that LLM-generated SQL is safe to execute.

    Returns:
        (is_safe, reason) — True if safe, False with explanation if rejected.
    """
    if not sql or not sql.strip():
        return False, "Empty SQL"

    cleaned = sql.strip().rstrip(";").strip()

    # Must start with SELECT (or WITH for CTEs)
    upper = cleaned.upper().lstrip()
    if not (upper.startswith("SELECT") or upper.startswith("WITH")):
        return False, f"Only SELECT queries allowed. Got: {upper[:20]}..."

    # Check blocked patterns
    for pattern in _BLOCKED_PATTERNS:
        match = re.search(pattern, cleaned, re.IGNORECASE)
        if match:
            return False, f"Blocked pattern detected: {match.group()}"

    # Verify only ORBITS tables are referenced.
    # Look for table references: FROM/JOIN followed by schema.table or just table
    table_refs = re.findall(
        r'\b(?:FROM|JOIN)\s+(?:(\w+)\.)?(\w+)\b',
        cleaned, re.IGNORECASE
    )
    # Names defined by the query itself (WITH x AS (...), y AS (...)) are not tables.
    cte_names = {n.lower() for n in re.findall(r'(?:\bWITH|,)\s*(\w+)\s+AS\s*\(', cleaned, re.IGNORECASE)}
    allowed_schemas = _allowed_schemas()
    for schema, table in table_refs:
        if schema and schema.upper() not in allowed_schemas:
            return False, f"Access to schema '{schema}' is not allowed. Only ORBITS tables."
        if table.lower() in ("sysobjects", "syscolumns", "sys", "information_schema",
                              "syslogins", "sysprocesses", "sysservers", "pg_catalog"):
            return False, f"Access to system table '{table}' is blocked."
        if not schema and table.lower() in cte_names:
            continue
        # Every table must be on the allow-list, schema-qualified or not. An unqualified
        # name resolves to the login's default schema: dbo on SQL Server, the shared
        # `stormart` schema on Postgres (other teams' tables, incl. personal data).
        if table.lower() not in _ALLOWED_TABLES:
            return False, f"Table '{(schema + '.') if schema else ''}{table}' is not in the allowed list."

    logger.debug(f"SQL validated OK: {cleaned[:80]}...")
    return True, "OK"


def extract_sql_from_response(text: str) -> str:
    """
    Extract SQL query from LLM response text.
    Handles markdown code blocks, plain SQL, and mixed text.
    """
    # Strip reasoning-model <think>...</think> first, so we don't extract a
    # SELECT the model was merely reasoning about rather than its final query.
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL | re.IGNORECASE)

    # Try ```sql ... ``` blocks first
    sql_blocks = re.findall(r'```(?:sql)?\s*\n?(.*?)```', text, re.DOTALL | re.IGNORECASE)
    if sql_blocks:
        return sql_blocks[0].strip()

    # Try to find SELECT statement in the text
    match = re.search(
        r'((?:WITH|SELECT)\b.*?)(?:\n\n|\Z)',
        text, re.DOTALL | re.IGNORECASE
    )
    if match:
        return match.group(1).strip().rstrip(";")

    # Return the whole thing stripped
    return text.strip().rstrip(";")


def add_safety_limits(sql: str, max_rows: int = 100) -> str:
    """Add TOP N if not already present to prevent unbounded result sets."""
    upper = sql.upper().strip()
    if "TOP " not in upper[:50]:
        # Insert TOP after SELECT
        sql = re.sub(
            r'\bSELECT\b',
            f'SELECT TOP {max_rows}',
            sql,
            count=1,
            flags=re.IGNORECASE,
        )
    return sql
