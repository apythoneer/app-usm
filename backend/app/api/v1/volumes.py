"""
Volumes API — inventory across all arrays and vendors.
"""

import json
from typing import Dict, List, Optional
from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from app.db.session import LIKE_ESCAPE, get_db_cursor, is_postgres, like_contains, rows_to_dicts
from app.schemas.volume import VolumeSchema
from app.core.config import get_settings
from app.core.timefmt import iso_utc


class NoteUpdate(BaseModel):
    notes: Optional[str] = None

router = APIRouter(prefix="/volumes", tags=["volumes"])
settings = get_settings()
SCHEMA = settings.db_schema


VOLUME_SORT_COLS = {
    "volume_name", "array_name", "vendor", "size", "used",
    "data_reduction", "serial", "last_updated",
}


def _fetch_volumes(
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
    where = []
    params = []
    if array_name:
        where.append("LOWER(array_name) = LOWER(?)")
        params.append(array_name)
    if search:
        where.append(f"(volume_name LIKE ? {LIKE_ESCAPE} OR array_name LIKE ? {LIKE_ESCAPE})")
        params.extend([like_contains(search)] * 2)
    if vendor:
        where.append("LOWER(vendor) = LOWER(?)")
        params.append(vendor)

    where_clause = (" WHERE " + " AND ".join(where)) if where else ""

    # Sorting
    direction = "DESC" if sort_dir.lower() == "desc" else "ASC"
    if sort_by and sort_by in VOLUME_SORT_COLS:
        order = f"{sort_by} {direction}, array_name, volume_name"
    else:
        order = "array_name, volume_name"

    # Total count for pagination
    with get_db_cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) FROM {SCHEMA}.volumes_cache WITH (NOLOCK){where_clause}", params)
        total = cursor.fetchone()[0]

    # Paginated data
    sql = f"SELECT * FROM {SCHEMA}.volumes_cache WITH (NOLOCK){where_clause} ORDER BY {order} OFFSET ? ROWS FETCH NEXT ? ROWS ONLY"
    with get_db_cursor() as cursor:
        cursor.execute(sql, params + [offset, limit])
        rows = rows_to_dicts(cursor, cursor.fetchall())

    return {"total": total, "rows": rows}


@router.get("")
async def list_volumes(
    array_name: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    vendor: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
    sort_by: Optional[str] = Query(default=None),
    sort_dir: str = Query(default="asc"),
):
    result = await run_in_threadpool(_fetch_volumes, array_name, search, vendor, limit, offset, sort_by, sort_dir)
    await run_in_threadpool(_attach_notes, result["rows"])
    data = [_row_to_volume(r) for r in result["rows"]]
    cmdb_available = await run_in_threadpool(_attach_cmdb, data)
    return {
        "total": result["total"],
        "limit": limit,
        "offset": offset,
        "cmdb_available": cmdb_available,
        "data": data,
    }


def _attach_cmdb(volumes: List[dict]) -> bool:
    """Set each volume's `cmdb`: the merged CMDB context (apps, SOX, environments,
    owner teams) of the servers it is mapped to, directly or through a host group.
    None when it maps to no host or none match. Only this page is looked up."""
    if not is_postgres() or not volumes:
        return False
    from app.services import cmdb
    try:
        groups: Dict[tuple, List[str]] = {}
        wanted = {(v["array_name"], g) for v in volumes for g in (v.get("host_groups") or [])}
        if wanted:
            arrays = sorted({a for a, _ in wanted})
            with get_db_cursor() as cursor:
                cursor.execute(
                    f"SELECT array_name, hgroup_name, hosts FROM {SCHEMA}.host_groups_cache WITH (NOLOCK) "
                    f"WHERE array_name IN ({','.join('?' * len(arrays))})", arrays)
                for a, g, hosts in cursor.fetchall():
                    if (a, g) in wanted:
                        groups[(a, g)] = _safe_json(hosts)
        names_per_vol = []
        for v in volumes:
            names = list(v.get("hosts") or [])
            for g in v.get("host_groups") or []:
                names += groups.get((v["array_name"], g), [])
            names_per_vol.append(sorted(set(names)))
        keys = {k for names in names_per_vol for n in names for k in cmdb.host_keys(n)}
        keys |= {k for v in volumes for k in cmdb.host_keys(_volume_group(v))}
        profiles = cmdb.profiles(keys)
    except Exception:
        return False
    for v, names in zip(volumes, names_per_vol):
        found, seen = [], set()
        for n in names:
            p = cmdb.profile_for(n, profiles)
            if p and p.get("cmdb_name") not in seen:
                seen.add(p.get("cmdb_name"))
                found.append(p)
        via = "hosts"
        if not any(not cmdb.is_hypervisor(n, cmdb.profile_for(n, profiles)) for n in names
                   if cmdb.profile_for(n, profiles)):
            # Mapped only to hypervisors (or to nothing that matched): a Pure volume
            # group is usually named after the VM or server that owns the volume.
            vg = cmdb.profile_for(_volume_group(v), profiles)
            if vg and not cmdb.is_hypervisor(_volume_group(v), vg):
                found, via = [vg], "volume group"
        merged = cmdb.merge(found)
        if merged:
            merged["via"] = via
        v["cmdb"] = merged
    return True


