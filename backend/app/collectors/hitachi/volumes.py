"""
Hitachi VSP Volumes Collector — collects LDEVs and host-group mappings.
Auto-registered with CollectorRegistry.
"""

import json
import logging
from datetime import datetime
from typing import Any, Dict

from app.collectors.base import BaseCollector, CollectorResult
from app.collectors.registry import CollectorRegistry
from app.collectors.hitachi.client import HitachiVSPClient
from app.db.session import get_fast_cursor, snapshot_volume_history, would_shrink_below

from app.core.config import get_settings

from app.schemas.array import ArrayConfig

logger = logging.getLogger("usm.hitachi.volumes")
settings = get_settings()
SCHEMA = settings.db_schema

# LDEV blockCapacity is in 512-byte blocks
LDEV_BLOCK_SIZE = 512


# LDEV paging. `ldevOption=defined` with one huge count (8192) times out on the F900s
# (>180 s, probe 2026-12-03), and the old fallback -- an UNFILTERED count=8192 query --
# returned LDEV slots 0-8191 whether defined or not: ~7,800 phantom zero-size volumes
# per array, while defined LDEVs above ID 8191 were never seen. Page instead: each page
# starts at headLdevId = last id + 1 (IDs are sparse, a 500-LDEV page spanned 0-20643);
# a short page means the end. ~27 s per 500-LDEV page.
LDEV_PAGE = 500
LDEV_PAGE_TIMEOUT = 120
LDEV_MAX_PAGES = 200          # 100,000 LDEVs; VSP F900 tops out at 65,280


def is_defined_ldev(ldev: dict) -> bool:
    """An LDEV slot that holds a volume. Unfiltered queries also return empty slots
    (emulationType 'NOT DEFINED', no capacity) — never store those."""
    emu = (ldev.get("emulationType") or "").strip().upper()
    return bool(emu) and emu != "NOT DEFINED"


