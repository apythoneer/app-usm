"""
APScheduler-based collector scheduler.
Reads array list, instantiates registered collectors, runs on configured intervals.
Adding a new vendor = register its collectors + ensure arrays are in config.
"""

import asyncio
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Dict, Any, List

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.collectors.registry import CollectorRegistry, load_all_collectors
from app.schemas.array import ArrayConfig
from app.collectors.zones import in_my_zone, runs_fleet_jobs
from app.core.config import get_settings

logger = logging.getLogger("usm.scheduler")
settings = get_settings()

# Thread pool for blocking collector I/O. With ~90 arrays across 7 vendors, a
# pool of 5 let every 5-minute storm (metrics+volumes+alerts for all vendors)
# pile up faster than it drained, hammering SQL Server and starving maintenance
# jobs. 16 drains a storm in a couple of waves while staying well under SQL
# Server's connection limit (each collector holds 1-2 connections briefly).
_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="collector")

# In-memory job status store
_job_status: Dict[str, Dict[str, Any]] = {}

# In-memory arrays cache (avoids querying DB on every job run)
_arrays_cache: List[ArrayConfig] = []
_arrays_cache_ts: float = 0
_ARRAYS_CACHE_TTL: int = 60  # seconds


def invalidate_arrays_cache():
    """Force reload on next call to load_arrays()."""
    global _arrays_cache_ts
    _arrays_cache_ts = 0


def load_arrays() -> List[ArrayConfig]:
    """Load array configs. Primary: managed_arrays DB table. Fallback: arrays.txt."""
    global _arrays_cache, _arrays_cache_ts

    if _arrays_cache and (time.monotonic() - _arrays_cache_ts) < _ARRAYS_CACHE_TTL:
        return _arrays_cache

    # Try DB first
    try:
        from app.db.session import get_db_cursor, rows_to_dicts
        cols = ("array_name, vendor, group_label, enabled, cred_key, "
                "model, site, array_fqdn, mgmt_ip")
        try:
            with get_db_cursor() as cursor:
                cursor.execute(f"SELECT {cols}, collector_zone FROM {settings.db_schema}.managed_arrays")
                rows = rows_to_dicts(cursor, cursor.fetchall())
        except Exception as e:
            # Column not migrated yet (an older collector owns the schema): poll as before.
            logger.warning(f"managed_arrays.collector_zone unavailable ({str(e)[:120]}); ignoring zones")
            with get_db_cursor() as cursor:
                cursor.execute(f"SELECT {cols} FROM {settings.db_schema}.managed_arrays")
                rows = rows_to_dicts(cursor, cursor.fetchall())
        if rows:
            arrays = []
            for r in rows:
                try:
                    vendor = r.get("vendor", "unknown")
                    model = r.get("model", "")
                    # Remap NetApp StorageGrid to separate 'storagegrid' vendor
                    # so it uses the StorageGrid collector, not ONTAP
                    if vendor == "netapp" and model and "StorageGrid" in model:
                        vendor = "storagegrid"
                    arrays.append(ArrayConfig(
                        name=r["array_name"],
                        vendor=vendor,
                        group=r.get("group_label"),
                        enabled=bool(r.get("enabled", 1)),
                        cred_key=r.get("cred_key"),
                        model=r.get("model"),
                        site=r.get("site"),
                        array_fqdn=r.get("array_fqdn"),
                        mgmt_ip=r.get("mgmt_ip"),
                        collector_zone=(r.get("collector_zone") or None),
                    ))
                except Exception as e:
                    logger.debug(f"Skipping array '{r.get('array_name', '?')}': {e}")
            _arrays_cache = arrays
            _arrays_cache_ts = time.monotonic()
            logger.info(f"Loaded {len(arrays)} arrays from managed_arrays table")
            return arrays
    except Exception as e:
        logger.warning(f"Could not load from managed_arrays: {e}")

    # Fallback to arrays.txt
    path = settings.arrays_config_file
    arrays: List[ArrayConfig] = []
    if not os.path.exists(path):
        logger.warning(f"Arrays config not found: {path}")
        return arrays

    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            name = parts[0]
            vendor = parts[1] if len(parts) > 1 else "pure"
            group = parts[2] if len(parts) > 2 else None
            arrays.append(ArrayConfig(name=name, vendor=vendor, group=group))  # type: ignore[arg-type]

    _arrays_cache = arrays
    _arrays_cache_ts = time.monotonic()
    logger.info(f"Loaded {len(arrays)} arrays from {path}")
    return arrays


