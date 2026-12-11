"""
Settings API — read/write runtime configuration.
Settings are persisted to the app_settings DB table so they survive restarts.
"""

import os
import logging
from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from typing import Optional, List

from app.core.config import get_settings
from app.collectors.registry import CollectorRegistry
from app.db.session import get_db_cursor, rows_to_dicts, savepoint

logger = logging.getLogger("usm.settings")
router = APIRouter(prefix="/settings", tags=["settings"])
settings = get_settings()
SCHEMA = settings.db_schema


class SettingsResponse(BaseModel):
    app_name: str
    version: str
    db_server: str
    db_database: str
    db_schema: str
    metrics_interval: int
    volumes_interval: int
    alerts_interval: int
    teams_webhook_configured: bool
    # Masked hint only (host + last 4 chars). The full URL embeds its own
    # credential (the Power Automate sig=) and is never returned by the API.
    teams_webhook_hint: str
    registered_vendors: list
    registered_collectors: dict
    capacity_alerts_enabled: bool
    capacity_alert_thresholds: str
    capacity_alert_resend_days: int
    capacity_projected_full_days: int
    capacity_alert_trend_days: int
    capacity_alert_check_interval_hours: int



class NotificationUpdate(BaseModel):
    teams_webhook_url: str


class DatadogPagingUpdate(BaseModel):
    enabled: bool


class SeverityRule(BaseModel):
    vendor: str = ""          # "" = any vendor
    field: str = "event"      # event | component_type | component_name | any
    op: str = "contains"      # contains | equals | startswith | regex
    value: str
    severity: str             # critical | warning | info
    enabled: bool = True
    note: str = ""


def _runtime_paging_enabled(raw: Optional[str]) -> bool:
    """app_settings 'datadog_paging_enabled' -> bool. Absent defaults to enabled
    (matches the collector gate default)."""
    if raw is None:
        return True
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


# ── DB helpers for app_settings table ─────────────────────────────────────────

def _db_get_setting(key: str) -> Optional[str]:
    """Read a single setting from app_settings table."""
    try:
        with get_db_cursor() as cursor:
            cursor.execute(
                f"SELECT setting_value FROM {SCHEMA}.app_settings WHERE setting_key=?",
                (key,),
            )
            row = cursor.fetchone()
            return row[0] if row else None
    except Exception as e:
        logger.warning(f"Could not read setting '{key}': {e}")
        return None


def _db_set_setting(key: str, value: str) -> None:
    """Upsert a setting in app_settings table."""
    # UPDATE-then-INSERT instead of T-SQL MERGE: the same SQL runs on SQL Server
    # and Postgres (docs/postgres-migration.md). Settings writes are rare and
    # admin-only, so the tiny race between the two statements doesn't matter.
    with get_db_cursor() as cursor:
        cursor.execute(
            f"UPDATE {SCHEMA}.app_settings SET setting_value=?, updated_at=GETDATE() WHERE setting_key=?",
            (value, key),
        )
        if not cursor.rowcount:
            cursor.execute(
                f"INSERT INTO {SCHEMA}.app_settings (setting_key, setting_value) VALUES (?, ?)",
                (key, value),
            )


