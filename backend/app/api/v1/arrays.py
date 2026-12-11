"""
Arrays API — current metrics for all storage arrays (any vendor).
Includes managed-array CRUD (add/update/delete/verify) for the Settings UI.
"""

import json
import logging
import os
import re
from typing import List, Optional
from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from app.db.session import get_db_cursor, rows_to_dicts, row_to_dict
from app.schemas.array import (
    ArrayMetrics, ArraySummary, ArrayTableRow, HardwareInventory,
    ManagedArray, ManagedArrayCreate, ManagedArrayUpdate, ArrayVerifyResult,
)
from app.core.config import get_settings
from app.collectors import health as health_mod
from app.services import array_lifecycle, capacity_policy, fleet_scope

logger = logging.getLogger("usm.api.arrays")
router = APIRouter(prefix="/arrays", tags=["arrays"])
settings = get_settings()
SCHEMA = settings.db_schema
_OFFLINE_AFTER = settings.health_offline_after_seconds

# authenticate() returns only a bool, so a failure can be bad credentials OR an
# unreachable host — don't assert it's the password (it usually wasn't; the host
# info just wasn't passed). The client logs the specific reason.
_CONN_ERR = ("Could not authenticate or connect — check the KeePass credentials and "
             "that the array's FQDN/mgmt_ip is set and reachable from the host.")


# ── helpers ───────────────────────────────────────────────────────────────────

def _load_array_meta() -> dict:
    """Return {array_name: {"group","model","enabled"}} from managed_arrays.

    Supersedes the old group-only map so the dashboard can show the real hardware
    MODEL (not the firmware version) and exclude arrays that are disabled
    (enabled=0) — a disabled/decommissioned array otherwise lingers in
    metrics_current and renders with stale data as if live.
    """
    try:
        with get_db_cursor() as cursor:
            cursor.execute(
                f"SELECT array_name, group_label, model, enabled FROM {SCHEMA}.managed_arrays"
            )
            rows = rows_to_dicts(cursor, cursor.fetchall())
        if rows:
            return {
                r["array_name"]: {
                    "group": r.get("group_label"),
                    "model": r.get("model"),
                    # bit column -> bool; default True so an array missing from
                    # managed_arrays is shown rather than hidden.
                    "enabled": bool(r.get("enabled", 1)),
                }
                for r in rows
            }
    except Exception:
        pass

    # Fallback to arrays.txt (group only; everything enabled)
    path = settings.arrays_config_file
    result = {}
    if not os.path.exists(path):
        return result
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) >= 3:
                result[parts[0]] = {"group": parts[2], "model": None, "enabled": True}
    return result


def _db_utc_now(cursor):
    """The database's UTC clock — the same clock health_checked_at is written
    with, so freshness never depends on API/collector timezones."""
    try:
        cursor.execute("SELECT SYSUTCDATETIME()")
        return cursor.fetchone()[0]
    except Exception:
        return None


def _fetch_arrays(vendor: Optional[str] = None) -> List[dict]:
    with get_db_cursor() as cursor:
        if vendor:
            cursor.execute(
                f"SELECT * FROM {SCHEMA}.metrics_current WHERE LOWER(vendor)=LOWER(?) ORDER BY array_name",
                (vendor,),
            )
        else:
            cursor.execute(
                f"SELECT * FROM {SCHEMA}.metrics_current ORDER BY array_name"
            )
        rows = rows_to_dicts(cursor, cursor.fetchall())
        now = _db_utc_now(cursor)
    for r in rows:
        r["_db_utc_now"] = now
    return rows


def _fetch_array(array_name: str) -> Optional[dict]:
    with get_db_cursor() as cursor:
        cursor.execute(
            # Case-insensitive, as on SQL Server: /arrays/003M finds 003m.
            f"SELECT * FROM {SCHEMA}.metrics_current WHERE LOWER(array_name)=LOWER(?)",
            (array_name,),
        )
        row = row_to_dict(cursor, cursor.fetchone())
        if row:
            row["_db_utc_now"] = _db_utc_now(cursor)
        return row


