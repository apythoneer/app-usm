"""
Abstract Base Collector — the contract ALL vendor collectors must implement.

Every vendor creates a subclass per collector type (metrics, volumes, alerts)
and decorates it with @CollectorRegistry.register(vendor, collector_type).
The scheduler picks up all registered collectors automatically.
"""

import logging
import os
import random
import threading
import time
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.schemas.array import ArrayConfig


logger = logging.getLogger("usm.collectors")


# Serialises volume saves within this process (see BaseCollector._save_with_retry).
_VOLUME_SAVE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Honest failure reasons
# ---------------------------------------------------------------------------
# Vendor clients record WHY they failed in `client.last_error` using these helpers;
# BaseCollector.run() reports that text instead of a blanket "Authentication failed"
# (which a TCP timeout, a DNS failure, an HTTP 404 and a missing KeePass entry all
# used to become).

def describe_request_error(exc: BaseException, host: str = "") -> str:
    """A requests/urllib3 exception -> a short, classified reason."""
    where = f" ({host})" if host else ""
    text = f"{type(exc).__name__} {exc!r} {exc}"
    try:
        import requests
        if isinstance(exc, requests.exceptions.ConnectTimeout):
            return f"connect timeout{where}"
        if isinstance(exc, requests.exceptions.ReadTimeout):
            return f"read timeout{where}"
        if isinstance(exc, requests.exceptions.Timeout):
            return f"timeout{where}"
        if isinstance(exc, requests.exceptions.SSLError):
            return f"TLS error{where}"
        if isinstance(exc, requests.exceptions.ConnectionError):
            if any(k in text for k in ("NameResolutionError", "gaierror", "Name or service not known",
                                       "nodename nor servname", "getaddrinfo failed",
                                       "Temporary failure in name resolution")):
                return f"DNS did not resolve{where}"
            if "Connection refused" in text or "ConnectionRefusedError" in text:
                return f"connection refused{where}"
            return f"host unreachable{where}"
    except ImportError:
        pass
    return f"{type(exc).__name__}: {str(exc)[:120]}{where}"


def describe_http_status(status: int, host: str = "", what: str = "") -> str:
    """An unexpected HTTP status from an array -> a short reason."""
    where = f" from {host}" if host else ""
    if status in (401, 403):
        return f"credentials rejected (HTTP {status}{where})"
    return f"{what + ': ' if what else ''}HTTP {status}{where}"


def describe_credential_error(exc: BaseException, key: str) -> str:
    """A KeePass lookup failure -> 'no KeePass entry' vs 'KeePass unavailable'."""
    text = str(exc)
    if "404" in text or "Not Found" in text:
        return f"no KeePass entry '{key}'"
    return f"KeePass unavailable for '{key}': {text[:120]}"


def missing_credentials(key: str) -> str:
    return f"KeePass entry '{key}' has no username/password"


class CollectorResult:
    """Standard result container returned by every collector."""

    def __init__(self, array_name: str, vendor: str, collector_type: str):
        self.array_name = array_name
        self.vendor = vendor
        self.collector_type = collector_type
        self.success = False
        self.start_time: Optional[datetime] = None
        self.end_time: Optional[datetime] = None
        self.errors: List[str] = []
        self.warnings: List[str] = []
        self.records_saved: int = 0
        self.data: Dict[str, Any] = {}

    @property
    def stale(self) -> bool:
        """Ran without error but fetched nothing new (or only part of it), so the
        stored data was kept as it was. Reported separately from success/failure."""
        return self.success and bool(self.warnings)

    @property
    def status(self) -> str:
        if not self.success:
            return "failed"
        return "stale" if self.warnings else "ok"

    @property
    def duration_seconds(self) -> float:
        if self.start_time and self.end_time:
            return (self.end_time - self.start_time).total_seconds()
        return 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "array_name": self.array_name,
            "vendor": self.vendor,
            "collector_type": self.collector_type,
            "success": self.success,
            "status": self.status,
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "end_time": self.end_time.isoformat() if self.end_time else None,
            "duration_seconds": self.duration_seconds,
            "records_saved": self.records_saved,
            "errors": self.errors,
            "warnings": self.warnings,
        }