def load_persisted_settings() -> None:
    """Load persisted settings from DB into the in-memory Settings object.
    Called once at startup after init_database(). The Teams webhook is re-read at
    send time afterwards (app.services.notification.teams_webhook_url, 60s cache).
    """
    from app.services.notification import teams_webhook_url
    url = teams_webhook_url(max_age=0)
    logger.info(f"Teams webhook: {'configured' if url else 'not configured (Teams disabled)'}")


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.get("", response_model=SettingsResponse)
async def get_app_settings():
    """Return current application settings."""
    from app.services.notification import teams_webhook_url, mask_webhook_url
    # Fresh read: this worker may not be the one that handled the last save.
    url = await run_in_threadpool(teams_webhook_url, 0)
    return SettingsResponse(
        app_name=settings.app_name,
        version=settings.app_version,
        # Report the database actually in use (DB_ENGINE=postgres: AWS RDS stormart01p).
        db_server=settings.pg_host if settings.db_engine.lower().startswith("postgres") else settings.sql_server,
        db_database=settings.pg_database if settings.db_engine.lower().startswith("postgres") else settings.sql_database,
        db_schema=settings.db_schema,
        metrics_interval=settings.metrics_interval,
        volumes_interval=settings.volumes_interval,
        alerts_interval=settings.alerts_interval,
        teams_webhook_configured=bool(url),
        teams_webhook_hint=mask_webhook_url(url),
        registered_vendors=CollectorRegistry.vendors(),
        registered_collectors=CollectorRegistry.summary(),
        capacity_alerts_enabled=settings.capacity_alerts_enabled,
        capacity_alert_thresholds=settings.capacity_alert_thresholds,
        capacity_alert_resend_days=settings.capacity_alert_resend_days,
        capacity_projected_full_days=settings.capacity_projected_full_days,
        capacity_alert_trend_days=settings.capacity_alert_trend_days,
        capacity_alert_check_interval_hours=settings.capacity_alert_check_interval_hours,
    )


@router.post("/capacity-alerts/run")
async def trigger_capacity_alert_check():
    """Manually trigger the capacity alert check (thresholds + fleet projection)."""
    from app.services.capacity_alerts import run_capacity_alert_checks
    result = await run_in_threadpool(run_capacity_alert_checks)
    return result



@router.put("/notifications")
async def update_notifications(body: NotificationUpdate):
    """Set the Teams webhook URL ("" disables Teams) — persisted to the database.

    Collectors pick it up within ~60s (read at send time), no restart. The URL is
    never echoed back or logged: it carries its own credential (sig=)."""
    from app.services.notification import set_teams_webhook_url_cache, mask_webhook_url
    url = (body.teams_webhook_url or "").strip()
    if url and not url.lower().startswith("https://"):
        raise HTTPException(status_code=400, detail="Webhook URL must start with https://")
    await run_in_threadpool(_db_set_setting, "teams_webhook_url", url)
    set_teams_webhook_url_cache(url)
    logger.info(f"Teams webhook {'updated' if url else 'cleared (Teams disabled)'} via API")
    return {"success": True, "teams_webhook_configured": bool(url),
            "teams_webhook_hint": mask_webhook_url(url)}


@router.post("/notifications/test")
async def test_notifications():
    """Send a test Teams message to the saved webhook."""
    from app.services.notification import send_teams_message, teams_webhook_url
    if not await run_in_threadpool(teams_webhook_url, 0):
        raise HTTPException(status_code=400, detail="No Teams webhook is configured")
    ok = await run_in_threadpool(
        send_teams_message,
        "ORBITS — Test Notification",
        "This is a test message from ORBITS (Settings → Notifications).",
    )
    if not ok:
        raise HTTPException(status_code=400, detail="Teams notification failed — check the webhook URL")
    return {"success": True}


@router.get("/datadog-paging")
async def get_datadog_paging():
    """Current Datadog paging switch state (runtime on/off + high-water mark)."""
    s = get_settings()
    raw = await run_in_threadpool(_db_get_setting, "datadog_paging_enabled")
    since = await run_in_threadpool(_db_get_setting, "datadog_paging_since")
    runtime_enabled = _runtime_paging_enabled(raw)
    last_ok = await run_in_threadpool(_db_get_setting, "datadog_last_ok")
    last_error = None
    raw_err = await run_in_threadpool(_db_get_setting, "datadog_last_error")
    if raw_err:
        import json
        try:
            last_error = json.loads(raw_err)
        except ValueError:
            last_error = {"at": None, "detail": str(raw_err)[:300], "action": ""}
    return {
        # env master — whether the integration is configured at all (key present)
        "integration_configured": s.datadog_enabled,
        # the runtime switch team members flip
        "runtime_enabled": runtime_enabled,
        # effective: only pages when both are true
        "paging_active": bool(s.datadog_enabled and runtime_enabled),
        "since": since,
        "notify_groups": s.datadog_notify_groups or "",
        "env": s.datadog_env,
        "events_url": s.datadog_events_url,
        "cred_key": s.datadog_cred_key,
        # Outcome of the latest event post, from whichever process sent it
        # (collectors page; this API sends test events). Shown in the UI.
        "last_ok_at": last_ok,
        "last_error": last_error,
    }