def _fetch_fleet_stats() -> dict:
    """Fleet-level figures for the dashboard stat row.

    Delegates to services.fleet_scope.fleet_summary — the single definition of
    the fleet shared with the arrays table, Capacity, Fleet and daily_stats:
    disabled arrays and duplicate NetApp cluster identities are never counted,
    capacity/utilisation/performance come only from arrays reported within
    FLEET_FRESHNESS_HOURS, utilisation is capacity-weighted (used / usable), and
    latency averages ignore arrays that don't report performance (stored as 0).

    Reads Postgres/SQL Server live (the SQLite cache never mirrored alert state,
    which once made the dashboard show 0 active alerts).
    """
    return fleet_scope.fleet_summary()


def _fetch_array_table() -> List[dict]:
    """One row per fleet member: metrics_current + per-array counts (alerts/
    volumes/hosts) + model from managed_arrays.

    Reads the same tables (and the same active-alert predicate) as fleet-stats and
    the Alerts/Volumes/Hosts pages, so the per-array counts sum to the fleet totals.
    Disabled arrays and duplicate NetApp cluster identities are left out; stale
    rows are kept and flagged; enabled arrays that have NEVER produced a metrics
    row are appended with no metrics, so they show as Offline / never collected
    instead of silently missing.

    Selects mc.* (not a column list) so a column the collector's migration adds
    later (e.g. health_detail) never breaks this query if the API starts first.
    """
    scope = fleet_scope.load_scope()
    with get_db_cursor() as cursor:
        cursor.execute(f"""
            SELECT mc.*,
                   ma.model, ma.group_label,
                   ISNULL(a.cnt, 0) AS active_alerts,
                   ISNULL(v.cnt, 0) AS total_volumes,
                   ISNULL(h.cnt, 0) AS total_hosts
            FROM {SCHEMA}.metrics_current mc WITH (NOLOCK)
            LEFT JOIN {SCHEMA}.managed_arrays ma WITH (NOLOCK)
                   ON ma.array_name = mc.array_name
            LEFT JOIN (SELECT array_name, COUNT(*) cnt FROM {fleet_scope.open_alert_groups_sql()} ag
                       GROUP BY array_name) a
                   ON a.array_name = mc.array_name
            LEFT JOIN (SELECT array_name, COUNT(*) cnt FROM {SCHEMA}.volumes_cache WITH (NOLOCK)
                       GROUP BY array_name) v
                   ON v.array_name = mc.array_name
            LEFT JOIN (SELECT array_name, COUNT(*) cnt FROM {SCHEMA}.hosts_cache WITH (NOLOCK)
                       GROUP BY array_name) h
                   ON h.array_name = mc.array_name
            ORDER BY mc.array_name
        """)
        rows = rows_to_dicts(cursor, cursor.fetchall())
        now = _db_utc_now(cursor)

    rows = [r for r in rows if scope.is_member(r.get("array_name"))]
    for r in rows:
        r["_db_utc_now"] = now
        r["data_status"] = scope.row_status(r.get("array_name"), r.get("collected_at"))
    return sorted(rows + _never_collected_rows(scope, {r.get("array_name") for r in rows}),
                  key=lambda r: (r.get("array_name") or "").lower())


def _never_collected_rows(scope, have=frozenset()) -> List[dict]:
    """Enabled arrays with no metrics_current row yet, as metric-less rows
    (skipping any name in `have` — it reported since the scope was cached)."""
    out = []
    for name in scope.names(fleet_scope.NEVER):
        if name in have:
            continue
        st = scope.get(name)
        out.append({
            "array_name": name, "vendor": st.vendor, "model": st.model,
            "group_label": st.group, "active_alerts": 0, "total_volumes": 0,
            "total_hosts": 0, "collected_at": None, "data_status": fleet_scope.NEVER,
        })
    return out