def _volume_group(v: dict) -> str:
    """Pure 'group/volume' names: the group part (often the owning VM / server)."""
    name = v.get("volume_name") or ""
    return name.split("/", 1)[0] if (v.get("vendor") == "pure" and "/" in name) else ""


@router.patch("/notes")
async def update_volume_notes(
    array_name: str = Query(...),
    volume_name: str = Query(...),
    body: NoteUpdate = None,
):
    """Set (or, with an empty note, clear) the note on a volume.

    Notes live in volume_notes, not volumes_cache: four vendors' collectors replace
    their volumes_cache rows every 30 minutes, which erased the note each cycle."""
    notes = (body.notes if body else None) or None

    def _update(an: str, vn: str, n: Optional[str]):
        with get_db_cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) FROM {SCHEMA}.volumes_cache WHERE array_name=? AND volume_name=?",
                (an, vn),
            )
            if not cursor.fetchone()[0]:
                return False
            if n is None or not n.strip():
                cursor.execute(
                    f"DELETE FROM {SCHEMA}.volume_notes WHERE array_name=? AND volume_name=?",
                    (an, vn),
                )
                return True
            cursor.execute(
                f"UPDATE {SCHEMA}.volume_notes SET note=?, updated_at=GETDATE() "
                f"WHERE array_name=? AND volume_name=?",
                (n, an, vn),
            )
            if not cursor.rowcount:
                cursor.execute(
                    f"INSERT INTO {SCHEMA}.volume_notes (array_name, volume_name, note, updated_at) "
                    f"VALUES (?, ?, ?, GETDATE())",
                    (an, vn, n),
                )
            return True

    ok = await run_in_threadpool(_update, array_name, volume_name, notes)
    if not ok:
        raise HTTPException(status_code=404, detail="Volume not found")
    return {"success": True}


def _attach_notes(rows: list) -> None:
    """Set each volume row's `notes` from volume_notes (one query per page).
    On failure the rows keep volumes_cache.notes (legacy column)."""
    arrays = sorted({r.get("array_name") for r in rows if r.get("array_name")})
    if not arrays:
        return
    try:
        with get_db_cursor() as cursor:
            cursor.execute(
                f"SELECT array_name, volume_name, note FROM {SCHEMA}.volume_notes WITH (NOLOCK) "
                f"WHERE array_name IN ({','.join('?' * len(arrays))})",
                arrays,
            )
            found = {(a, v): n for a, v, n in cursor.fetchall()}
    except Exception:
        return
    for r in rows:
        r["notes"] = found.get((r.get("array_name"), r.get("volume_name")))


def _safe_json(val) -> list:
    if not val:
        return []
    try:
        return json.loads(val) if isinstance(val, str) else val
    except Exception:
        return []


def _row_to_volume(row: dict) -> dict:
    return VolumeSchema(
        array_name=row.get("array_name", ""),
        vendor=row.get("vendor", "pure"),
        volume_name=row.get("volume_name", ""),
        size_bytes=row.get("size"),
        used_bytes=row.get("used"),
        data_reduction=row.get("data_reduction"),
        total_reduction=row.get("total_reduction"),
        thin_provisioning=row.get("thin_provisioning"),
        snapshots=row.get("snapshots"),
        created=row.get("created"),
        serial=row.get("serial"),
        hosts=_safe_json(row.get("hosts")),
        host_groups=_safe_json(row.get("host_groups")),
        protection_groups=_safe_json(row.get("protection_groups")),
        notes=row.get("notes"),
        last_updated=iso_utc(row.get("last_updated")),
    ).model_dump()
