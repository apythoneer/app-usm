"""
Hitachi VSP Metrics Collector — capacity + system info from Configuration Manager REST API.
Auto-registered with CollectorRegistry.
"""

import logging
from datetime import datetime
from typing import Any, Dict

from app.collectors.base import BaseCollector, CollectorResult
from app.collectors.registry import CollectorRegistry
from app.collectors.hitachi.client import HitachiVSPClient
from app.collectors.health_rules import hitachi_health
from app.collectors.hardware_rules import hitachi_inventory
from app.db.session import get_db_cursor
from app.core.config import get_settings
from app.schemas.array import ArrayConfig

logger = logging.getLogger("usm.hitachi.metrics")
settings = get_settings()
SCHEMA = settings.db_schema

# VSP Configuration Manager REST API returns pool capacity in MB
POOL_CAP_UNIT = 1024 * 1024  # MB → bytes


def _ratio_from_rate(rate) -> float:
    """VSP reduction *rates* are the percent of capacity saved (50 = half saved),
    i.e. a 100 / (100 - rate) : 1 ratio."""
    try:
        r = float(rate)
    except (TypeError, ValueError):
        return 0.0
    return 100.0 / (100.0 - r) if 0 < r < 100 else 0.0


def pool_capacity(pools) -> Dict[str, Any]:
    """Fleet capacity from the VSP pools list (capacities in MB).

    used = totalPoolCapacity - availableVolumeCapacity. The old
    total x usedCapacityRate / 100 used an INTEGER percent, so it was off by up to
    0.5 % of the pool (about 4 TB on an 800 TB F900 pool).

    Data reduction = logical used / physical used. On FMD (accelerated compression)
    pools the pool capacity is the expanded logical size and totalPhysicalCapacity /
    availablePhysicalVolumeCapacity are the flash behind it. dataReductionRate (the
    old source) is the software-dedupe rate and is 0 on these pools, so the ratio was
    always 1.0. Probe HVDNP5409 2026-12-03: logical used 361,118,352 MB over physical
    used 179,604,306 MB = 2.01:1, matching its compressionRate of 50 %.
    """
    total_mb = used_mb = 0
    log_used_mb = phys_used_mb = 0
    rate_ratios = []
    for pool in pools or []:
        total = pool.get("totalPoolCapacity")
        if not isinstance(total, (int, float)) or total <= 0:
            continue
        avail = pool.get("availableVolumeCapacity")
        if isinstance(avail, (int, float)) and 0 <= avail <= total:
            used = total - avail
        else:
            used = total * float(pool.get("usedCapacityRate") or 0) / 100.0
        total_mb += total
        used_mb += used
        p_total = pool.get("totalPhysicalCapacity")
        p_avail = pool.get("availablePhysicalVolumeCapacity")
        if (isinstance(p_total, (int, float)) and isinstance(p_avail, (int, float))
                and 0 <= p_avail < p_total and used > 0):
            log_used_mb += used
            phys_used_mb += p_total - p_avail
        else:
            r = (_ratio_from_rate(pool.get("dataReductionRate"))
                 or _ratio_from_rate(pool.get("dataReductionAccelerateCompRate"))
                 or _ratio_from_rate(pool.get("compressionRate")))
            if r:
                rate_ratios.append(r)
    if not total_mb:
        return {}
    out: Dict[str, Any] = {
        "capacity_total": int(total_mb * POOL_CAP_UNIT),
        "capacity_used": int(used_mb * POOL_CAP_UNIT),
        "capacity_used_pct": round(used_mb / total_mb * 100, 2),
    }
    if phys_used_mb > 0:
        out["data_reduction"] = round(max(log_used_mb / phys_used_mb, 1.0), 2)
    elif rate_ratios:
        out["data_reduction"] = round(sum(rate_ratios) / len(rate_ratios), 2)
    return out