def _health(row: dict):
    """Canonical (health, reason) for a metrics_current row — same rule on every
    surface (dashboard list, arrays table, drilldown)."""
    if row.get("data_status") == fleet_scope.NEVER:
        return health_mod.OFFLINE, "never collected — no metrics have been received for this array yet"
    return health_mod.evaluate(
        array_status=row.get("array_status"),
        controller_status=row.get("controller_status"),
        collected_at=row.get("collected_at"),
        health_detail=row.get("health_detail"),
        offline_after=_OFFLINE_AFTER,
        health_state=row.get("health_state"),
        health_checked_at=row.get("health_checked_at"),
        db_utc_now=row.get("_db_utc_now"),
    )


_VALID_VENDORS = {
    "pure", "netapp", "hpe", "oracle", "hitachi", "commvault", "dell",
    "veeam", "nimble", "ibm", "veritas", "storagegrid", "unknown",
}


def _effective(row: dict) -> dict:
    """Capacity-policy fields for a metrics_current row (services/capacity_policy):
    effective usable (vendor usable less the reserve) and used / that."""
    total = row.get("capacity_total")
    eff = capacity_policy.effective_usable(total) if total is not None else None
    pct = capacity_policy.array_effective_util_pct(
        row.get("capacity_used"), total, row.get("capacity_used_pct"))
    return {
        "effective_usable_bytes": int(eff) if eff is not None else None,
        "effective_util_pct": round(pct, 2) if pct is not None else None,
    }


def _row_to_table(row: dict) -> ArrayTableRow:
    vendor = row.get("vendor") or "unknown"
    if vendor not in _VALID_VENDORS:
        vendor = "unknown"
    health, reason = _health(row)
    return ArrayTableRow(
        array_name=row.get("array_name", ""),
        vendor=vendor,
        model=row.get("model"),
        group=row.get("group_label"),
        health=health,
        health_reason=reason,
        # Same fallback as _row_to_summary: some vendors only report controller_status.
        array_status=row.get("array_status") or row.get("controller_status"),
        active_alert_count=row.get("active_alerts") or 0,
        capacity_used_bytes=row.get("capacity_used"),
        capacity_total_bytes=row.get("capacity_total"),
        snapshot_space_bytes=row.get("snapshot_space"),
        capacity_used_pct=row.get("capacity_used_pct"),
        **_effective(row),
        data_reduction=row.get("data_reduction"),
        total_volumes=row.get("total_volumes") or 0,
        total_hosts=row.get("total_hosts") or 0,
        collected_at=row.get("collected_at"),
        data_status=row.get("data_status"),
    )


def _row_to_summary(row: dict, meta: dict) -> ArraySummary:
    name = row.get("array_name", "")
    m = meta.get(name, {})
    health, reason = _health(row)
    vendor = row.get("vendor") or "unknown"
    return ArraySummary(
        array_name=name,
        vendor=vendor if vendor in _VALID_VENDORS else "unknown",
        model=m.get("model"),                       # real hardware model
        firmware_version=row.get("purity_version"), # was mislabeled as "model"
        group=m.get("group"),
        capacity_total_bytes=row.get("capacity_total"),
        capacity_used_pct=row.get("capacity_used_pct"),
        **_effective(row),
        data_reduction=row.get("data_reduction"),
        total_iops=_total_iops(row),
        read_latency_us=row.get("read_latency_us"),
        write_latency_us=row.get("write_latency_us"),
        health=health,
        health_reason=reason,
        array_status=row.get("array_status") or row.get("controller_status"),
        collected_at=row.get("collected_at"),
        data_status=row.get("data_status"),
    )


def _total_iops(row: dict):
    """read+write IOPS, or None when the array reported neither (NULL = unknown,
    e.g. a never-collected array or a vendor without performance data)."""
    r, w = row.get("read_iops"), row.get("write_iops")
    if r is None and w is None:
        return None
    return (r or 0) + (w or 0)