@router.post("/datadog-paging")
async def set_datadog_paging(body: DatadogPagingUpdate):
    """Turn Datadog paging on/off at runtime (persisted; no redeploy).

    Enabling records a high-water timestamp so paging only covers alerts from that
    point onward — it never backfills the older open alerts. Teams is unaffected.
    """
    await run_in_threadpool(
        _db_set_setting, "datadog_paging_enabled", "true" if body.enabled else "false"
    )
    result = {"success": True, "runtime_enabled": body.enabled}
    if body.enabled:
        from datetime import datetime, timezone
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        await run_in_threadpool(_db_set_setting, "datadog_paging_since", now_iso)
        result["since"] = now_iso
        logger.info(f"Datadog paging ENABLED via API — high-water {now_iso}")
    else:
        logger.info("Datadog paging DISABLED via API")
    return result


class MuteRule(BaseModel):
    vendor: str = ""          # "" = any vendor
    field: str = "event"      # event | component_type | component_name | any
    op: str = "contains"      # contains | equals | startswith | regex
    value: str
    enabled: bool = True
    note: str = ""


class PagingScope(BaseModel):
    targets: List[str] = []           # "vendor|location", e.g. "pure|Cloud-AZU", "netapp|ODC"
    severities: List[str] = ["critical", "warning"]
    mute: List[MuteRule] = []


def _paging_matrix() -> dict:
    """Vendors x locations (DC or CSP) of the enabled arrays, with the number of
    arrays and of active critical/warning alerts in each cell."""
    from app.collectors.alert_utils import paging_location
    from app.services.fleet_scope import open_alert_groups_sql
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, vendor, group_label FROM {SCHEMA}.managed_arrays WITH (NOLOCK) "
                    f"WHERE enabled = 1")
        arrays = {r[0]: ((r[1] or "").lower(), paging_location(r[2])) for r in cur.fetchall()}
        cur.execute(f"SELECT a.array_name, a.severity, COUNT(*) FROM {open_alert_groups_sql()} a "
                    f"GROUP BY a.array_name, a.severity")
        active = cur.fetchall()
    cells: dict = {}
    for vendor, loc in arrays.values():
        c = cells.setdefault(f"{vendor}|{loc}", {"arrays": 0, "critical": 0, "warning": 0})
        c["arrays"] += 1
    for arr, sev, n in active:
        if arr in arrays and sev in ("critical", "warning"):
            vendor, loc = arrays[arr]
            cells[f"{vendor}|{loc}"][sev] += int(n)
    vendors = sorted({v for v, _ in arrays.values()})
    locs = {loc for _, loc in arrays.values()}
    # Data centres first, then clouds, then Unassigned.
    locations = (sorted(l for l in locs if not l.startswith("Cloud") and l != "Unassigned")
                 + sorted(l for l in locs if l.startswith("Cloud"))
                 + (["Unassigned"] if "Unassigned" in locs else []))
    return {"vendors": vendors, "locations": locations, "cells": cells}


@router.get("/datadog-scope")
async def get_datadog_scope():
    """Which alerts page Datadog: vendor x location pairs, severities, mute rules,
    plus the matrix of what exists to choose from."""
    import json
    raw = await run_in_threadpool(_db_get_setting, "datadog_paging_scope")
    scope, saved = None, False
    try:
        if raw:
            scope = PagingScope(**json.loads(raw)).model_dump()
            saved = True
    except Exception:
        scope = None
    if scope is None:
        scope = PagingScope().model_dump()
    matrix = await run_in_threadpool(_paging_matrix)
    return {"saved": saved, "scope": scope, "matrix": matrix}


