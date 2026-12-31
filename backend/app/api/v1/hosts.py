"""
Hosts API — host inventory across all arrays and vendors.
"""

import json
import logging
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional
from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from app.db.session import LIKE_ESCAPE, get_db_cursor, is_postgres, like_contains, like_escape, rows_to_dicts
from app.schemas.host import HostSchema, HostGroupSchema
from app.core.config import get_settings
from app.core.timefmt import iso_utc

logger = logging.getLogger("usm.hosts")
router = APIRouter(prefix="/hosts", tags=["hosts"])
settings = get_settings()
SCHEMA = settings.db_schema


HOST_SORT_COLS = {
    "host_name", "array_name", "vendor", "host_group", "last_updated",
}


def _fetch_hosts(
    array_name: Optional[str],
    search: Optional[str],
    vendor: Optional[str],
    limit: int,
    offset: int,
    sort_by: Optional[str] = None,
    sort_dir: str = "asc",
) -> dict:
    # Case-insensitive like SQL Server's collation (Postgres compares text exactly);
    # search wildcards are escaped, so search=% no longer matches everything.
    where, params = [], []
    if array_name:
        where.append("LOWER(array_name) = LOWER(?)")
        params.append(array_name)
    if search:
        where.append(f"(host_name LIKE ? {LIKE_ESCAPE} OR array_name LIKE ? {LIKE_ESCAPE})")
        params.extend([like_contains(search)] * 2)
    if vendor:
        where.append("LOWER(vendor) = LOWER(?)")
        params.append(vendor)

    where_clause = (" WHERE " + " AND ".join(where)) if where else ""

    # Sorting
    direction = "DESC" if sort_dir.lower() == "desc" else "ASC"
    if sort_by and sort_by in HOST_SORT_COLS:
        order = f"{sort_by} {direction}, array_name, host_name"
    else:
        order = "array_name, host_name"

    with get_db_cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) FROM {SCHEMA}.hosts_cache WITH (NOLOCK){where_clause}", params)
        total = cursor.fetchone()[0]

    sql = f"SELECT * FROM {SCHEMA}.hosts_cache WITH (NOLOCK){where_clause} ORDER BY {order} OFFSET ? ROWS FETCH NEXT ? ROWS ONLY"
    with get_db_cursor() as cursor:
        cursor.execute(sql, params + [offset, limit])
        rows = rows_to_dicts(cursor, cursor.fetchall())

    return {"total": total, "rows": rows}


def _fetch_hgroups(array_name: Optional[str]) -> List[dict]:
    with get_db_cursor() as cursor:
        if array_name:
            cursor.execute(
                f"SELECT * FROM {SCHEMA}.host_groups_cache WITH (NOLOCK) WHERE LOWER(array_name)=LOWER(?) ORDER BY hgroup_name",
                (array_name,),
            )
        else:
            cursor.execute(f"SELECT * FROM {SCHEMA}.host_groups_cache WITH (NOLOCK) ORDER BY array_name, hgroup_name")
        return rows_to_dicts(cursor, cursor.fetchall())


CMDB_SORT_COLS = {"environment", "support_group", "app"}


