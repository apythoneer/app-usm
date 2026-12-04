"""
HPE 3Par / Primera / Alletra Metrics Collector
Collects performance + capacity metrics from WSAPI REST API.
Saves to metrics_current + metrics_history (same tables as Pure/NetApp).
Auto-registered with CollectorRegistry.
"""

import logging
from datetime import datetime
from typing import Any, Dict

from app.collectors.base import BaseCollector, CollectorResult
from app.collectors.registry import CollectorRegistry
from app.collectors.hpe.client import HPEClient
from app.collectors.health_rules import hpe_health
from app.collectors.hardware_rules import hpe_inventory
from app.db.session import get_db_cursor
from app.core.config import get_settings
from app.schemas.array import ArrayConfig

logger = logging.getLogger("usm.hpe.metrics")
settings = get_settings()
SCHEMA = settings.db_schema


@CollectorRegistry.register("hpe", "metrics")
class HPEMetricsCollector(BaseCollector):
    VENDOR = "hpe"
    COLLECTOR_TYPE = "metrics"

    def __init__(self, array_config: ArrayConfig):
        super().__init__(array_config)
        cred_key = array_config.cred_key
        if not cred_key:
            raise ValueError(f"HPE array '{array_config.name}' has no cred_key configured")
        self.client = HPEClient(
            array_name=array_config.name,
            cred_key=cred_key,
            fqdn=array_config.array_fqdn,
            model=array_config.model,
            mgmt_ip=array_config.mgmt_ip,
        )

    def authenticate(self) -> bool:
        return self.client.authenticate()

    def collect(self) -> Dict[str, Any]:
        metrics: Dict[str, Any] = {
            "array_name": self.array_name,
            "vendor": "hpe",
            "collected_at": datetime.now().isoformat(),
        }

        # System info — model, serial, firmware, capacity
        data = self.client.get("system")

        # Hardware health — WSAPI has no health rollup, so derive it: node
        # membership (onlineNodes vs clusterNodes), failed physical capacity
        # (failed drives) and port link states. The eventlog alerts are a 30-day
        # log, not current state, so they don't feed health.
        ports = self.client.get("ports")
        state, detail = hpe_health(system=data, ports=ports)
        metrics["health_state"] = state
        metrics["health_detail"] = detail
        metrics["array_status"] = metrics["controller_status"] = state or "unknown"
        # Hardware inventory for the wireframe: nodes + their ports, drive cages
        # from /disks (position "cage:magazine:disk"). WSAPI exposes no PSU/fan data.
        metrics["hardware"] = hpe_inventory(system=data, ports=ports, disks=self.client.get("disks"))

        if data:
            metrics["purity_version"] = data.get("systemVersion", "")

            # Capacity from system (MiB → bytes)
            total_mib = data.get("totalCapacityMiB", 0)
            alloc_mib = data.get("allocatedCapacityMiB", 0)
            free_mib = data.get("freeCapacityMiB", 0)
            if total_mib:
                metrics["capacity_total"] = int(total_mib * 1048576)  # MiB → bytes
                metrics["capacity_used"] = int(alloc_mib * 1048576)
                metrics["capacity_used_pct"] = round(alloc_mib / total_mib * 100, 2) if total_mib else 0

            # Node count for uptime tracking
            metrics["uptime_str"] = f"{data.get('totalNodes', 0)} nodes"

        # Performance — host-facing VLUN statistics from System Reporter, the same
        # basis as `statvlun`. `;groupby:node` makes the array aggregate per node,
        # so this is a handful of members rather than one per VLUN (26k on 09rw).
        # Values are per-second averages over the latest 5-min "hires" sample:
        # IO = IOPS, KBytes = KiB/s, serviceTimeMS = latency in ms.
        # (The old endpoints, attime/cachestats and attime/portstatisticsbyport,
        # return HTTP 501 on both 3PAR and Primera, so IOPS/latency were 0 fleet-wide.)
        metrics.update(self._performance())

        # Data reduction — the array's own capacity-efficiency figure from
        # /capacity (allCapacity.allocated.volumes.capacityEfficiency.dataReduction:
        # dedup x compression of written data). 0.0 there means "not applicable"
        # (3PAR without dedup/compression), so leave it NULL rather than inventing
        # a ratio. The old CPG totalMiB/rawTotalMiB was a RAID-overhead ratio
        # (0.35-0.83), not data reduction.
        metrics["data_reduction"] = self._data_reduction()

        return metrics

    def _performance(self) -> Dict[str, Any]:
        """IOPS / bandwidth / latency, or {} when System Reporter has no sample.

        Unknown values are left out (written as NULL), never 0: a 0 latency would
        drag every fleet average down and look like a real reading."""
        def _agg(members, select=lambda m: True):
            rows = [m for m in members or [] if select(m)]
            if not rows:
                return {}
            def tot(key, d):
                return sum(float((m.get(key) or {}).get(d) or 0) for m in rows)
            def wavg_us(d):
                ios = tot("IO", d)
                if ios <= 0:
                    return None
                ms = sum(float((m.get("serviceTimeMS") or {}).get(d) or 0)
                         * float((m.get("IO") or {}).get(d) or 0) for m in rows)
                return int(round(ms / ios * 1000))
            return {
                "read_iops": int(round(tot("IO", "read"))),
                "write_iops": int(round(tot("IO", "write"))),
                "read_bandwidth": int(tot("KBytes", "read") * 1024),
                "write_bandwidth": int(tot("KBytes", "write") * 1024),
                "read_latency_us": wavg_us("read"),
                "write_latency_us": wavg_us("write"),
            }

        vlun = self.client.get("systemreporter/attime/vlunstatistics/hires;groupby:node")
        out = _agg((vlun or {}).get("members"))
        if out:
            return out
        # Fallback: front-end (host) port statistics. Port type 1 = host FC,
        # 8 = iSCSI; disk (2), free (3) and RCIP (7) ports are back-end/replication
        # traffic and would double-count.
        ports = self.client.get("systemreporter/attime/portstatistics/hires")
        out = _agg((ports or {}).get("members"), lambda m: m.get("type") in (1, 8))
        if not out:
            logger.info(f"[{self.array_name}] no System Reporter performance sample — perf left NULL")
        return out

    def _data_reduction(self):
        cap = self.client.get("capacity") or {}
        eff = (((cap.get("allCapacity") or {}).get("allocated") or {})
               .get("volumes") or {}).get("capacityEfficiency") or {}
        try:
            ratio = float(eff.get("dataReduction") or 0)
        except (TypeError, ValueError):
            ratio = 0.0
        return round(ratio, 2) if ratio > 0 else None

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
                cursor.execute(
                    f"SELECT id FROM {SCHEMA}.metrics_current WHERE array_name = ?",
                    (array_name,),
                )
                existing = cursor.fetchone()

                if existing:
                    cursor.execute(
                        f"""UPDATE {SCHEMA}.metrics_current SET
                            vendor=?, purity_version=?, read_iops=?, write_iops=?,
                            read_latency_us=?, write_latency_us=?,
                            read_bandwidth=?, write_bandwidth=?,
                            capacity_total=?, capacity_used=?, capacity_used_pct=?,
                            data_reduction=?,
                            array_status=?, controller_status=?,
                            uptime_str=?,
                            collected_at=?
                        WHERE array_name=?""",
                        (
                            "hpe",
                            data.get("purity_version", ""),
                            data.get("read_iops"), data.get("write_iops"),
                            data.get("read_latency_us"), data.get("write_latency_us"),
                            data.get("read_bandwidth"), data.get("write_bandwidth"),
                            data.get("capacity_total", 0), data.get("capacity_used", 0),
                            data.get("capacity_used_pct", 0),
                            data.get("data_reduction"),
                            data.get("array_status", "unknown"),
                            data.get("controller_status", "unknown"),
                            data.get("uptime_str"),
                            data["collected_at"], array_name,
                        ),
                    )
                else:
                    cursor.execute(
                        f"""INSERT INTO {SCHEMA}.metrics_current (
                            array_name, vendor, purity_version, read_iops, write_iops,
                            read_latency_us, write_latency_us, read_bandwidth, write_bandwidth,
                            capacity_total, capacity_used, capacity_used_pct,
                            data_reduction,
                            array_status, controller_status,
                            uptime_str,
                            collected_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            array_name, "hpe",
                            data.get("purity_version", ""),
                            data.get("read_iops"), data.get("write_iops"),
                            data.get("read_latency_us"), data.get("write_latency_us"),
                            data.get("read_bandwidth"), data.get("write_bandwidth"),
                            data.get("capacity_total", 0), data.get("capacity_used", 0),
                            data.get("capacity_used_pct", 0),
                            data.get("data_reduction"),
                            data.get("array_status", "unknown"),
                            data.get("controller_status", "unknown"),
                            data.get("uptime_str"),
                            data["collected_at"],
                        ),
                    )

                # History
                cursor.execute(
                    f"""INSERT INTO {SCHEMA}.metrics_history (
                        array_name, vendor, collected_at,
                        read_latency_us, write_latency_us, read_iops, write_iops,
                        read_bandwidth, write_bandwidth,
                        capacity_total, capacity_used, capacity_used_pct, data_reduction
                    ) VALUES (?, 'hpe', GETDATE(), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        array_name,
                        data.get("read_latency_us"), data.get("write_latency_us"),
                        data.get("read_iops"), data.get("write_iops"),
                        data.get("read_bandwidth"), data.get("write_bandwidth"),
                        data.get("capacity_total", 0), data.get("capacity_used", 0),
                        data.get("capacity_used_pct", 0), data.get("data_reduction"),
                    ),
                )

            result.records_saved = 2
            return True
        except Exception as e:
            result.errors.append(str(e))
            logger.error(f"[{array_name}] save failed: {e}")
            return False

    def disconnect(self):
        self.client.disconnect()
