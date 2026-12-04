"""
Oracle ZFS Storage Appliance Metrics Collector
Collects capacity + performance from ZFS REST API.
Auto-registered with CollectorRegistry.
"""

import logging
from datetime import datetime
from typing import Any, Dict

from app.collectors.base import BaseCollector, CollectorResult
from app.collectors.registry import CollectorRegistry
from app.collectors.oracle.client import OracleZFSClient
from app.collectors.health_rules import oracle_health
from app.collectors.hardware_rules import oracle_inventory
from app.db.session import get_db_cursor
from app.core.config import get_settings
from app.schemas.array import ArrayConfig

logger = logging.getLogger("usm.oracle.metrics")
settings = get_settings()
SCHEMA = settings.db_schema


def pool_records(pools_list) -> list:
    """storage/v1/pools entries, flat or nested under 'pool'."""
    out = []
    for e in (pools_list or {}).get("pools") or []:
        if isinstance(e, dict):
            out.append(e["pool"] if isinstance(e.get("pool"), dict) else e)
    return out


def pool_capacity(pools_list, details: Dict[str, Any]) -> Dict[str, Any]:
    """Capacity of the pools THIS head serves.

    Each pool of a ZFSSA cluster is imported ('online') on exactly one head at a time
    and listed as 'exported' on the other, so counting online pools gives one
    accounting per cluster (a takeover moves the pool's capacity to the surviving
    head). Returns:
      {}                      the pool list or an online pool's detail didn't come
                              back: capacity unknown this cycle (save keeps last-known)
      capacity_* + standby    no pool is online here: the partner serves them all,
                              so this head reports 0 and is flagged standby (it used
                              to keep its last 437-547 TB forever, double-counting
                              the partner)
      capacity_*              the online pools' usage
    """
    pools = pool_records(pools_list)
    if not pools:
        return {}
    online = [p for p in pools if p.get("status") == "online"]
    if not online:
        peers = sorted({p.get("peer") or p.get("owner") or "" for p in pools} - {""})
        names = ", ".join(sorted(p.get("name") or "?" for p in pools))
        return {
            "capacity_total": 0, "capacity_used": 0,
            "capacity_used_pct": None, "data_reduction": None,
            "standby": True,
            "standby_detail": (f"standby: pools {names} served by "
                               f"{', '.join(peers) or 'the cluster peer'}")[:250],
        }
    total = used = 0
    comp, n = 0.0, 0
    for p in online:
        d = (details.get(p.get("name")) or {}).get("pool")
        if not isinstance(d, dict):
            return {}   # partial: don't under-report
        usage = d.get("usage") or {}
        total += usage.get("total", 0) or 0
        used += usage.get("used", 0) or 0
        c = usage.get("compression")
        if c:
            comp += c
            n += 1
    if not total:
        return {}
    out = {
        "capacity_total": total, "capacity_used": used,
        "capacity_used_pct": round(used / total * 100, 2),
    }
    if n:
        out["data_reduction"] = round(comp / n, 2)
    return out