def _row_to_metrics(row: dict, meta: dict) -> ArrayMetrics:
    read_iops = row.get("read_iops")
    write_iops = row.get("write_iops")
    name = row.get("array_name", "")
    m = meta.get(name, {})
    health, health_reason = _health(row)
    vendor = row.get("vendor") or "unknown"
    return ArrayMetrics(
        array_name=name,
        vendor=vendor if vendor in _VALID_VENDORS else "unknown",
        model=m.get("model"),                       # was never set -> blank drilldown
        firmware_version=row.get("purity_version"),
        read_iops=read_iops,
        write_iops=write_iops,
        total_iops=_total_iops(row),
        read_latency_us=row.get("read_latency_us"),
        write_latency_us=row.get("write_latency_us"),
        read_bandwidth_bytes=row.get("read_bandwidth"),
        write_bandwidth_bytes=row.get("write_bandwidth"),
        capacity_total_bytes=row.get("capacity_total"),
        capacity_used_bytes=row.get("capacity_used"),
        capacity_used_pct=row.get("capacity_used_pct"),
        **_effective(row),
        data_reduction=row.get("data_reduction"),
        total_reduction=row.get("total_reduction"),
        shared_space_bytes=row.get("shared_space"),
        snapshot_space_bytes=row.get("snapshot_space"),
        volume_space_bytes=row.get("volume_space"),
        health=health,
        health_reason=health_reason,
        array_status=row.get("array_status"),
        controller_status=row.get("controller_status"),
        uptime_seconds=row.get("uptime_seconds"),
        uptime_str=row.get("uptime_str"),
        collected_at=row.get("collected_at"),
        data_status=row.get("data_status"),
        metadata={
            "purity_version": row.get("purity_version", ""),
            "group": m.get("group"),
            # set when this identity is another name for a cluster counted under
            # a different array_name (fleet_scope duplicate NetApp identities)
            "duplicate_of": row.get("duplicate_of"),
        },
    )


def _row_to_managed(row: dict) -> ManagedArray:
    # Map vendor to valid VendorType — use "unknown" for unsupported vendors
    from app.schemas.array import VendorType
    valid_vendors = {"pure", "netapp", "hpe", "oracle", "hitachi", "commvault", "dell", "veeam", "nimble", "unknown"}
    vendor = row.get("vendor", "unknown")
    if vendor not in valid_vendors:
        vendor = "unknown"

    return ManagedArray(
        id=row.get("id"),
        array_name=row.get("array_name", ""),
        vendor=vendor,
        group_label=row.get("group_label"),
        cred_key=row.get("cred_key"),
        enabled=bool(row.get("enabled", 1)),
        array_fqdn=row.get("array_fqdn"),
        array_serial=row.get("array_serial"),
        model=row.get("model"),
        site=row.get("site"),
        technology=row.get("technology"),
        category=row.get("category"),
        usage_label=row.get("usage_label"),
        disposition=row.get("disposition"),
        oem=row.get("oem"),
        support_provider=row.get("support_provider"),
        install_date=str(row["install_date"]) if row.get("install_date") else None,
        eosl_date=str(row["eosl_date"]) if row.get("eosl_date") else None,
        maint_end_date=str(row["maint_end_date"]) if row.get("maint_end_date") else None,
        mgmt_ip=row.get("mgmt_ip"),
        collector_zone=row.get("collector_zone"),
        monitoring_status=row.get("monitoring_status"),
        phase_out=bool(row.get("phase_out") or False),
        eol=array_lifecycle.eol_reason(row.get("group_label"), row.get("site"), row.get("technology"),
                                       row.get("eosl_date"), row.get("phase_out")),
        dim_sync_at=str(row["dim_sync_at"]) if row.get("dim_sync_at") else None,
        created_at=str(row["created_at"]) if row.get("created_at") else None,
        updated_at=str(row["updated_at"]) if row.get("updated_at") else None,
    )


