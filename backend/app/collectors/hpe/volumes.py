"""
HPE 3Par / Primera / Alletra Volumes Collector
Collects volume + host inventory from WSAPI REST API.
Saves to volumes_cache + hosts_cache (same tables as Pure/NetApp).
Auto-registered with CollectorRegistry.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.collectors.base import BaseCollector, CollectorResult
from app.collectors.registry import CollectorRegistry
from app.collectors.hpe.client import HPEClient
from app.db.session import get_fast_cursor, snapshot_volume_history, would_shrink_below

from app.core.config import get_settings

from app.schemas.array import ArrayConfig

logger = logging.getLogger("usm.hpe.volumes")
settings = get_settings()
SCHEMA = settings.db_schema
MIB = 1048576


def is_system_volume(v: dict) -> bool:
    """WSAPI lists the array's own volumes (.srdata, .mgmtdata, .shared.*) next to
    the user's; they are not provisioned storage, so they're not inventory."""
    name = v.get("name") or ""
    return name.startswith(".") or bool((v.get("policies") or {}).get("system"))


def _created_iso(v: dict) -> str:
    iso = v.get("creationTime8601")
    if iso:
        return str(iso)[:50]
    sec = v.get("creationTimeSec")
    if isinstance(sec, (int, float)) and sec > 0:
        return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return ""


def volume_row(v: dict, array_name: str, now: str = "") -> Optional[dict]:
    """One WSAPI volume -> a volumes_cache row (None for system volumes)."""
    name = v.get("name", "")
    if not name or is_system_volume(v):
        return None
    size_mib = v.get("sizeMiB", 0) or 0
    usr_used = (v.get("userSpace") or {}).get("usedMiB", 0) or 0
    snap_mib = (v.get("snapshotSpace") or {}).get("usedMiB")
    return {
        "array_name": array_name,
        "vendor": "hpe",
        "volume_name": name,
        "size": int(size_mib * MIB),
        "used": int(usr_used * MIB),
        "serial": str(v.get("wwn", "")),
        "created": _created_iso(v),
        "data_reduction": v.get("compressionRatio", 1.0),
        # snapshot SPACE in bytes, like every other vendor's `snapshots` column
        "snapshots": int(snap_mib * MIB) if isinstance(snap_mib, (int, float)) else None,
        "hosts": [],
        "host_groups": [],
        "last_updated": now,
    }


@CollectorRegistry.register("hpe", "volumes")
class HPEVolumesCollector(BaseCollector):
    VENDOR = "hpe"
    COLLECTOR_TYPE = "volumes"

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
        now = datetime.now().isoformat()
        data: Dict[str, Any] = {"volumes": {}, "hosts": {}}

        # Volumes
        vol_data = self.client.get("volumes")
        if vol_data and vol_data.get("members"):
            for v in vol_data["members"]:
                vol = volume_row(v, self.array_name, now)
                if vol:
                    data["volumes"][vol["volume_name"]] = vol

        # VLUNs — map volumes to hosts
        vlun_data = self.client.get("vluns")
        if vlun_data and vlun_data.get("members"):
            for vlun in vlun_data["members"]:
                vol_name = vlun.get("volumeName", "")
                host_name = vlun.get("hostname", "")
                if vol_name and host_name and vol_name in data["volumes"]:
                    if host_name not in data["volumes"][vol_name]["hosts"]:
                        data["volumes"][vol_name]["hosts"].append(host_name)

        # Host sets (fetch early so we can use in host-volume mapping)
        hset_data = self.client.get("hostsets")

        # Hosts
        host_data = self.client.get("hosts")
        if host_data and host_data.get("members"):
            for h in host_data["members"]:
                name = h.get("name", "")
                if not name:
                    continue
                # Get initiators
                fcwwns = []
                iscsi_names = []
                for path in h.get("FCPaths", []):
                    wwn = path.get("wwn", "")
                    if wwn:
                        fcwwns.append(wwn)
                for path in h.get("iSCSIPaths", []):
                    iqn = path.get("name", "")
                    if iqn:
                        iscsi_names.append(iqn)

                # Find volumes for this host from VLUNs
                # Check both direct host VLUNs and host-set VLUNs
                host_vols = []
                host_set_name = None
                if vlun_data and vlun_data.get("members"):
                    for vlun in vlun_data["members"]:
                        vlun_host = vlun.get("hostname", "")
                        if vlun_host == name:
                            vn = vlun.get("volumeName", "")
                            if vn and vn not in host_vols:
                                host_vols.append(vn)

                # Also find VLUNs mapped via host sets
                if hset_data and hset_data.get("members"):
                    for hs in hset_data["members"]:
                        if name in (hs.get("setmembers") or []):
                            host_set_name = hs.get("name", "")
                            break
                if host_set_name and vlun_data and vlun_data.get("members"):
                    for vlun in vlun_data["members"]:
                        if vlun.get("hostname") == host_set_name:
                            vn = vlun.get("volumeName", "")
                            if vn and vn not in host_vols:
                                host_vols.append(vn)

                data["hosts"][name] = {
                    "array_name": self.array_name,
                    "vendor": "hpe",
                    "host_name": name,
                    "wwn": ",".join(fcwwns) if fcwwns else None,
                    "iqn": ",".join(iscsi_names) if iscsi_names else None,
                    "host_group": None,
                    "volumes": json.dumps(host_vols) if host_vols else None,
                    "last_updated": now,
                }

        # Apply host set memberships (host groups)
        if hset_data and hset_data.get("members"):
            for hs in hset_data["members"]:
                hs_name = hs.get("name", "")
                members = hs.get("setmembers", [])
                for member in members:
                    if member in data["hosts"]:
                        data["hosts"][member]["host_group"] = hs_name

        logger.info(f"[{self.array_name}] {len(data['volumes'])} volumes, {len(data['hosts'])} hosts collected")
        return data

    def save(self, data: Dict[str, Any], result: CollectorResult) -> bool:
        volumes = data.get("volumes", {})
        hosts = data.get("hosts", {})

        # Guard: keep existing data when collection returned nothing
        if not volumes and not hosts:
            logger.warning(f"[{self.array_name}] No volumes/hosts collected — keeping existing data")
            return True

        try:
            min_ratio = settings.collect_shrink_min_ratio
            # Batched delete-then-insert via fast_executemany (was per-row INSERT loop)
            with get_fast_cursor() as cursor:
                # Partial-collection guard: refuse to replace the array's inventory
                # with a collapsed set (a partial/failed collect), preserving data.
                if volumes:
                    blocked, existing = would_shrink_below(
                        cursor, f"{SCHEMA}.volumes_cache", self.array_name,
                        len(volumes), min_ratio,
                    )
                    if blocked:
                        logger.error(
                            f"[{self.array_name}] Refusing to replace {existing} volumes "
                            f"with only {len(volumes)} — partial/failed collection. "
                            f"Keeping existing data."
                        )
                        result.errors.append(f"partial collect: {len(volumes)} of ~{existing} volumes")
                        return False
                if volumes:
                    cursor.execute(f"DELETE FROM {SCHEMA}.volumes_cache WHERE array_name=?", (self.array_name,))
                    vol_params = [
                        (v["array_name"], "hpe", v["volume_name"],
                         v["size"], v["used"], v.get("data_reduction", 1),
                         v.get("snapshots"), v.get("created"),
                         v.get("serial"), json.dumps(v.get("hosts", [])),
                         json.dumps(v.get("host_groups", [])))
                        for v in volumes.values()
                    ]
                    cursor.executemany(
                        f"""INSERT INTO {SCHEMA}.volumes_cache (
                            array_name, vendor, volume_name, size, used,
                            data_reduction, snapshots, created, serial, hosts, host_groups
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                        vol_params,
                    )

                if hosts:
                    h_blocked, h_existing = would_shrink_below(
                        cursor, f"{SCHEMA}.hosts_cache", self.array_name,
                        len(hosts), min_ratio,
                    )
                    if h_blocked:
                        logger.error(
                            f"[{self.array_name}] Refusing to replace {h_existing} hosts "
                            f"with only {len(hosts)} — partial collection. Keeping existing hosts."
                        )
                        result.errors.append(f"partial collect: {len(hosts)} of ~{h_existing} hosts")
                        return False
                    cursor.execute(f"DELETE FROM {SCHEMA}.hosts_cache WHERE array_name=?", (self.array_name,))
                    host_params = [
                        (h["array_name"], "hpe", h["host_name"],
                         h.get("wwn"), h.get("iqn"), h.get("host_group"),
                         h.get("volumes"))
                        for h in hosts.values()
                    ]
                    cursor.executemany(
                        f"""INSERT INTO {SCHEMA}.hosts_cache (
                            array_name, vendor, host_name, wwn, iqn, host_group, volumes
                        ) VALUES (?,?,?,?,?,?,?)""",
                        host_params,
                    )

                # Append a point-in-time snapshot for volume growth analytics.
                snapshot_volume_history(cursor, self.array_name)

            result.records_saved = len(volumes) + len(hosts)

            return True

        except Exception as e:
            result.errors.append(str(e))
            logger.error(f"[{self.array_name}] save failed: {e}")
            return False

    def disconnect(self):
        self.client.disconnect()