@CollectorRegistry.register("oracle", "metrics")
class OracleMetricsCollector(BaseCollector):
    VENDOR = "oracle"
    COLLECTOR_TYPE = "metrics"

    def __init__(self, array_config: ArrayConfig):
        super().__init__(array_config)
        cred_key = array_config.cred_key
        if not cred_key:
            raise ValueError(f"Oracle array '{array_config.name}' has no cred_key")
        self.client = OracleZFSClient(
            array_name=array_config.name, cred_key=cred_key,
            fqdn=array_config.array_fqdn, mgmt_ip=array_config.mgmt_ip,
        )

    def authenticate(self) -> bool:
        return self.client.authenticate()

    def collect(self) -> Dict[str, Any]:
        metrics: Dict[str, Any] = {
            "array_name": self.array_name, "vendor": "oracle",
            "collected_at": datetime.now().isoformat(),
        }

        # System version
        ver = self.client.get("system/v1/version")
        if ver and ver.get("version"):
            v = ver["version"]
            metrics["purity_version"] = v.get("version", "")
            # Boot time for uptime
            boot = v.get("boot_time", "")
            if boot:
                metrics["last_reboot"] = boot

        # Storage pools — list first, then get each pool's detail for usage
        pools_list = self.client.get("storage/v1/pools")
        details = {}
        for p in pool_records(pools_list):
            if p.get("status") == "online" and p.get("name"):
                details[p["name"]] = self.client.get(f"storage/v1/pools/{p['name']}")
        metrics.update(pool_capacity(pools_list, details))

        # Hardware health — active problems (the appliance's fault-management
        # engine; problems clear on repair), faulted chassis, cluster takeover
        # state, and pool state (the capacity loop above skips non-online pools,
        # so a degraded/faulted pool would otherwise never surface).
        chassis = self.client.get("hardware/v1/chassis")
        state, detail = oracle_health(
            problems=self.client.get("problem/v1/problems"),
            chassis=chassis,
            cluster=self.client.get("hardware/v1/cluster"),
            pools=pools_list,
        )
        metrics["health_state"] = state
        metrics["health_detail"] = detail
        metrics["array_status"] = metrics["controller_status"] = state or "unknown"
        if metrics.get("standby"):
            # Clustered head whose pools are all served by its partner: no capacity
            # of its own (the partner reports it). Flag it instead of a fault.
            metrics["controller_status"] = "standby"
            metrics["health_detail"] = "; ".join(
                x for x in (metrics.get("standby_detail"), detail) if x)

        # Hardware inventory for the wireframe: each chassis' detail (head: CPUs,
        # DIMMs, PSUs, fans, PCIe slots, system disks; shelves: disks, PSUs, fans,
        # IOMs) plus the head's NICs. Capped so a huge shelf count can't stall a cycle.
        details = []
        for ch in ((chassis or {}).get("chassis") or (chassis or {}).get("hardware") or [])[:24]:
            href = (ch.get("href") or "").replace("/api/", "", 1)
            if href:
                d = self.client.get(href)
                if d:
                    details.append(d)
        metrics["hardware"] = oracle_inventory(chassis_details=details,
                                               devices=self.client.get("network/v1/devices"))

        return metrics

    def save(self, data: Dict[str, Any], result: CollectorResult) -> bool:
        # Fail-safe: collect() only sets capacity_total when the capacity fetch
        # succeeded, so a missing value means this cycle's capacity call failed.
        # Writing it would default to 0 — zeroing metrics_current AND appending a
        # 0 cliff to metrics_history that corrupts capacity/projection data. Keep
        # last-known values instead (mirrors the volumes empty-collect guard).
        if data.get("capacity_total") is None:
            self.logger.warning(
                f"[{data.get('array_name')}] capacity unavailable this cycle — "
                f"keeping last-known metrics (skipped write to avoid a zero cliff)"
            )
            return True
        array_name = data["array_name"]
        try:
            with get_db_cursor() as cursor:
                cursor.execute(f"SELECT id FROM {SCHEMA}.metrics_current WHERE array_name = ?", (array_name,))
                existing = cursor.fetchone()

                if existing:
                    cursor.execute(
                        f"""UPDATE {SCHEMA}.metrics_current SET
                            vendor=?, purity_version=?, capacity_total=?, capacity_used=?,
                            capacity_used_pct=?, data_reduction=?,
                            array_status=?, controller_status=?, collected_at=?
                        WHERE array_name=?""",
                        ("oracle", data.get("purity_version",""),
                         data.get("capacity_total",0), data.get("capacity_used",0),
                         data.get("capacity_used_pct",0), data.get("data_reduction",1),
                         data.get("array_status","unknown"), data.get("controller_status","unknown"),
                         data["collected_at"], array_name),
                    )
                else:
                    cursor.execute(
                        f"""INSERT INTO {SCHEMA}.metrics_current (
                            array_name, vendor, purity_version, capacity_total, capacity_used,
                            capacity_used_pct, data_reduction, array_status, controller_status, collected_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (array_name, "oracle", data.get("purity_version",""),
                         data.get("capacity_total",0), data.get("capacity_used",0),
                         data.get("capacity_used_pct",0), data.get("data_reduction",1),
                         data.get("array_status","unknown"), data.get("controller_status","unknown"),
                         data["collected_at"]),
                    )

                cursor.execute(
                    f"""INSERT INTO {SCHEMA}.metrics_history (
                        array_name, vendor, collected_at, capacity_total, capacity_used,
                        capacity_used_pct, data_reduction
                    ) VALUES (?, 'oracle', GETDATE(), ?, ?, ?, ?)""",
                    (array_name, data.get("capacity_total",0), data.get("capacity_used",0),
                     data.get("capacity_used_pct",0), data.get("data_reduction",1)),
                )

            result.records_saved = 2
            return True
        except Exception as e:
            result.errors.append(str(e))
            logger.error(f"[{array_name}] save failed: {e}")
            return False

    def disconnect(self):
        self.client.disconnect()