def page_defined_ldevs(get, page: int = LDEV_PAGE, timeout: int = LDEV_PAGE_TIMEOUT,
                       max_pages: int = LDEV_MAX_PAGES):
    """Fetch every defined LDEV. `get(params, timeout)` returns the parsed JSON or None.

    Returns (ldevs, complete, stopped_at). `complete` is True only when paging reached
    the end (a short page) with every page answered; a failed page is retried once
    with a smaller count, then paging stops and `complete` is False."""
    ldevs = []
    head = 0
    for _ in range(max_pages):
        count = page
        resp = get({"headLdevId": head, "count": count, "ldevOption": "defined"}, timeout)
        if resp is None:
            count = max(page // 5, 1)
            resp = get({"headLdevId": head, "count": count, "ldevOption": "defined"}, timeout)
            if resp is None:
                return ldevs, False, head
        items = resp.get("data") or []
        ldevs.extend(x for x in items if is_defined_ldev(x))
        ids = [x.get("ldevId") for x in items if isinstance(x.get("ldevId"), int)]
        if len(items) < count or not ids:
            return ldevs, True, head
        head = max(ids) + 1
    return ldevs, False, head


def ldev_to_volume(ldev: dict, array_name: str) -> dict:
    """One defined LDEV -> a volumes_cache row."""
    ldev_id = ldev.get("ldevId", 0)
    label = ldev.get("label", "")
    # LDEV ID prefix keeps names unique (labels repeat across host groups)
    vol_name = f"LDEV:{ldev_id:05d}" + (f" ({label})" if label else "")
    size_bytes = int(ldev.get("blockCapacity") or 0) * LDEV_BLOCK_SIZE
    # DP (thin) volumes report the pages actually allocated; anything else (pool
    # volumes, thick LDEVs) is fully allocated. Pages are 42 MB, so a nearly full DP
    # volume can report slightly more than its size: cap at size.
    if ldev.get("numOfUsedBlock") is not None:
        used_bytes = min(int(ldev["numOfUsedBlock"]) * LDEV_BLOCK_SIZE, size_bytes)
    else:
        used_bytes = size_bytes
    hosts = []
    for port_info in ldev.get("ports") or []:
        hg_name = port_info.get("hostGroupName", "")
        if hg_name and hg_name not in hosts:
            hosts.append(hg_name)
    return {
        "array_name": array_name,
        "vendor": "hitachi",
        "volume_name": vol_name,
        "size": size_bytes,
        "used": used_bytes,
        "data_reduction": 1.0,
        "serial": f"{ldev_id:05d}",
        "hosts": hosts,
    }


@CollectorRegistry.register("hitachi", "volumes")
class HitachiVolumesCollector(BaseCollector):
    VENDOR = "hitachi"
    COLLECTOR_TYPE = "volumes"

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
        data: Dict[str, Any] = {"volumes": {}, "hosts": {}}

        def _get(params, timeout):
            return self.client.get("ldevs", params=params, timeout=timeout)

        all_ldevs, complete, stopped_at = page_defined_ldevs(_get)
        data["complete"] = complete
        if not complete:
            data["incomplete_reason"] = (
                f"LDEV paging stopped at headLdevId={stopped_at} after {len(all_ldevs)} LDEVs"
            )
        logger.info(f"[{self.array_name}] {len(all_ldevs)} defined LDEVs "
                    f"({'complete' if complete else 'INCOMPLETE'})")

        for ldev in all_ldevs:
            vol = ldev_to_volume(ldev, self.array_name)
            vol_name = vol["volume_name"]
            data["volumes"][vol_name] = vol
            # Build host entries from port mappings
            for hg_name in vol["hosts"]:
                if hg_name not in data["hosts"]:
                    data["hosts"][hg_name] = {
                        "array_name": self.array_name,
                        "vendor": "hitachi",
                        "host_name": hg_name,
                        "wwn": "",
                        "iqn": "",
                        "nqn": "",
                        "host_group": "",
                        "volumes": [],
                    }
                if vol_name not in data["hosts"][hg_name]["volumes"]:
                    data["hosts"][hg_name]["volumes"].append(vol_name)

        # Try to get host-groups for WWN info (needs session auth, may timeout)
        try:
            if self.client._create_session_token():
                hg_resp = self.client.get("host-groups", params={"count": 500}, timeout=90)
                if hg_resp and hg_resp.get("data"):
                    for hg in hg_resp["data"]:
                        hg_name = hg.get("hostGroupName", "")
                        if hg_name in data["hosts"]:
                            # Get WWNs from host group
                            port_id = hg.get("portId", "")
                            hg_num = hg.get("hostGroupNumber", 0)
                            # Try to get WWNs for this host group
                            wwn_resp = self.client.get(
                                f"host-wwns?portId={port_id}&hostGroupNumber={hg_num}",
                                timeout=15
                            )
                            if wwn_resp and wwn_resp.get("data"):
                                wwns = [w.get("hostWwn", "") for w in wwn_resp["data"] if w.get("hostWwn")]
                                data["hosts"][hg_name]["wwn"] = ",".join(wwns)
        except Exception as e:
            logger.debug(f"[{self.array_name}] Host WWN enrichment skipped: {e}")

        logger.info(f"[{self.array_name}] {len(data['volumes'])} LDEVs, "
                     f"{len(data['hosts'])} host groups collected")
        return data

    def save(self, data: Dict[str, Any], result: CollectorResult) -> bool:
        volumes = data.get("volumes", {})
        hosts = data.get("hosts", {})

        # Only delete old data if we have new data to replace it
        # This prevents losing data when LDEV queries time out
        if not volumes and not hosts:
            logger.warning(f"[{self.array_name}] No volumes/hosts collected — keeping existing data")
            return True

        # LDEVs come back in ID order, so a paging run that stopped early holds only the
        # low IDs: a fragment. Never replace the inventory with one (keep existing rows).
        if data.get("complete") is False:
            reason = data.get("incomplete_reason") or "LDEV paging incomplete"
            logger.error(f"[{self.array_name}] {reason} — keeping existing data")
            result.errors.append(f"partial collect: {reason}")
            return False

        try:
            # Batched delete-then-insert via fast_executemany. Hosts are
            # de-duplicated case-insensitively in memory (VSP host-group names
            # can collide), so the batch insert has no duplicate-key rows.
            vol_params = [
                (v["array_name"], "hitachi", v["volume_name"],
                 v.get("size", 0), v.get("used", 0),
                 v.get("data_reduction", 1), v.get("serial", ""))
                for v in volumes.values()
            ]

            host_params = []
            seen_hosts = set()
            for h in hosts.values():
                host_key = h["host_name"].upper()
                if host_key in seen_hosts:
                    continue
                seen_hosts.add(host_key)
                host_params.append(
                    (h["array_name"], "hitachi", h["host_name"],
                     h.get("wwn", ""), h.get("iqn", ""), h.get("nqn", ""),
                     h.get("host_group", ""),
                     json.dumps(h.get("volumes", [])))
                )

            # A run that paged to the end is the array's whole inventory, so the
            # shrink guard is off for it: the first run after the phantom-LDEV fix
            # replaces ~8,192 rows with the real few hundred/thousand and must go
            # through. The guard still protects any caller that doesn't say `complete`.
            min_ratio = 0 if data.get("complete") else settings.collect_shrink_min_ratio
            with get_fast_cursor() as cursor:
                # Partial-collection guard: an LDEV query that times out
                # mid-pagination returns a FRAGMENT, not empty, so the earlier
                # "is it empty?" check passes and the DELETE below would wipe the
                # real inventory. Refuse the replace if the incoming set collapses
                # relative to what's stored, and preserve the existing rows.
                # Phantom rows (size 0: empty LDEV slots stored before 2026-12) don't
                # count as inventory to protect.
                blocked, existing = would_shrink_below(
                    cursor, f"{SCHEMA}.volumes_cache", self.array_name,
                    len(vol_params), min_ratio, extra_where=" AND size > 0",
                )
                if blocked:
                    logger.error(
                        f"[{self.array_name}] Refusing to replace {existing} volumes "
                        f"with only {len(vol_params)} — looks like a partial/failed "
                        f"collection (LDEV timeout?). Keeping existing data."
                    )
                    result.errors.append(
                        f"partial collect: {len(vol_params)} of ~{existing} volumes"
                    )
                    return False  # visible failure in scheduler stats; data preserved

                if volumes:
                    cursor.execute(f"DELETE FROM {SCHEMA}.volumes_cache WHERE array_name=?",
                                   (self.array_name,))
                    cursor.executemany(
                        f"""INSERT INTO {SCHEMA}.volumes_cache (
                            array_name, vendor, volume_name, size, used,
                            data_reduction, serial
                        ) VALUES (?,?,?,?,?,?,?)""",
                        vol_params,
                    )

                if hosts:
                    h_blocked, h_existing = would_shrink_below(
                        cursor, f"{SCHEMA}.hosts_cache", self.array_name,
                        len(host_params), min_ratio,
                    )
                    if h_blocked:
                        logger.error(
                            f"[{self.array_name}] Refusing to replace {h_existing} hosts "
                            f"with only {len(host_params)} — partial collection. "
                            f"Keeping existing hosts."
                        )
                        result.errors.append(
                            f"partial collect: {len(host_params)} of ~{h_existing} hosts"
                        )
                        return False
                    cursor.execute(f"DELETE FROM {SCHEMA}.hosts_cache WHERE array_name=?",
                                   (self.array_name,))
                    cursor.executemany(
                        f"""INSERT INTO {SCHEMA}.hosts_cache (
                            array_name, vendor, host_name, wwn, iqn, nqn,
                            host_group, volumes
                        ) VALUES (?,?,?,?,?,?,?,?)""",
                        host_params,
                    )

                # Append a point-in-time snapshot for volume growth analytics.
                snapshot_volume_history(cursor, self.array_name)

            result.records_saved = len(vol_params) + len(host_params)

            return True

        except Exception as e:
            result.errors.append(str(e))
            logger.error(f"[{self.array_name}] save failed: {e}")
            return False

    def disconnect(self):
        self.client.disconnect()