@router.put("/datadog-scope")
async def set_datadog_scope(body: PagingScope):
    """Replace the Datadog paging scope. Collectors apply it within ~30s, no redeploy.
    Only pairs, severities and rules saved here page; everything else stays in ORBITS
    (and Teams)."""
    import json
    from app.collectors.alert_utils import PAGEABLE_SEVERITIES
    sevs = sorted({s.lower() for s in body.severities})
    bad = [s for s in sevs if s not in PAGEABLE_SEVERITIES]
    if bad:
        raise HTTPException(status_code=400, detail=f"Severity not pageable: {', '.join(bad)}")
    targets = sorted({t.strip() for t in body.targets if t.strip()})
    for t in targets:
        if t.count("|") != 1 or not all(t.split("|")):
            raise HTTPException(status_code=400, detail=f"Bad target '{t}' (expected vendor|location)")
    for r in body.mute:
        if not (r.value or "").strip():
            raise HTTPException(status_code=400, detail="Mute rule 'value' cannot be empty")
        if r.op == "regex":
            import re
            try:
                re.compile(r.value)
            except re.error as e:
                raise HTTPException(status_code=400, detail=f"Bad regex '{r.value}': {e}")
    scope = {"targets": [f"{t.split('|')[0].lower()}|{t.split('|')[1]}" for t in targets],
             "severities": sevs, "mute": [r.model_dump() for r in body.mute]}
    await run_in_threadpool(_db_set_setting, "datadog_paging_scope", json.dumps(scope))
    logger.info(f"Datadog paging scope saved: {len(scope['targets'])} vendor/location pair(s), "
                f"severities {','.join(sevs) or 'none'}, {len(scope['mute'])} mute rule(s)")
    return {"success": True, **scope}


@router.post("/datadog-validate")
async def validate_datadog():
    """Check the Datadog API key with Datadog. Sends no event."""
    from app.services.notification import validate_datadog_key
    return await run_in_threadpool(validate_datadog_key)


@router.post("/datadog-test")
async def send_datadog_test():
    """Send one clearly labelled test event to Datadog and return what it answered.
    The event has status OK, so it opens no work item or ServiceNow incident."""
    from app.services.notification import send_datadog_test_event
    result = await run_in_threadpool(send_datadog_test_event)
    logger.info(f"Datadog test event: {result['detail']}")
    return result


@router.get("/severity-overrides")
async def get_severity_overrides():
    """Current custom severity-override rules (JSON list from app_settings)."""
    import json
    raw = await run_in_threadpool(_db_get_setting, "alert_severity_overrides")
    try:
        rules = json.loads(raw) if raw else []
        if not isinstance(rules, list):
            rules = []
    except Exception:
        rules = []
    return {"rules": rules}


@router.put("/severity-overrides")
async def set_severity_overrides(rules: List[SeverityRule]):
    """Replace the severity-override rule set. Applied by collectors within ~1 min
    (they read the rules from the DB with a short cache) — no redeploy."""
    import json
    valid = {"critical", "warning", "info"}
    for r in rules:
        if r.severity.lower() not in valid:
            raise HTTPException(status_code=400, detail=f"Invalid severity '{r.severity}'")
        if not (r.value or "").strip():
            raise HTTPException(status_code=400, detail="Rule 'value' cannot be empty")
    payload = json.dumps([r.model_dump() for r in rules])
    await run_in_threadpool(_db_set_setting, "alert_severity_overrides", payload)
    logger.info(f"Severity-override rules updated ({len(rules)} rule(s))")
    return {"success": True, "count": len(rules)}


@router.get("/database")
async def get_database_info():
    """Row counts and last-updated timestamps for all USM tables."""
    schema = settings.db_schema

    def _fetch():
        tables = [
            ("messages",              "collected_at"),
            ("metrics_current",       "collected_at"),
            ("metrics_history",       "collected_at"),
            ("daily_stats",           "collected_at"),
            ("volumes_cache",         "last_updated"),
            ("hosts_cache",           "last_updated"),
            ("host_groups_cache",     "last_updated"),
            ("protection_groups_cache", "last_updated"),
            ("managed_arrays",        "updated_at"),
            ("app_settings",          "updated_at"),
        ]
        results = []
        with get_db_cursor() as cursor:
            for table, ts_col in tables:
                try:
                    # Savepoint: on Postgres one failing table would otherwise abort
                    # the transaction and every later table would report an error.
                    with savepoint(cursor, "dbinfo"):
                        cursor.execute(
                            f"SELECT COUNT(*), MAX(CAST({ts_col} AS NVARCHAR(50))) "
                            f"FROM {schema}.{table}"
                        )
                        row = cursor.fetchone()
                    results.append({
                        "table_name": table,
                        "row_count": row[0] if row else 0,
                        "last_updated": row[1] if row else None,
                    })
                except Exception as e:
                    results.append({
                        "table_name": table,
                        "row_count": None,
                        "last_updated": None,
                        "error": str(e),
                    })
        return results

    return await run_in_threadpool(_fetch)