def _run_collector_sync(vendor: str, collector_type: str, array: ArrayConfig) -> Dict:
    """Synchronous collector execution (runs in thread pool)."""
    klass = CollectorRegistry.get(vendor, collector_type)
    if not klass:
        return {"success": False, "error": f"No collector for {vendor}/{collector_type}"}

    try:
        collector = klass(array)
        result = collector.run()
        return result.to_dict()
    except Exception as e:
        logger.error(f"Collector {vendor}/{collector_type}/{array.name} crashed: {e}")
        return {"success": False, "error": str(e), "array_name": array.name}


async def run_collector_job(vendor: str, collector_type: str):
    """Async job wrapper — runs all arrays for a given vendor/type in parallel."""
    job_key = f"{vendor}_{collector_type}"
    loop = asyncio.get_event_loop()

    # load_arrays() opens a pyodbc connection on a cache miss. Running it directly
    # in this coroutine blocks the single-worker event loop — under DB contention
    # from a collection storm that connect can take tens of seconds, freezing
    # /ping and every API request until it returns. Offload it to a thread.
    all_arrays = await loop.run_in_executor(None, load_arrays)
    arrays = [a for a in all_arrays if a.vendor == vendor and a.enabled and in_my_zone(a)]

    if not arrays:
        logger.debug(f"No {vendor} arrays enabled for {collector_type}")
        return

    logger.info(f"[{job_key}] Starting collection for {len(arrays)} arrays")
    start = datetime.now()

    tasks = [
        loop.run_in_executor(_executor, _run_collector_sync, vendor, collector_type, arr)
        for arr in arrays
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    # Three outcomes per array: ok (fresh data saved), stale (ran, but fetched nothing
    # new or only part of it, so stored data was kept — used to count as success),
    # failed. arrays_success counts only ok.
    def _status(r) -> str:
        if not isinstance(r, dict) or not r.get("success"):
            return "failed"
        return "stale" if r.get("status") == "stale" or r.get("warnings") else "ok"

    statuses = [_status(r) for r in results]
    success = statuses.count("ok")
    stale = statuses.count("stale")
    failed = statuses.count("failed")
    duration = (datetime.now() - start).total_seconds()

    _job_status[job_key] = {
        "last_run": datetime.now().isoformat(),
        "duration_seconds": duration,
        "arrays_total": len(arrays),
        "arrays_success": success,
        "arrays_stale": stale,
        "arrays_failed": failed,
        "last_errors": [
            (r.get("errors") or ([r["error"]] if r.get("error") else []))
            if isinstance(r, dict) else [str(r)]
            for r, st in zip(results, statuses) if st == "failed"
        ],
        "last_warnings": [
            {"array_name": r.get("array_name"), "warnings": r.get("warnings", [])}
            for r, st in zip(results, statuses) if st == "stale"
        ],
    }

    logger.info(
        f"[{job_key}] Complete — {success}/{len(arrays)} ok, {stale} stale, "
        f"{failed} failed in {duration:.1f}s"
    )


def get_job_status() -> Dict[str, Any]:
    return _job_status


# Daily cron jobs still run when they fire late (APScheduler's default grace is 1 s,
# so a busy event loop or a restart around the hour silently skipped the day's run).
CRON_MISFIRE_GRACE_S = 600


def build_scheduler() -> AsyncIOScheduler:
    """
    Build and return the APScheduler instance.
    Registers one job per (vendor, collector_type) combination found in the registry.
    """
    load_all_collectors()
    arrays = load_arrays()

    # Pre-warm the KeePass credential cache sequentially at startup.
    # Only prefetch for enabled arrays whose vendor has a registered collector.
    from app.services.keepass import prefetch_credentials
    registered_vendors = {v for v, _, _ in CollectorRegistry.all_registered()}
    seen_keys = set()
    # The database login for the engine in use (DB_ENGINE=postgres: the Postgres login;
    # the SQL Server secret isn't fetched at all then).
    keys = [settings.pg_cred_key if settings.db_engine.lower().startswith("postgres") and settings.pg_cred_key
            else settings.sql_cred_key]
    for arr in arrays:
        if not arr.enabled or not in_my_zone(arr):
            continue
        if arr.vendor not in registered_vendors:
            continue
        cred = arr.cred_key
        if not cred and arr.vendor == "pure":
            cred = f"PureStorage_API_{arr.name}"
        if cred and cred not in seen_keys:
            seen_keys.add(cred)
            keys.append(cred)
    prefetch_credentials(keys)

    scheduler = AsyncIOScheduler(timezone="UTC")
    registered = CollectorRegistry.all_registered()

    intervals = {
        "metrics": settings.metrics_interval,
        "volumes": settings.volumes_interval,
        "alerts": settings.alerts_interval,
    }

    # Stagger vendor schedules to avoid all collectors firing simultaneously.
    # Each vendor gets an offset so they don't all compete for DB connections at once.
    vendor_offset = {}
    vendor_idx = 0
    for vendor, ctype, _ in registered:
        if vendor not in vendor_offset:
            vendor_offset[vendor] = vendor_idx * 10  # 10 second stagger per vendor
            vendor_idx += 1

    for vendor, ctype, _ in registered:
        interval = intervals.get(ctype, 300)
        job_id = f"{vendor}_{ctype}"
        offset = vendor_offset.get(vendor, 0)

        scheduler.add_job(
            run_collector_job,
            trigger=IntervalTrigger(seconds=interval, start_date=datetime.now() + timedelta(seconds=offset)),
            id=job_id,
            args=[vendor, ctype],
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info(f"Scheduled {job_id} every {interval}s (offset +{offset}s)")

    logger.info(f"Collector zone: {settings.collector_zone or 'all'} "
                f"(home {settings.collector_home_zone}); fleet-wide jobs: {runs_fleet_jobs()}")

    # Credential refresh — midnight UTC, re-fetch all cached KeePass credentials
    scheduler.add_job(
        _run_credential_refresh,
        trigger=CronTrigger(hour=0, minute=0, timezone="UTC"),
        id="credential_refresh",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=CRON_MISFIRE_GRACE_S,
    )
    logger.info("Scheduled credential_refresh at 00:00 UTC")

    if runs_fleet_jobs():
        # Daily aggregation — runs at 00:05 UTC to capture full previous day
        scheduler.add_job(
            _run_daily_stats,
            trigger=CronTrigger(hour=0, minute=5, timezone="UTC"),
            id="daily_stats",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=CRON_MISFIRE_GRACE_S,
        )
        logger.info("Scheduled daily_stats at 00:05 UTC")

        # History cleanup — runs at 01:00 UTC, keeps 7 days by default
        scheduler.add_job(
            _run_history_cleanup,
            trigger=CronTrigger(hour=1, minute=0, timezone="UTC"),
            id="history_cleanup",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=CRON_MISFIRE_GRACE_S,
        )
        logger.info("Scheduled history_cleanup at 01:00 UTC")

        # Alert cleanup — purge resolved alerts older than alert_purge_days (default 30)
        scheduler.add_job(
            _run_alert_cleanup,
            trigger=CronTrigger(hour=2, minute=0, timezone="UTC"),
            id="alert_cleanup",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=CRON_MISFIRE_GRACE_S,
        )
        logger.info("Scheduled alert_cleanup at 02:00 UTC")

        # Inventory sync — 03:00 UTC, sync arrays from DimStorageFinance
        scheduler.add_job(
            _run_inventory_sync,
            trigger=CronTrigger(hour=3, minute=0, timezone="UTC"),
            id="inventory_sync",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=CRON_MISFIRE_GRACE_S,
        )
        logger.info("Scheduled inventory_sync at 03:00 UTC")

        # Pure1 licensing (services/pure1.py): daily, plus once shortly after startup
        # so a deploy shows current data without waiting for the next day.
        if settings.pure1_enabled:
            scheduler.add_job(
                _run_pure1_sync,
                trigger=CronTrigger(hour=settings.pure1_sync_hour_utc, minute=15, timezone="UTC"),
                id="pure1_sync",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=CRON_MISFIRE_GRACE_S,
            )
            scheduler.add_job(
                _run_pure1_sync,
                trigger=DateTrigger(run_date=datetime.now() + timedelta(minutes=3)),
                id="pure1_sync_startup",
                replace_existing=True,
                max_instances=1,
            )
            logger.info(f"Scheduled pure1_sync at {settings.pure1_sync_hour_utc:02d}:15 UTC (+ once at startup)")

        # Capacity alerting — per-array threshold crossings + fleet projected-full,
        # runs every CAPACITY_ALERT_CHECK_INTERVAL_HOURS (default 12h). First run
        # is delayed 2 minutes after startup so metrics_current/daily_stats have
        # had a chance to populate.
        if settings.capacity_alerts_enabled:
            scheduler.add_job(
                _run_capacity_alerts,
                trigger=IntervalTrigger(
                    hours=settings.capacity_alert_check_interval_hours,
                    start_date=datetime.now() + timedelta(minutes=2),
                ),
                id="capacity_alerts",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )
            logger.info(
                f"Scheduled capacity_alerts every {settings.capacity_alert_check_interval_hours}h"
            )

    return scheduler




async def _run_daily_stats():
    """Async wrapper for daily stats aggregation."""
    from app.services.stats import calculate_daily_stats
    loop = asyncio.get_event_loop()
    ok = await loop.run_in_executor(_executor, calculate_daily_stats)
    logger.info(f"Daily stats aggregation: {'OK' if ok else 'FAILED'}")


async def _run_history_cleanup():
    """Async wrapper for metrics history cleanup."""
    from app.services.stats import cleanup_old_history
    loop = asyncio.get_event_loop()
    deleted = await loop.run_in_executor(_executor, cleanup_old_history)
    logger.info(f"History cleanup: removed {deleted} rows")


def _alert_cleanup_sync() -> int:
    """Delete alerts RESOLVED more than alert_purge_days ago (default 30).

    Purges by resolve time: `closed` (text, set when the alert resolved), else
    last_seen for rows resolved without one (older NetApp auto-resolves). Purging by
    `opened` deleted long-running alerts the day they resolved. TRY_CAST because
    `closed` holds vendor formats; NULLIF because SQL Server casts '' to 1900-01-01.
    """
    from app.db.session import get_db_cursor
    purge_days = settings.alert_purge_days
    with get_db_cursor() as cursor:
        cursor.execute(
            f"DELETE FROM {settings.db_schema}.messages "
            f"WHERE resolved = 1 "
            f"AND COALESCE(TRY_CAST(NULLIF(closed, '') AS DATETIME2), last_seen) < DATEADD(day, ?, GETDATE())",
            (-purge_days,),
        )
        return cursor.rowcount


async def _run_alert_cleanup():
    """Async wrapper for resolved alert purge."""
    loop = asyncio.get_event_loop()
    try:
        deleted = await loop.run_in_executor(_executor, _alert_cleanup_sync)
    except Exception as e:
        logger.error(f"Alert cleanup failed: {e}")
        _job_status["alert_cleanup"] = {"last_run": datetime.now().isoformat(), "error": str(e)[:500]}
        return
    _job_status["alert_cleanup"] = {
        "last_run": datetime.now().isoformat(),
        "deleted": deleted,
    }
    logger.info(f"Alert cleanup: purged {deleted} alerts resolved more than {settings.alert_purge_days} days ago")


def _credential_refresh_sync() -> int:
    """Re-fetch all cached KeePass credentials proactively."""
    from app.services.keepass import refresh_all_cached
    return refresh_all_cached()


async def _run_credential_refresh():
    """Midnight credential refresh — re-fetches all cached keys from KeePass."""
    loop = asyncio.get_event_loop()
    refreshed = await loop.run_in_executor(_executor, _credential_refresh_sync)
    _job_status["credential_refresh"] = {
        "last_run": datetime.now().isoformat(),
        "keys_refreshed": refreshed,
    }
    logger.info(f"Credential refresh: {refreshed} keys refreshed from KeePass")


async def _run_inventory_sync():
    """Daily inventory sync — pulls array inventory from DimStorageFinance."""
    from app.services.inventory import sync_from_dim_storage_finance
    loop = asyncio.get_event_loop()
    stats = await loop.run_in_executor(_executor, sync_from_dim_storage_finance)
    _job_status["inventory_sync"] = {
        "last_run": datetime.now().isoformat(),
        **stats,
    }
    # Invalidate arrays cache so collectors pick up new arrays
    invalidate_arrays_cache()
    logger.info(f"Inventory sync: {stats}")


def _capacity_alerts_sync() -> dict:
    from app.services.capacity_alerts import run_capacity_alert_checks
    return run_capacity_alert_checks()


async def _run_capacity_alerts():
    """
    Per-array utilization threshold checks + fleet growth/projected-full check.
    Writes/resolves rows in USM.messages and sends Teams notifications
    (throttled to once per CAPACITY_ALERT_RESEND_DAYS per alert).
    """
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(_executor, _capacity_alerts_sync)
    except Exception as e:
        logger.error(f"Capacity alert check failed: {e}")
        result = {"enabled": True, "error": str(e)}
    _job_status["capacity_alerts"] = {
        "last_run": datetime.now().isoformat(),
        **result,
    }
    logger.info(f"Capacity alerts check: {result}")


def _pure1_sync_sync() -> dict:
    from app.services.pure1 import run_sync
    return run_sync()


async def _run_pure1_sync():
    """Pure1 subscriptions, licences and per-array support contracts (read-only API)."""
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(_executor, _pure1_sync_sync)
    except Exception as e:
        logger.error(f"Pure1 sync failed: {type(e).__name__}: {str(e)[:300]}")
        prev = _job_status.get("pure1_sync") or {}
        _job_status["pure1_sync"] = {
            "last_run": datetime.now().isoformat(),
            "error": f"{type(e).__name__}: {str(e)[:300]}",
            "last_success": prev.get("last_success"),
        }
        return
    _job_status["pure1_sync"] = {
        "last_run": datetime.now().isoformat(),
        "last_success": datetime.now().isoformat(),
        **result,
    }
    logger.info(f"Pure1 sync: {result}")