# ── Managed arrays CRUD (must be before /{array_name} to avoid path conflict) ─

@router.get("/managed", response_model=List[ManagedArray])
async def list_managed_arrays():
    """List all arrays in the managed_arrays table."""
    def _fetch():
        with get_db_cursor() as cursor:
            cursor.execute(f"SELECT * FROM {SCHEMA}.managed_arrays ORDER BY array_name")
            return rows_to_dicts(cursor, cursor.fetchall())
    rows = await run_in_threadpool(_fetch)
    return [_row_to_managed(r) for r in rows]


@router.post("/managed", response_model=ManagedArray, status_code=201)
async def add_managed_array(body: ManagedArrayCreate):
    """Add a new array to managed_arrays."""
    def _insert():
        with get_db_cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {SCHEMA}.managed_arrays (array_name, vendor, group_label, cred_key) VALUES (?, ?, ?, ?)",
                (body.array_name, body.vendor, body.group_label, body.cred_key),
            )
            cursor.execute(
                f"SELECT * FROM {SCHEMA}.managed_arrays WHERE array_name = ?",
                (body.array_name,),
            )
            return row_to_dict(cursor, cursor.fetchone())
    try:
        row = await run_in_threadpool(_insert)
        _invalidate_scheduler_cache()
        return _row_to_managed(row)
    except Exception as e:
        if "UNIQUE" in str(e).upper() or "UK_" in str(e):
            raise HTTPException(status_code=409, detail=f"Array '{body.array_name}' already exists")
        raise