class BaseCollector(ABC):
    """
    Abstract base for all storage vendor collectors.

    Subclass this and implement authenticate(), collect(), save().
    Register with @CollectorRegistry.register(vendor, collector_type).

    Example:
        @CollectorRegistry.register("pure", "metrics")
        class PureMetricsCollector(BaseCollector):
            VENDOR = "pure"
            COLLECTOR_TYPE = "metrics"
            ...
    """

    VENDOR: str = "unknown"
    COLLECTOR_TYPE: str = "base"

    def __init__(self, array_config: ArrayConfig):
        self.array_config = array_config
        self.array_name = array_config.name
        self._setup_logger()

    def _setup_logger(self):
        log_dir = os.environ.get("LOG_DIR", "/app/logs/collectors")
        os.makedirs(log_dir, exist_ok=True)
        self.logger = logging.getLogger(
            f"usm.{self.VENDOR}.{self.COLLECTOR_TYPE}.{self.array_name}"
        )
        if not self.logger.handlers:
            fh = logging.FileHandler(
                os.path.join(log_dir, f"{self.VENDOR}_{self.COLLECTOR_TYPE}.log")
            )
            fh.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
            )
            self.logger.addHandler(fh)
            self.logger.setLevel(logging.INFO)

    @abstractmethod
    def authenticate(self) -> bool:
        """Authenticate with the storage array. Return True on success."""
        ...

    @abstractmethod
    def collect(self) -> Dict[str, Any]:
        """Collect data from the array. Return collected data dict."""
        ...

    @abstractmethod
    def save(self, data: Dict[str, Any], result: CollectorResult) -> bool:
        """Persist collected data to DB. Populate result.records_saved."""
        ...

    def disconnect(self):
        """Optional cleanup — override if needed."""
        pass

    def _write_to_cache(self, data: Dict[str, Any]):
        """Write collected data to SQLite cache. Override in subclasses for custom logic."""
        from app.db.cache import upsert_metrics, get_cache_cursor
        import json

        if self.COLLECTOR_TYPE == "metrics":
            # Build metrics row from collected data
            cache_row = {
                "array_name": data.get("array_name", self.array_name),
                "vendor": data.get("vendor", self.VENDOR),
                "purity_version": data.get("purity_version") or data.get("firmware_version"),
                "read_latency_us": data.get("read_latency_us"),
                "write_latency_us": data.get("write_latency_us"),
                "read_iops": data.get("read_iops"),
                "write_iops": data.get("write_iops"),
                "read_bandwidth": data.get("read_bandwidth"),
                "write_bandwidth": data.get("write_bandwidth"),
                "capacity_total": data.get("capacity_total"),
                "capacity_used": data.get("capacity_used"),
                "capacity_used_pct": data.get("capacity_used_pct"),
                "data_reduction": data.get("data_reduction"),
                "total_reduction": data.get("total_reduction"),
                "shared_space": data.get("shared_space"),
                "snapshot_space": data.get("snapshot_space"),
                "volume_space": data.get("volume_space"),
                "array_status": data.get("array_status"),
                "controller_status": data.get("controller_status"),
                "network_status": data.get("network_status"),
                "uptime_seconds": data.get("uptime_seconds"),
                "uptime_str": data.get("uptime_str"),
                "last_reboot": data.get("last_reboot"),
                "reboot_count": data.get("reboot_count", 0),
                "collected_at": data.get("collected_at"),
            }
            upsert_metrics(cache_row)

        elif self.COLLECTOR_TYPE == "volumes":
            volumes = data.get("volumes", {})
            hosts = data.get("hosts", {})
            if not volumes and not hosts:
                return
            try:
                # Batched executemany — single transaction per table instead of
                # one round-trip per row (matches the SQL Server batch path).
                with get_cache_cursor() as cur:
                    if volumes:
                        cur.execute("DELETE FROM volumes_cache WHERE array_name=?", (self.array_name,))
                        vol_params = [
                            (self.array_name, self.VENDOR, v.get("volume_name", ""),
                             v.get("size", 0), v.get("used", 0),
                             v.get("data_reduction", 1), v.get("total_reduction"),
                             v.get("snapshots", 0), v.get("created", ""),
                             v.get("serial", ""),
                             json.dumps(v.get("hosts", [])),
                             json.dumps(v.get("host_groups", [])),
                             json.dumps(v.get("protection_groups", [])))
                            for v in volumes.values()
                        ]
                        cur.executemany(
                            """INSERT OR REPLACE INTO volumes_cache
                            (array_name, vendor, volume_name, size, used, data_reduction,
                             total_reduction, snapshots, created, serial, hosts, host_groups,
                             protection_groups, last_updated)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
                            vol_params,
                        )
                    if hosts:
                        cur.execute("DELETE FROM hosts_cache WHERE array_name=?", (self.array_name,))
                        host_params = [
                            (self.array_name, self.VENDOR, h.get("host_name", ""),
                             h.get("wwn", ""), h.get("iqn", ""), h.get("nqn", ""),
                             h.get("host_group", ""),
                             json.dumps(h.get("volumes", [])))
                            for h in hosts.values()
                        ]
                        cur.executemany(
                            """INSERT OR REPLACE INTO hosts_cache
                            (array_name, vendor, host_name, wwn, iqn, nqn,
                             host_group, volumes, last_updated)
                            VALUES (?,?,?,?,?,?,?,?,datetime('now'))""",
                            host_params,
                        )
            except Exception as e:
                self.logger.debug(f"SQLite volumes/hosts cache failed: {e}")


    def _write_health(self, data: Dict[str, Any]):
        """Persist the collector's hardware-health rollup onto metrics_current.

        Overwrites (no COALESCE) so a cleared fault also clears its detail. A
        None state means the array gave no health signal this cycle; it is stored
        as 'unknown' and read back as reachable-but-unverified. Non-fatal.

        health_state / health_checked_at are the authoritative pair: only this
        code writes them, and the timestamp is the DATABASE clock (UTC), so the
        API's freshness check is immune to collector timezones and to older
        collector versions that still overwrite array_status / collected_at.
        """
        from app.db.session import get_db_cursor
        from app.core.config import get_settings
        schema = get_settings().db_schema
        state = data.get("health_state") or "unknown"
        detail = (data.get("health_detail") or "")[:500] or None
        try:
            with get_db_cursor() as cur:
                cur.execute(
                    f"UPDATE {schema}.metrics_current "
                    f"SET array_status=?, controller_status=?, health_detail=?, "
                    f"health_state=?, health_checked_at=SYSUTCDATETIME() WHERE array_name=?",
                    (state, data.get("controller_status") or state, detail, state,
                     data.get("array_name", self.array_name)),
                )
        except Exception as e:
            self.logger.warning(f"health write skipped (non-fatal): {e}")

    def _write_hardware(self, data: Dict[str, Any]):
        """Upsert this array's hardware inventory (one JSON document per array).

        Skipped when no enclosure came back (every inventory call failed), so a bad
        cycle keeps the last-known diagram instead of blanking it. Non-fatal.
        """
        import json
        inv = data.get("hardware") or {}
        if not inv.get("groups"):
            return
        from app.db.session import get_db_cursor
        from app.core.config import get_settings
        schema = get_settings().db_schema
        name = data.get("array_name", self.array_name)
        payload = json.dumps(inv, default=str, separators=(",", ":"))
        when = data.get("collected_at")
        try:
            with get_db_cursor() as cur:
                cur.execute(
                    f"UPDATE {schema}.hardware_inventory SET vendor=?, inventory=?, collected_at=? "
                    f"WHERE array_name=?", (self.VENDOR, payload, when, name))
                if not cur.rowcount:
                    cur.execute(
                        f"INSERT INTO {schema}.hardware_inventory (array_name, vendor, inventory, collected_at) "
                        f"VALUES (?,?,?,?)", (name, self.VENDOR, payload, when))
        except Exception as e:
            self.logger.warning(f"hardware inventory write skipped (non-fatal): {e}")

    # Volume saves are a delete-then-insert of one array's rows in one transaction.
    # Collectors save many arrays in parallel, and SQL Server picks deadlock victims
    # ("Rerun the transaction", 40001); Postgres reports 40P01. The victim's transaction
    # is rolled back whole, so re-running it is safe. Only volumes: alert saves can send
    # notifications, which must never repeat.
    SAVE_DEADLOCK_RETRIES = 3

    @staticmethod
    def _is_deadlock(msg: str) -> bool:
        m = (msg or "").lower()
        return "40001" in m or "40p01" in m or "deadlock" in m

    def _save_with_retry(self, data, result: "CollectorResult") -> bool:
        volumes = self.COLLECTOR_TYPE == "volumes"
        attempts = self.SAVE_DEADLOCK_RETRIES if volumes else 1
        for attempt in range(1, attempts + 1):
            # One volume save at a time per process: the parallel saves of a vendor's
            # arrays deadlocked with each other on every cycle (all 12 3PARs, 2026-12-01).
            # Collection stays parallel; only the short DB write is serialised.
            if volumes:
                with _VOLUME_SAVE_LOCK:
                    saved = self.save(data, result)
            else:
                saved = self.save(data, result)
            if saved:
                return True
            last = result.errors[-1] if result.errors else ""
            if attempt == attempts or not self._is_deadlock(str(last)):
                return False
            result.errors.pop()  # retried, not a final error
            wait = random.uniform(1.0, 3.0) * attempt
            self.logger.warning(f"save deadlocked (attempt {attempt}/{attempts}); retrying in {wait:.1f}s")
            time.sleep(wait)
        return False

    def _client_error(self) -> Optional[str]:
        client = getattr(self, "client", None)
        err = getattr(client, "last_error", None) if client is not None else None
        return str(err) if err else None

    def _failure_reason(self, default: str) -> str:
        """The client's classified reason (timeout, DNS, HTTP 404, KeePass...) when
        it recorded one, else `default`."""
        return self._client_error() or default

    def _stale_reasons(self, data: Dict[str, Any]) -> List[str]:
        """Why a successful run still delivered no new data (the save kept what was
        stored). Mirrors each collector type's data-preservation guard."""
        if not isinstance(data, dict):
            return []
        why: List[str] = []
        t = self.COLLECTOR_TYPE
        if t == "metrics" and data.get("capacity_total") is None:
            why.append("no capacity data this cycle; kept last-known metrics")
        elif t == "volumes" and not data.get("volumes") and not data.get("hosts") \
                and not data.get("complete"):
            why.append("no volumes/hosts returned; kept existing inventory")
        elif t == "alerts":
            if data.get("fetch_ok") is False:
                why.append("alert fetch failed; open alerts left unchanged")
            elif data.get("ok_sources") is not None and data.get("all_sources_ok") is False:
                why.append(f"only {', '.join(data['ok_sources']) or 'no'} alert sources answered")
        err = self._client_error()
        if why and err:
            why[-1] += f" ({err})"
        return why

    def run(self) -> CollectorResult:
        """Execute the full collection cycle. Called by the scheduler."""
        result = CollectorResult(self.array_name, self.VENDOR, self.COLLECTOR_TYPE)
        result.start_time = datetime.now()

        try:
            self.logger.info(f"Starting {self.COLLECTOR_TYPE} collection")

            if not self.authenticate():
                raise RuntimeError(self._failure_reason("Authentication failed"))

            data = self.collect()
            if not data:
                raise RuntimeError("No data returned from collect()")

            # Apply configurable severity overrides to alert messages BEFORE save
            # so both the stored severity and Datadog/Teams paging reflect them
            # (e.g. Pure reports a controller reboot as warning; team wants critical).
            if self.COLLECTOR_TYPE == "alerts" and isinstance(data, dict) and data.get("messages"):
                try:
                    from app.collectors.alert_utils import apply_severity_overrides
                    n = apply_severity_overrides(data["messages"])
                    if n:
                        self.logger.info(f"applied severity override to {n} alert(s)")
                except Exception as e:
                    self.logger.warning(f"severity override failed (non-fatal): {e}")

            if not self._save_with_retry(data, result):
                raise RuntimeError("save() returned False")

            # Unified hardware health (health_rules.py) — one supplementary write
            # for every vendor, so no vendor's upsert has to thread it through.
            if self.COLLECTOR_TYPE == "metrics" and isinstance(data, dict) and "health_state" in data:
                self._write_health(data)
            # Hardware inventory (hardware_rules.py) for the array wireframe.
            if self.COLLECTOR_TYPE == "metrics" and isinstance(data, dict) and data.get("hardware"):
                self._write_hardware(data)

            # Dual-write to SQLite cache (non-fatal)
            try:
                self._write_to_cache(data)
            except Exception as ce:
                self.logger.debug(f"SQLite cache write skipped: {ce}")

            result.success = True
            stale = self._stale_reasons(data)
            if stale:
                result.warnings.extend(stale)
                self.logger.warning(f"Collection stale — {'; '.join(stale)}")
            else:
                self.logger.info(
                    f"Collection complete — {result.records_saved} records saved"
                )

        except Exception as e:
            msg = str(e)
            result.errors.append(msg)
            self.logger.error(f"Collection failed: {msg}", exc_info=True)

        finally:
            self.disconnect()
            result.end_time = datetime.now()

        return result