@router.get("/logs")
async def get_logs(lines: int = 500):
    """Return the last N lines of the backend log file."""
    if lines < 1 or lines > 5000:
        raise HTTPException(status_code=400, detail="lines must be 1–5000")

    log_path = os.path.join(settings.log_dir, "usm_backend.log")

    def _tail(path: str, n: int) -> List[str]:
        if not os.path.exists(path):
            return []
        # Memory-efficient tail: read last 512KB
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            read_size = min(size, 512 * 1024)
            f.seek(-read_size, 2)
            raw = f.read().decode("utf-8", errors="replace")
        all_lines = raw.splitlines()
        return all_lines[-n:]

    log_lines = await run_in_threadpool(_tail, log_path, lines)
    return {"lines": len(log_lines), "data": log_lines}


# ── KeePass browser ───────────────────────────────────────────────────────

@router.get("/keepass-entries")
async def list_keepass_entries():
    """Browse KeePass groups and entry names (no passwords exposed)."""
    from app.services.keepass import browse_entries
    entries = await run_in_threadpool(browse_entries)
    if not entries:
        return {"groups": {}, "total_entries": 0}
    total = sum(len(v) for v in entries.values())
    return {"groups": entries, "total_entries": total}


# ── Inventory sync ─────────────────────────────────────────────────────────

@router.post("/inventory-sync")
async def trigger_inventory_sync():
    """Manually trigger array inventory sync from DimStorageFinance."""
    from app.services.inventory import sync_from_dim_storage_finance
    stats = await run_in_threadpool(sync_from_dim_storage_finance)
    # Invalidate arrays cache so collectors see new arrays
    from app.collectors.scheduler import invalidate_arrays_cache
    invalidate_arrays_cache()
    return stats


@router.get("/inventory-summary")
async def inventory_summary():
    """Summary of managed arrays by vendor, site, and monitoring status."""
    def _query():
        with get_db_cursor() as cur:
            cur.execute(f"""
                SELECT vendor, COUNT(*) as total,
                    SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END) as enabled,
                    SUM(CASE WHEN monitoring_status = 'active' THEN 1 ELSE 0 END) as active,
                    SUM(CASE WHEN monitoring_status = 'no_collector' THEN 1 ELSE 0 END) as no_collector,
                    SUM(CASE WHEN monitoring_status = 'decomming' THEN 1 ELSE 0 END) as decomming
                FROM {SCHEMA}.managed_arrays
                GROUP BY vendor ORDER BY total DESC, vendor
            """)
            vendor_rows = rows_to_dicts(cur, cur.fetchall())

            cur.execute(f"""
                SELECT site, COUNT(*) as total
                FROM {SCHEMA}.managed_arrays
                WHERE site IS NOT NULL
                GROUP BY site ORDER BY total DESC, site
            """)
            site_rows = rows_to_dicts(cur, cur.fetchall())

            cur.execute(f"SELECT COUNT(*) FROM {SCHEMA}.managed_arrays")
            total = cur.fetchone()[0]

            cur.execute(f"SELECT COUNT(*) FROM {SCHEMA}.managed_arrays WHERE dim_sync_at IS NOT NULL")
            synced = cur.fetchone()[0]

        return {
            "total_arrays": total,
            "synced_from_dim": synced,
            "by_vendor": vendor_rows,
            "by_site": site_rows,
        }

    return await run_in_threadpool(_query)