@router.put("/managed/{array_name}", response_model=ManagedArray)
async def update_managed_array(array_name: str, body: ManagedArrayUpdate):
    """Update group_label and/or enabled for a managed array."""
    def _update():
        sets = []
        params: list = []
        if body.vendor is not None:
            sets.append("vendor = ?")
            params.append(body.vendor)
        if body.group_label is not None:
            sets.append("group_label = ?")
            params.append(body.group_label)
        if body.cred_key is not None:
            sets.append("cred_key = ?")
            params.append(body.cred_key)
        if body.enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if body.enabled else 0)
        if body.array_fqdn is not None:
            sets.append("array_fqdn = ?")
            params.append(body.array_fqdn)
        if body.mgmt_ip is not None:
            sets.append("mgmt_ip = ?")
            params.append(body.mgmt_ip)
        if body.monitoring_status is not None:
            sets.append("monitoring_status = ?")
            params.append(body.monitoring_status)
        if body.phase_out is not None:
            sets.append("phase_out = ?")
            params.append(1 if body.phase_out else 0)
        if body.collector_zone is not None:
            zone = body.collector_zone.strip().lower()
            if zone and not re.fullmatch(r"[a-z0-9-]{1,20}", zone):
                raise HTTPException(status_code=400, detail="collector_zone: 1-20 chars of a-z, 0-9, -")
            sets.append("collector_zone = ?")
            params.append(zone or None)
        if not sets:
            raise HTTPException(status_code=400, detail="Nothing to update")
        sets.append("updated_at = GETDATE()")
        params.append(array_name)
        with get_db_cursor() as cursor:
            cursor.execute(
                f"UPDATE {SCHEMA}.managed_arrays SET {', '.join(sets)} WHERE array_name = ?",
                params,
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Array not found")
            cursor.execute(
                f"SELECT * FROM {SCHEMA}.managed_arrays WHERE array_name = ?", (array_name,)
            )
            return row_to_dict(cursor, cursor.fetchone())
    row = await run_in_threadpool(_update)
    _invalidate_scheduler_cache()
    if body.phase_out is not None or body.enabled is not None:
        _invalidate_capacity_caches()
    return _row_to_managed(row)


@router.delete("/managed/{array_name}")
async def delete_managed_array(array_name: str):
    """Remove an array from managed_arrays."""
    def _delete():
        with get_db_cursor() as cursor:
            cursor.execute(
                f"DELETE FROM {SCHEMA}.managed_arrays WHERE array_name = ?", (array_name,)
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Array not found")
    await run_in_threadpool(_delete)
    _invalidate_scheduler_cache()
    return {"success": True, "deleted": array_name}


@router.post("/managed/{array_name}/verify", response_model=ArrayVerifyResult)
async def verify_array(array_name: str):
    """Test KeePass credentials and live API connectivity for an array."""
    def _verify():
        from app.services.keepass import get_credentials
        result = ArrayVerifyResult(array_name=array_name)

        # Look up vendor + cred_key + host info from managed_arrays. The host info
        # (array_fqdn / mgmt_ip) is REQUIRED: without it every client falls back to
        # the bare array_name as its host, which often does not resolve (all the
        # GCP CVOs, and others), so authenticate() fails to CONNECT and this
        # endpoint used to mislabel that as "Authentication failed".
        vendor = "pure"
        cred_key = fqdn = mgmt_ip = model = None
        try:
            with get_db_cursor() as cursor:
                cursor.execute(
                    f"SELECT vendor, cred_key, array_fqdn, mgmt_ip, model "
                    f"FROM {SCHEMA}.managed_arrays WHERE array_name=?",
                    (array_name,),
                )
                row = cursor.fetchone()
                if row:
                    vendor = row[0] or "pure"
                    cred_key, fqdn, mgmt_ip, model = row[1], row[2], row[3], row[4]
        except Exception:
            pass

        # NetApp StorageGrid speaks a different API than ONTAP and uses its own
        # client — mirror the collector's remap (scheduler.load_arrays) so verify
        # tests the right endpoint instead of pointing the ONTAP client at it.
        if vendor == "netapp" and model and "storagegrid" in model.lower():
            vendor = "storagegrid"

        # Derive cred_key if not explicitly set
        if not cred_key:
            if vendor == "pure":
                cred_key = f"PureStorage_API_{array_name}"
            else:
                result.error = f"No cred_key configured for {vendor} array — set KeePass Key in Settings"
                return result

        # Step 1: KeePass lookup
        try:
            creds = get_credentials(cred_key)
            result.keepass_ok = bool(creds.get("password") or creds.get("username"))
        except Exception as e:
            result.error = f"KeePass ({cred_key}): {e}"
            return result

        # Step 2: Live API connectivity — vendor-specific
        if result.keepass_ok:
            try:
                if vendor == "pure":
                    from app.collectors.pure.client import PureClient
                    client = PureClient(array_name, fqdn=fqdn, mgmt_ip=mgmt_ip)
                    if client.authenticate():
                        result.connectivity_ok = True
                        info = client.get("array")
                        if info:
                            arr = info[0] if isinstance(info, list) else info
                            result.version = arr.get("version")
                        client.disconnect()
                    else:
                        result.error = "Authentication failed — check API token"

                elif vendor == "netapp":
                    from app.collectors.netapp.client import NetAppClient
                    client = NetAppClient(array_name, cred_key, fqdn=fqdn, mgmt_ip=mgmt_ip)
                    if client.authenticate():
                        result.connectivity_ok = True
                        info = client.get("cluster")
                        if info:
                            ver = info.get("version", {})
                            result.version = ver.get("full", ver.get("generation", ""))
                        client.disconnect()
                    else:
                        result.error = _CONN_ERR

                elif vendor == "storagegrid":
                    from app.collectors.netapp.storagegrid_client import StorageGridClient
                    client = StorageGridClient(array_name, cred_key, fqdn=fqdn, mgmt_ip=mgmt_ip)
                    if client.authenticate():
                        result.connectivity_ok = True
                        info = client.get("grid/config/product-version")
                        if info:
                            pv = info.get("data", info)
                            result.version = pv.get("productVersion") if isinstance(pv, dict) else None
                        client.disconnect()
                    else:
                        result.error = _CONN_ERR

                elif vendor == "hpe":
                    from app.collectors.hpe.client import HPEClient
                    client = HPEClient(array_name, cred_key, fqdn=fqdn, model=model, mgmt_ip=mgmt_ip)
                    if client.authenticate():
                        result.connectivity_ok = True
                        # HPE get("system") returns the system object directly
                        # (not wrapped in members) — mirror hpe/metrics.py.
                        info = client.get("system")
                        if info:
                            result.version = info.get("systemVersion") or info.get("softwareVersion")
                        client.disconnect()
                    else:
                        result.error = _CONN_ERR

                elif vendor == "hitachi":
                    from app.collectors.hitachi.client import HitachiVSPClient
                    client = HitachiVSPClient(array_name, cred_key, fqdn=fqdn, mgmt_ip=mgmt_ip)
                    if client.authenticate():
                        result.connectivity_ok = True
                        # Version is on the storage object itself. client.get() scopes
                        # every path under /storages/{id}/, so fetch the object with a
                        # raw call — exactly as hitachi/metrics.py does.
                        if client.storage_device_id:
                            try:
                                r = client.session.get(
                                    f"{client.base_url}/storages/{client.storage_device_id}", timeout=15)
                                if r.status_code == 200:
                                    d = r.json()
                                    result.version = d.get("firmwareVersion") or d.get("dkcMicroVersion")
                            except Exception:
                                pass
                        client.disconnect()
                    else:
                        result.error = _CONN_ERR

                elif vendor == "dell":
                    from app.collectors.dell.client import DellUnityClient
                    client = DellUnityClient(array_name, cred_key, fqdn=fqdn, mgmt_ip=mgmt_ip)
                    if client.authenticate():
                        result.connectivity_ok = True
                        # Mirror dell/metrics.py: /system with fields -> entries[].content.
                        info = client.get("system", fields="name,model,softwareVersion")
                        if info and info.get("entries"):
                            content = info["entries"][0].get("content", {})
                            result.version = content.get("softwareVersion")
                        client.disconnect()
                    else:
                        result.error = _CONN_ERR

                elif vendor == "oracle":
                    from app.collectors.oracle.client import OracleZFSClient
                    client = OracleZFSClient(array_name, cred_key, fqdn=fqdn, mgmt_ip=mgmt_ip)
                    if client.authenticate():
                        result.connectivity_ok = True
                        # Mirror oracle/metrics.py: system/v1/version -> version.version.
                        info = client.get("system/v1/version")
                        if info and info.get("version"):
                            result.version = info["version"].get("version")
                        client.disconnect()
                    else:
                        result.error = _CONN_ERR

                else:
                    result.error = f"Verify not implemented for vendor '{vendor}'"

            except Exception as e:
                result.error = f"API: {e}"

        return result
    return await run_in_threadpool(_verify)


def _invalidate_capacity_caches():
    """A Phasing-out / enabled change alters every capacity total: drop the cached
    fleet scope and the cached capacity reads so the next request recomputes."""
    try:
        fleet_scope._cache.clear()
        from app.api.v1 import analytics
        analytics._caphist_cache.clear()
        analytics._fleet_overview_cache.clear()
    except Exception:
        pass


def _invalidate_scheduler_cache():
    """Tell the scheduler to reload arrays on the next job run."""
    try:
        from app.collectors.scheduler import invalidate_arrays_cache
        invalidate_arrays_cache()
    except Exception:
        pass


# ── Fleet stats ───────────────────────────────────────────────────────────────

@router.get("/fleet-stats")
async def get_fleet_stats():
    """Aggregate metrics across all arrays for the fleet stats dashboard row."""
    return await run_in_threadpool(_fetch_fleet_stats)


# Declared before /{array_name} so "table" is not captured as an array name.
@router.get("/table", response_model=List[ArrayTableRow])
async def get_arrays_table():
    """Enriched per-array rows (metrics + alert/volume/host counts) for the
    dashboard Arrays table modal."""
    rows = await run_in_threadpool(_fetch_array_table)
    return [_row_to_table(r) for r in rows]


# ── Array list + detail ───────────────────────────────────────────────────────

@router.get("", response_model=List[ArraySummary])
async def list_arrays(vendor: Optional[str] = Query(default=None)):
    """List fleet members with summary metrics. Filter by ?vendor=pure|netapp|...

    Same membership as fleet-stats and /arrays/table (services/fleet_scope):
    disabled arrays (e.g. ODCSWING, stale for months) and duplicate NetApp cluster
    identities are left out; stale rows are flagged `data_status="stale"`; enabled
    arrays that were never collected are listed as Offline (`data_status="never"`).
    """
    rows = await run_in_threadpool(_fetch_arrays, vendor)
    scope = await run_in_threadpool(fleet_scope.load_scope)
    meta = _load_array_meta()
    rows = [r for r in rows if scope.is_member(r.get("array_name", ""))]
    for r in rows:
        r["data_status"] = scope.row_status(r.get("array_name", ""), r.get("collected_at"))
    have = {r.get("array_name") for r in rows}
    if vendor:  # a vendor-filtered fetch can't tell us the other vendors' names
        have |= set(scope.names(fleet_scope.REPORTING, fleet_scope.STALE))
    rows += [r for r in _never_collected_rows(scope, have) if not vendor or r.get("vendor") == vendor]
    rows.sort(key=lambda r: (r.get("array_name") or "").lower())
    return [_row_to_summary(r, meta) for r in rows]


@router.get("/{array_name}", response_model=ArrayMetrics)
async def get_array(array_name: str):
    """Get full metrics for a single array.

    An enabled array that has never been collected returns an empty, Offline
    record ("never collected") instead of a 404, so its row in the dashboard
    tables opens a drilldown like every other row."""
    row = await run_in_threadpool(_fetch_array, array_name)
    scope = await run_in_threadpool(fleet_scope.load_scope)
    st = scope.get(array_name)
    if not row:
        if not st or st.status != fleet_scope.NEVER:
            raise HTTPException(status_code=404, detail=f"Array '{array_name}' not found")
        row = {"array_name": array_name, "vendor": st.vendor, "collected_at": None}
    row["data_status"] = (scope.row_status(array_name, row.get("collected_at"))
                          if row.get("collected_at") else fleet_scope.NEVER)
    row["duplicate_of"] = st.duplicate_of if st else None
    meta = _load_array_meta()
    return _row_to_metrics(row, meta)


def _fetch_hardware(array_name: str):
    with get_db_cursor() as cursor:
        cursor.execute(
            f"SELECT vendor, inventory, collected_at FROM {SCHEMA}.hardware_inventory WITH (NOLOCK) "
            f"WHERE array_name=?", (array_name,))
        return cursor.fetchone()


@router.get("/{array_name}/hardware", response_model=HardwareInventory)
async def get_array_hardware(array_name: str):
    """Hardware inventory for the array wireframe: enclosures with their drive
    bays, ports, controllers/nodes, PSUs, fans … each with a health status.
    Refreshed by the metrics collector every cycle."""
    try:
        row = await run_in_threadpool(_fetch_hardware, array_name)
    except Exception as e:      # e.g. table not created yet (collector hasn't migrated)
        logger.warning(f"hardware inventory read failed for {array_name}: {e}")
        row = None
    if not row:
        raise HTTPException(status_code=404, detail=f"No hardware inventory collected for '{array_name}' yet")
    inv = json.loads(row[1] or "{}")
    return HardwareInventory(array_name=array_name, vendor=row[0], collected_at=row[2],
                             groups=inv.get("groups", []), summary=inv.get("summary", {}))