@router.get("")
async def list_hosts(
    array_name: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    vendor: Optional[str] = Query(default=None),
    environment: Optional[str] = Query(default=None, max_length=60,
        description="CMDB environment (e.g. PRODUCTION); 'none' = no CMDB match"),
    sox: Optional[bool] = Query(default=None, description="true = SOX servers only"),
    owner: Optional[str] = Query(default=None, max_length=200, description="CMDB owner team (exact)"),
    decom: Optional[bool] = Query(default=None, description="true = CMDB decommissioning servers only"),
    limit: int = Query(default=50, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
    sort_by: Optional[str] = Query(default=None),
    sort_dir: str = Query(default="asc"),
):
    """Hosts with their CMDB profile. Search also matches application and owner team.

    Plain listings page in SQL. A CMDB filter, a search or a CMDB sort needs every
    host's profile, so those load the (few thousand) host keys, filter and sort in
    Python, then fetch only the page's rows."""
    cmdb_query = bool(environment or sox or owner or decom or search or (sort_by in CMDB_SORT_COLS))
    if cmdb_query and is_postgres():
        result = await run_in_threadpool(_fetch_hosts_cmdb, array_name, search, vendor, environment, sox,
                                         owner, decom, limit, offset, sort_by, sort_dir)
        if result is not None:
            data = [_row_to_host(r) for r in result["rows"]]
            for d, r in zip(data, result["rows"]):
                d["cmdb"] = r.get("_cmdb")
            return {"total": result["total"], "limit": limit, "offset": offset,
                    "cmdb_available": True, "data": data}
    result = await run_in_threadpool(_fetch_hosts, array_name, search, vendor, limit, offset, sort_by, sort_dir)
    data = [_row_to_host(r) for r in result["rows"]]
    cmdb_available = await run_in_threadpool(_attach_cmdb, data)
    return {
        "total": result["total"],
        "limit": limit,
        "offset": offset,
        "cmdb_available": cmdb_available,
        "data": data,
    }


def _host_keys_rows(array_name: Optional[str], vendor: Optional[str]) -> List[dict]:
    """Light rows (no volume lists) for every host matching the array/vendor filter."""
    where, params = [], []
    if array_name:
        where.append("LOWER(array_name) = LOWER(?)")
        params.append(array_name)
    if vendor:
        where.append("LOWER(vendor) = LOWER(?)")
        params.append(vendor)
    wc = (" WHERE " + " AND ".join(where)) if where else ""
    with get_db_cursor() as cursor:
        cursor.execute(f"SELECT array_name, host_name, vendor, host_group FROM {SCHEMA}.hosts_cache WITH (NOLOCK){wc}",
                       params)
        return rows_to_dicts(cursor, cursor.fetchall())


def _with_profiles(rows: List[dict]) -> List[dict]:
    from app.services import cmdb
    profiles = cmdb.profiles({k for r in rows for k in cmdb.host_keys(r.get("host_name"))})
    for r in rows:
        r["cmdb"] = cmdb.profile_for(r.get("host_name"), profiles)
    return rows


def _cmdb_match(r: dict, search: Optional[str], environment: Optional[str], sox: Optional[bool],
                owner: Optional[str], decom: Optional[bool]) -> bool:
    from app.services import cmdb
    p = r.get("cmdb")
    if environment:
        if environment.lower() == "none":
            if p:
                return False
        elif not p or (p.get("environment") or "").upper() != environment.upper():
            return False
    if sox and not (p and p.get("sox")):
        return False
    if decom and not cmdb.is_decom(p):
        return False
    if owner and not (p and (p.get("support_group") or "").lower() == owner.lower()):
        return False
    if search:
        q = search.lower()
        hay = [r.get("host_name") or "", r.get("array_name") or ""]
        if p:
            hay += [p.get("cmdb_name") or "", p.get("support_group") or ""]
            hay += [a["acronym"] for a in p.get("apps", [])] + [a["name"] for a in p.get("apps", [])]
        if not any(q in h.lower() for h in hay):
            return False
    return True


def _sort_value(r: dict, sort_by: Optional[str]):
    p = r.get("cmdb") or {}
    if sort_by == "environment":
        return (p.get("environment") or "~").upper()
    if sort_by == "support_group":
        return (p.get("support_group") or "~").upper()
    if sort_by == "app":
        apps = p.get("apps") or []
        return apps[0]["acronym"].upper() if apps else "~"
    if sort_by in HOST_SORT_COLS and sort_by != "last_updated":
        return (r.get(sort_by) or "").upper()
    return ""


def _fetch_hosts_cmdb(array_name, search, vendor, environment, sox, owner, decom,
                      limit, offset, sort_by, sort_dir) -> Optional[dict]:
    try:
        rows = _with_profiles(_host_keys_rows(array_name, vendor))
    except Exception as e:
        logger.warning(f"CMDB host filter failed (falling back to plain listing): {e}")
        return None
    rows = [r for r in rows if _cmdb_match(r, search, environment, sox, owner, decom)]
    rows.sort(key=lambda r: ((r.get("array_name") or "").upper(), (r.get("host_name") or "").upper()))
    if sort_by in CMDB_SORT_COLS or (sort_by in HOST_SORT_COLS and sort_by != "last_updated"):
        # Hosts without the value stay last in either direction.
        have = [r for r in rows if _sort_value(r, sort_by) not in ("", "~")]
        lack = [r for r in rows if _sort_value(r, sort_by) in ("", "~")]
        have.sort(key=lambda r: _sort_value(r, sort_by), reverse=sort_dir.lower() == "desc")
        rows = have + lack
    page = rows[offset:offset + limit]
    if not page:
        return {"total": len(rows), "rows": []}
    full: Dict[tuple, dict] = {}
    with get_db_cursor() as cursor:
        for i in range(0, len(page), 50):
            chunk = page[i:i + 50]
            cond = " OR ".join(["(array_name = ? AND host_name = ?)"] * len(chunk))
            params: list = []
            for r in chunk:
                params += [r["array_name"], r["host_name"]]
            cursor.execute(f"SELECT * FROM {SCHEMA}.hosts_cache WITH (NOLOCK) WHERE {cond}", params)
            for fr in rows_to_dicts(cursor, cursor.fetchall()):
                full.setdefault((fr.get("array_name"), fr.get("host_name")), fr)
    out = []
    for r in page:
        fr = full.get((r["array_name"], r["host_name"]))
        if fr is None:          # replaced by a collector between the two reads
            fr = dict(r)
        fr["_cmdb"] = r.get("cmdb")
        out.append(fr)
    return {"total": len(rows), "rows": out}


_summary_cache: Dict[tuple, tuple] = {}
SUMMARY_TTL_S = 600


@router.get("/cmdb-summary")
async def hosts_cmdb_summary(
    array_name: Optional[str] = Query(default=None),
    vendor: Optional[str] = Query(default=None),
):
    """Who depends on this storage: distinct servers behind the hosts (fleet, one
    vendor or one array) rolled up by environment, owner team and application, with
    SOX / critical / decommissioning counts. Cached 10 minutes."""
    if not is_postgres():
        return {"available": False}
    key = ((array_name or "").lower(), (vendor or "").lower())
    hit = _summary_cache.get(key)
    if hit and time.monotonic() - hit[0] < SUMMARY_TTL_S:
        return hit[1]

    def _build() -> dict:
        from app.services import cmdb
        rows = _with_profiles(_host_keys_rows(array_name, vendor))
        # Scoped to one array or vendor: also read the fleet so apps show the other arrays they use.
        fleet = _with_profiles(_host_keys_rows(None, None)) if (array_name or vendor) else None
        out = cmdb.summarize(rows, fleet_rows=fleet)
        out["hosts"] = len(rows)
        return out

    try:
        out = await run_in_threadpool(_build)
    except Exception as e:
        logger.warning(f"CMDB summary failed: {e}")
        return {"available": False}
    out.update(available=True, array_name=array_name, vendor=vendor, generated_at=iso_utc(datetime.now(timezone.utc)))
    if len(_summary_cache) > 500:
        _summary_cache.clear()
    _summary_cache[key] = (time.monotonic(), out)
    return out


def _attach_cmdb(hosts: List[dict]) -> bool:
    """Add each host's CMDB profile (environment, owner team, apps, SOX/BIA) as
    `cmdb` (None when not found). Only the hosts on this page are looked up.
    False when the CMDB can't be read (not Postgres, or the lookup failed)."""
    if not is_postgres():
        return False
    from app.services import cmdb
    try:
        profiles = cmdb.profiles({k for h in hosts for k in cmdb.host_keys(h["host_name"])})
    except Exception as e:
        logger.warning(f"CMDB lookup failed (hosts shown without it): {e}")
        return False
    for h in hosts:
        h["cmdb"] = cmdb.profile_for(h["host_name"], profiles)
    return True


@router.get("/groups", response_model=List[HostGroupSchema])
async def list_host_groups(array_name: Optional[str] = Query(default=None)):
    rows = await run_in_threadpool(_fetch_hgroups, array_name)
    return [_row_to_hgroup(r) for r in rows]


def _safe_json(val) -> list:
    if not val:
        return []
    try:
        return json.loads(val) if isinstance(val, str) else val
    except Exception:
        return []


def _row_to_host(row: dict) -> dict:
    return HostSchema(
        array_name=row.get("array_name", ""),
        vendor=row.get("vendor", "pure"),
        host_name=row.get("host_name", ""),
        iqn=row.get("iqn"),
        wwn=row.get("wwn"),
        nqn=row.get("nqn"),
        host_group=row.get("host_group"),
        volumes=_safe_json(row.get("volumes")),
        last_updated=iso_utc(row.get("last_updated")),
    ).model_dump()


class HostStorageRequest(BaseModel):
    """Request body for host storage report."""
    servers: List[str]


@router.post("/storage-report")
async def host_storage_report(body: HostStorageRequest):
    """
    For a list of server names, return volume count + aggregate provisioned/used capacity.
    Uses an optimized SQL approach: bulk-fetch hosts, then single JOIN to volumes.
    """
    def _report():
        results = []
        servers = body.servers

        with get_db_cursor() as cursor:
            # Step 1: Bulk-fetch all matching hosts in one query using OR conditions
            # Build batches of 100 to avoid SQL param limits
            all_host_data = {}  # server_name -> {arrays, vol_keys, array_vendors}
            batch_size = 50

            for i in range(0, len(servers), batch_size):
                batch = servers[i:i + batch_size]
                # Use LIKE prefix match (case-insensitive) to find hosts
                # HPE stores "aa16-04_ossarcp1", Pure uses "azeus2sqlbnrn45", etc.
                # The name's own _ and % are escaped so they match literally.
                for srv in batch:
                    cursor.execute(
                        f"SELECT host_name, array_name, volumes, vendor FROM {SCHEMA}.hosts_cache WITH (NOLOCK) "
                        f"WHERE UPPER(host_name) LIKE UPPER(?) {LIKE_ESCAPE}",
                        (like_escape(srv) + "%",),
                    )
                    rows_found = cursor.fetchall()
                    for row in rows_found:
                        host_name = row[0]
                        array_name = row[1]
                        volumes_json = row[2]
                        vendor = row[3] if len(row) > 3 else ""
                        if srv not in all_host_data:
                            all_host_data[srv] = {"arrays": set(), "vol_keys": [], "array_vendors": {}}
                        all_host_data[srv]["arrays"].add(array_name)
                        all_host_data[srv]["array_vendors"][array_name] = vendor
                        vol_names = _safe_json(volumes_json)
                        for vn in vol_names:
                            all_host_data[srv]["vol_keys"].append((array_name, vn))

            # Step 2: Collect all unique (array_name, volume_name) pairs
            all_vol_keys = set()
            for sd in all_host_data.values():
                all_vol_keys.update(sd["vol_keys"])

            # Step 3: Bulk-fetch volume sizes in batches
            vol_sizes = {}  # (array_name, volume_name) -> (size, used)
            vol_key_list = list(all_vol_keys)

            for i in range(0, len(vol_key_list), batch_size):
                batch = vol_key_list[i:i + batch_size]
                # Build query with OR conditions for each (array, volume) pair
                conditions = " OR ".join(
                    ["(array_name = ? AND volume_name = ?)"] * len(batch)
                )
                params = []
                for a, v in batch:
                    params.extend([a, v])

                if conditions:
                    cursor.execute(
                        f"SELECT array_name, volume_name, size, used "
                        f"FROM {SCHEMA}.volumes_cache WITH (NOLOCK) WHERE {conditions}",
                        params,
                    )
                    for row in cursor.fetchall():
                        vol_sizes[(row[0], row[1])] = (row[2] or 0, row[3] or 0)

            # Step 4: Aggregate per server with per-array breakdown
            for server in servers:
                if server not in all_host_data:
                    results.append({
                        "server_name": server,
                        "found": False,
                        "arrays": [],
                        "array_breakdown": [],
                        "volume_count": 0,
                        "total_provisioned_bytes": 0,
                        "total_used_bytes": 0,
                        "total_provisioned_tb": 0,
                        "total_used_tb": 0,
                    })
                    continue

                sd = all_host_data[server]
                total_prov = 0
                total_used = 0
                vol_count = 0

                # Per-array aggregation
                array_stats: Dict[str, Dict] = {}
                for key in sd["vol_keys"]:
                    arr_name = key[0]
                    if arr_name not in array_stats:
                        array_stats[arr_name] = {"volumes": 0, "provisioned": 0, "used": 0}
                    if key in vol_sizes:
                        size, used = vol_sizes[key]
                        total_prov += size
                        total_used += used
                        vol_count += 1
                        array_stats[arr_name]["volumes"] += 1
                        array_stats[arr_name]["provisioned"] += size
                        array_stats[arr_name]["used"] += used

                # Build per-array breakdown with vendor info
                array_breakdown = []
                for arr_name in sorted(array_stats.keys()):
                    st = array_stats[arr_name]
                    vendor = sd.get("array_vendors", {}).get(arr_name, "")
                    array_breakdown.append({
                        "array_name": arr_name,
                        "vendor": vendor,
                        "volume_count": st["volumes"],
                        "provisioned_bytes": st["provisioned"],
                        "used_bytes": st["used"],
                        "provisioned_tb": round(st["provisioned"] / (1024**4), 2),
                        "used_tb": round(st["used"] / (1024**4), 2),
                    })

                results.append({
                    "server_name": server,
                    "found": True,
                    "arrays": sorted(sd["arrays"]),
                    "array_breakdown": array_breakdown,
                    "volume_count": vol_count,
                    "total_provisioned_bytes": total_prov,
                    "total_used_bytes": total_used,
                    "total_provisioned_tb": round(total_prov / (1024**4), 2),
                    "total_used_tb": round(total_used / (1024**4), 2),
                })

        return results

    return await run_in_threadpool(_report)


def _row_to_hgroup(row: dict) -> HostGroupSchema:
    return HostGroupSchema(
        array_name=row.get("array_name", ""),
        vendor=row.get("vendor", "pure"),
        hgroup_name=row.get("hgroup_name", ""),
        hosts=_safe_json(row.get("hosts")),
        volumes=_safe_json(row.get("volumes")),
        last_updated=iso_utc(row.get("last_updated")),
    )