@CollectorRegistry.register("hitachi", "metrics")
class HitachiMetricsCollector(BaseCollector):
    VENDOR = "hitachi"
    COLLECTOR_TYPE = "metrics"

    def __init__(self, array_config: ArrayConfig):
        super().__init__(array_config)
        cred_key = array_config.cred_key
        if not cred_key:
            raise ValueError(f"Hitachi array '{array_config.name}' has no cred_key")
        self.client = HitachiVSPClient(
            array_name=array_config.name, cred_key=cred_key,
            fqdn=array_config.array_fqdn, mgmt_ip=array_config.mgmt_ip,
        )

    def authenticate(self) -> bool:
        return self.client.authenticate()

    def collect(self) -> Dict[str, Any]:
        metrics: Dict[str, Any] = {
            "array_name": self.array_name, "vendor": "hitachi",
            "collected_at": datetime.now().isoformat(),
        }

        # Storage system info
        storages = self.client.get("", timeout=15)
        # The base storages endpoint returns the storage info when accessed directly
        # Actually we need to get it from the parent
        info_resp = self.client.session.get(
            f"{self.client.base_url}/storages/{self.client.storage_device_id}",
            timeout=15,
        )
        if info_resp and info_resp.status_code == 200:
            info = info_resp.json()
            metrics["purity_version"] = info.get("firmwareVersion", info.get("dkcMicroVersion", ""))
            metrics["serial"] = str(info.get("serialNumber", ""))
            metrics["model"] = info.get("model", "")

        # Hardware health — GET .../storages/{id}/components/instance (documented
        # for VSP E / Gx00 / Fx00 incl. F900): live status of controllers, cache,
        # boards, SFPs, backup modules/batteries, fans, power supplies and every
        # drive. The SIM alerts endpoint is a historical log (no resolved field),
        # so it does not feed health.
        components = self.client.get("components/instance", timeout=30)
        state, detail = hitachi_health(components)
        metrics["health_state"] = state
        metrics["health_detail"] = detail
        metrics["array_status"] = metrics["controller_status"] = state or "unknown"
        # Hardware inventory for the wireframe (same payload — no extra call)
        metrics["hardware"] = hitachi_inventory(components)

        # Pool capacity — aggregate all pools
        pools_resp = self.client.get("pools", timeout=30)
        if pools_resp and pools_resp.get("data"):
            cap = pool_capacity(pools_resp["data"])
            if cap:
                metrics.update(cap)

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
                        ("hitachi", data.get("purity_version", ""),
                         data.get("capacity_total", 0), data.get("capacity_used", 0),
                         data.get("capacity_used_pct", 0), data.get("data_reduction", 1),
                         data.get("array_status", "unknown"), data.get("controller_status", "unknown"),
                         data["collected_at"], array_name),
                    )
                else:
                    cursor.execute(
                        f"""INSERT INTO {SCHEMA}.metrics_current (
                            array_name, vendor, purity_version, capacity_total, capacity_used,
                            capacity_used_pct, data_reduction, array_status, controller_status, collected_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (array_name, "hitachi", data.get("purity_version", ""),
                         data.get("capacity_total", 0), data.get("capacity_used", 0),
                         data.get("capacity_used_pct", 0), data.get("data_reduction", 1),
                         data.get("array_status", "unknown"), data.get("controller_status", "unknown"),
                         data["collected_at"]),
                    )

                cursor.execute(
                    f"""INSERT INTO {SCHEMA}.metrics_history (
                        array_name, vendor, collected_at, capacity_total, capacity_used,
                        capacity_used_pct, data_reduction
                    ) VALUES (?, 'hitachi', GETDATE(), ?, ?, ?, ?)""",
                    (array_name, data.get("capacity_total", 0), data.get("capacity_used", 0),
                     data.get("capacity_used_pct", 0), data.get("data_reduction", 1)),
                )

            result.records_saved = 2
            return True
        except Exception as e:
            result.errors.append(str(e))
            logger.error(f"[{array_name}] save failed: {e}")
            return False

    def disconnect(self):
        self.client.disconnect()
