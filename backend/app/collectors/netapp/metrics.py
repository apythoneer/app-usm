"""
NetApp ONTAP Metrics Collector
Collects performance + capacity metrics from ONTAP REST API.
Saves to metrics_current + metrics_history (same tables as Pure).
Auto-registered with CollectorRegistry.
"""

import logging
from datetime import datetime
from typing import Any, Dict

from app.collectors.base import BaseCollector, CollectorResult
from app.collectors.registry import CollectorRegistry
from app.collectors.netapp.client import NetAppClient
from app.collectors.health_rules import ontap_health
from app.collectors.hardware_rules import ontap_inventory, ontap_licenses
from app.db.session import get_db_cursor, update_extended_metrics
from app.core.config import get_settings
from app.schemas.array import ArrayConfig

logger = logging.getLogger("usm.netapp.metrics")
settings = get_settings()
SCHEMA = settings.db_schema


@CollectorRegistry.register("netapp", "metrics")
class NetAppMetricsCollector(BaseCollector):
    VENDOR = "netapp"
    COLLECTOR_TYPE = "metrics"

    def __init__(self, array_config: ArrayConfig):
        super().__init__(array_config)
        cred_key = array_config.cred_key
        if not cred_key:
            raise ValueError(f"NetApp array '{array_config.name}' has no cred_key configured")
        self.client = NetAppClient(
            array_config.name, cred_key,
            fqdn=array_config.array_fqdn, mgmt_ip=array_config.mgmt_ip,
        )


    def authenticate(self) -> bool:
        return self.client.authenticate()

    def collect(self) -> Dict[str, Any]:
        metrics: Dict[str, Any] = {
            "array_name": self.array_name,
            "vendor": "netapp",
            "collected_at": datetime.now().isoformat(),
        }

        # Cluster info — version + name + UUID
        data = self.client.get("cluster")
        if data:
            ver = data.get("version", {})
            full_ver = ver.get("full", "")
            metrics["purity_version"] = full_ver[:50] if full_ver else ""  # column is NVARCHAR(50)
            # The cluster UUID identifies the CLUSTER behind this array identity.
            # An AFF-A400 cluster is registered three times (cluster-mgmt name +
            # both node names from DimStorageFinance) and every identity reads the
            # same cluster-wide data; services/fleet_scope.py counts one identity
            # per UUID. Stored in the hardware-inventory document (below), which
            # the API already reads per array — no schema change needed.
            metrics["cluster_uuid"] = data.get("uuid")
            metrics["cluster_name"] = data.get("name")

        # Cluster performance metrics — use cluster-level metric embedded in /cluster
        data = self.client.get("cluster", params={"fields": "metric"})
        if data:
            metric = data.get("metric", {})
            if metric:
                iops = metric.get("iops", {})
                latency = metric.get("latency", {})
                throughput = metric.get("throughput", {})
                metrics["read_iops"] = iops.get("read", 0)
                metrics["write_iops"] = iops.get("write", 0)
                # ONTAP latency is in microseconds already
                metrics["read_latency_us"] = latency.get("read", 0)
                metrics["write_latency_us"] = latency.get("write", 0)
                metrics["read_bandwidth"] = throughput.get("read", 0)
                metrics["write_bandwidth"] = throughput.get("write", 0)

        # Controller load — node CPU utilization. ONTAP exposes cumulative
        # processor_utilization_raw/base counters; instantaneous CPU% is the delta
        # between two samples ~1s apart, averaged across nodes.
        try:
            import time as _t

            def _sample():
                r = self.client.get(
                    "cluster/nodes",
                    params={"fields": "statistics.processor_utilization_raw,statistics.processor_utilization_base"},
                )
                return [(n.get("statistics", {}) or {}) for n in (r or {}).get("records", [])]

            s1 = _sample()
            _t.sleep(1)
            s2 = _sample()
            loads = []
            for a, b in zip(s1, s2):
                dr = (b.get("processor_utilization_raw", 0) or 0) - (a.get("processor_utilization_raw", 0) or 0)
                db = (b.get("processor_utilization_base", 0) or 0) - (a.get("processor_utilization_base", 0) or 0)
                if db > 0:
                    loads.append(max(0.0, min(100.0, dr / db * 100.0)))
            if loads:
                metrics["controller_load"] = round(sum(loads) / len(loads), 1)
        except Exception as e:
            logger.debug(f"[{self.array_name}] controller-load sample failed: {e}")

        # NIC utilization — busiest physical ethernet port, as % of its link speed.
        # Two samples of the cumulative throughput_raw byte counters; the rate uses
        # the counters' own statistics.timestamp (they don't tick every second).
        # ONTAP reports `speed` in Mb/s, so a port moves speed * 1e6 / 8 bytes/s per
        # direction (the old code divided bytes/s by speed/8 as if speed were bit/s,
        # ~1e6x too high). Ports are keyed by node AND name: every node has an e0a.
        try:
            import time as _t

            def _psample():
                r = self.client.get("network/ethernet/ports", params={
                    "fields": "name,node.name,speed,statistics", "max_records": "5000"})
                out = {}
                for p in (r or {}).get("records", []):
                    st = p.get("statistics", {}) or {}
                    tp = st.get("throughput_raw", {}) or {}
                    key = ((p.get("node") or {}).get("name"), p.get("name"))
                    out[key] = (p.get("speed") or 0, tp.get("read"), tp.get("write"),
                                tp.get("total"), _ts(st.get("timestamp")))
                return out

            def _ts(v):
                try:
                    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
                except (TypeError, ValueError):
                    return None

            t0 = _t.monotonic()
            a = _psample()
            _t.sleep(2)
            b = _psample()
            wall = _t.monotonic() - t0
            utils = []
            for key, (speed, rd_a, wr_a, tot_a, ts_a) in a.items():
                if key not in b or not speed:
                    continue
                _, rd_b, wr_b, tot_b, ts_b = b[key]
                secs = (ts_b - ts_a) if (ts_a and ts_b) else wall
                if not secs or secs <= 0:
                    continue  # counters not refreshed between samples
                if None not in (rd_a, rd_b, wr_a, wr_b):
                    moved = max(rd_b - rd_a, wr_b - wr_a)      # busier direction
                elif None not in (tot_a, tot_b):
                    moved = tot_b - tot_a
                else:
                    continue
                if moved < 0:
                    continue  # counter reset
                link_bytes_per_s = speed * 1_000_000 / 8.0
                utils.append(min(100.0, (moved / secs) / link_bytes_per_s * 100.0))
            if utils:
                metrics["nic_util_pct"] = round(max(utils), 1)
        except Exception as e:
            logger.debug(f"[{self.array_name}] nic-util sample failed: {e}")

        # Capacity — sum all aggregates
        aggs = self.client.get_all("storage/aggregates", params={
            "fields": "space",
        })
        if aggs:
            total = 0
            used = 0
            for agg in aggs:
                space = agg.get("space", {})
                block = space.get("block_storage", {})
                # Try block_storage first (newer ONTAP), fall back to top-level space
                agg_size = block.get("size") or space.get("size", 0)
                agg_used = block.get("used") or space.get("used", 0)
                total += agg_size or 0
                used += agg_used or 0
            metrics["capacity_total"] = total
            metrics["capacity_used"] = used
            metrics["capacity_used_pct"] = round(used / total * 100, 2) if total else 0

        # Data reduction — aggregate storage efficiency WITHOUT snapshots and
        # clones (dedupe + compression + compaction of the active file system).
        # `space.efficiency.ratio` includes snapshot/FlexClone "savings" and showed
        # 14-28:1. Combine aggregates by logical used, i.e. sum(logical) /
        # sum(logical / ratio) = total logical / total physical — not an unweighted
        # mean of per-aggregate ratios. Left unset (NULL) when ONTAP doesn't report it.
        if aggs:
            logical = physical = 0.0
            for agg in aggs:
                eff = (agg.get("space", {}) or {}).get("efficiency_without_snapshots", {}) or {}
                try:
                    ratio = float(eff.get("ratio") or 0)
                    lu = float(eff.get("logical_used") or 0)
                except (TypeError, ValueError):
                    continue
                if ratio > 0 and lu > 0:
                    logical += lu
                    physical += lu / ratio
            if physical > 0:
                metrics["data_reduction"] = round(logical / physical, 2)

        # Nodes — state, controller FRUs (temp/fans/PSUs) and uptime in one call.
        # /api/cluster/nodes returns only name/uuid unless `fields` is given (the
        # old call omitted it, so node health was never actually read). If an
        # older ONTAP rejects a controller.* field, retry with the core fields.
        nodes = self.client.get("cluster/nodes", params={"fields": (
            "name,model,state,uptime,controller.over_temperature,"
            "controller.failed_fan,controller.failed_power_supply,controller.frus")})
        if nodes is None:
            nodes = self.client.get("cluster/nodes", params={"fields": "name,model,state,uptime"})
        uptimes = [int(n["uptime"]) for n in (nodes or {}).get("records", []) if n.get("uptime")]
        if uptimes:
            # Minimum node uptime = cluster uptime (most recent reboot)
            uptime_secs = min(uptimes)
            metrics["uptime_seconds"] = uptime_secs
            metrics["uptime_str"] = f"{uptime_secs // 86400}d {(uptime_secs % 86400) // 3600}h"

        # Every disk once — feeds both the broken-disk health check and the
        # shelf/bay inventory (bay + shelf.uid place it in the wireframe).
        disks = self.client.get("storage/disks", params={
            "fields": "name,state,container_type,type,model,usable_size,bay,shelf.uid,home_node.name",
            "max_records": "10000"})

        # Hardware health — the checks NetApp Harvest's health plugin runs. Node
        # `health` only exists via the private CLI passthrough. Each call is
        # independent: a failed/unsupported one is skipped, not treated as healthy.
        state, detail = ontap_health(
            node_health=self.client.get("private/cli/node", params={"fields": "health"}),
            nodes=nodes,
            broken_disks=disks,
            shelves=self.client.get("private/cli/storage/shelf", params={
                "fields": "error_type,error_severity,error_text"}),
            failover=self.client.get("private/cli/storage/failover", params={
                "fields": "possible,partner_name,state_description,mode"}),
            support_alerts=self.client.get("private/support/alerts", params={"suppress": "false"}),
        )
        metrics["health_state"] = state
        metrics["health_detail"] = detail
        metrics["array_status"] = metrics["controller_status"] = state or "unknown"

        # Hardware inventory for the wireframe: nodes + FRUs + ports, shelves + bays.
        metrics["hardware"] = ontap_inventory(
            nodes=nodes,
            disks=disks,
            shelves=self.client.get("storage/shelves", params={
                "fields": "uid,name,id,model,state,module_type,bays,frus"}),
            eth_ports=self.client.get("network/ethernet/ports", params={
                "fields": "name,node.name,state,speed,enabled,type", "max_records": "5000"}),
            fc_ports=self.client.get("network/fc/ports", params={
                "fields": "name,node.name,state,speed,enabled,physical_protocol", "max_records": "5000"}),
        )
        if metrics.get("cluster_uuid") and isinstance(metrics["hardware"], dict):
            metrics["hardware"]["cluster"] = {"uuid": metrics["cluster_uuid"],
                                              "name": metrics.get("cluster_name")}
        # Licence packages and terms (the CVO licence end date lives here; the platform
        # tables drop it). A failed call leaves the key out rather than storing [].
        lic = self.client.get("cluster/licensing/licenses", params={
            "fields": "name,scope,state,licenses", "max_records": "200"})
        if lic is not None and isinstance(metrics["hardware"], dict):
            metrics["hardware"]["licenses"] = ontap_licenses(lic)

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
                # Upsert metrics_current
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
                            read_bandwidth=?, write_bandwidth=?, controller_load=?,
                            capacity_total=?, capacity_used=?, capacity_used_pct=?,
                            data_reduction=?,
                            array_status=?, controller_status=?,
                            uptime_seconds=?, uptime_str=?, last_reboot=?,
                            collected_at=?
                        WHERE array_name=?""",
                        (
                            "netapp",
                            data.get("purity_version", ""),
                            data.get("read_iops", 0), data.get("write_iops", 0),
                            data.get("read_latency_us", 0), data.get("write_latency_us", 0),
                            data.get("read_bandwidth", 0), data.get("write_bandwidth", 0),
                            data.get("controller_load"),
                            data.get("capacity_total", 0), data.get("capacity_used", 0),
                            data.get("capacity_used_pct", 0),
                            data.get("data_reduction"),
                            data.get("array_status", "unknown"),
                            data.get("controller_status", "unknown"),
                            data.get("uptime_seconds"), data.get("uptime_str"),
                            data.get("last_reboot"),
                            data["collected_at"], array_name,
                        ),
                    )
                else:
                    cursor.execute(
                        f"""INSERT INTO {SCHEMA}.metrics_current (
                            array_name, vendor, purity_version, read_iops, write_iops,
                            read_latency_us, write_latency_us, read_bandwidth, write_bandwidth,
                            controller_load,
                            capacity_total, capacity_used, capacity_used_pct,
                            data_reduction,
                            array_status, controller_status,
                            uptime_seconds, uptime_str, last_reboot,
                            collected_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            array_name, "netapp",
                            data.get("purity_version", ""),
                            data.get("read_iops", 0), data.get("write_iops", 0),
                            data.get("read_latency_us", 0), data.get("write_latency_us", 0),
                            data.get("read_bandwidth", 0), data.get("write_bandwidth", 0),
                            data.get("controller_load"),
                            data.get("capacity_total", 0), data.get("capacity_used", 0),
                            data.get("capacity_used_pct", 0),
                            data.get("data_reduction"),
                            data.get("array_status", "unknown"),
                            data.get("controller_status", "unknown"),
                            data.get("uptime_seconds"), data.get("uptime_str"),
                            data.get("last_reboot"),
                            data["collected_at"],
                        ),
                    )

                # Append to history for time-series
                cursor.execute(
                    f"""INSERT INTO {SCHEMA}.metrics_history (
                        array_name, vendor, collected_at,
                        read_latency_us, write_latency_us, read_iops, write_iops,
                        read_bandwidth, write_bandwidth, controller_load, nic_util_pct,
                        capacity_total, capacity_used, capacity_used_pct, data_reduction
                    ) VALUES (?, 'netapp', GETDATE(), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        array_name,
                        data.get("read_latency_us", 0), data.get("write_latency_us", 0),
                        data.get("read_iops", 0), data.get("write_iops", 0),
                        data.get("read_bandwidth", 0), data.get("write_bandwidth", 0),
                        data.get("controller_load"), data.get("nic_util_pct"),
                        data.get("capacity_total", 0), data.get("capacity_used", 0),
                        data.get("capacity_used_pct", 0), data.get("data_reduction"),
                    ),
                )

                # Extended metrics onto metrics_current (supplementary upsert)
                update_extended_metrics(cursor, SCHEMA, array_name, data)

            result.records_saved = 2  # current + history
            return True
        except Exception as e:
            result.errors.append(str(e))
            logger.error(f"[{array_name}] save failed: {e}")
            return False

    def disconnect(self):
        self.client.disconnect()
