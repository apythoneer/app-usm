"""
CMDB context for ORBITS hosts — read-only lookups in the shared CMDB tables.

The CMDB is loaded into the `stormart` schema (same Postgres as ORBITS) by another
team; ORBITS only reads it:

  stormart."CMSHost"          servers: environment (STATUS), owner team (SUPPORT_GROUP),
                              physical/virtual, OS. ~52k rows 'In Use'.
  stormart."CMSMal2Server"    server <-> application links (+ per-link SOX flag)
  stormart."CMSMalApps"       applications: acronym, SOX / BIA critical, criticality,
                              recovery tier (people columns are never selected)
  stormart."ASR_SOX_InScope"  servers in SOX audit scope

Array host names are not CMDB names: HPE uses "<server>_<alias>" or
"<location>_<server>", others add a domain. host_keys() yields the candidates
(first dot-part, split on "_", first two pieces), tried in order. Measured on prod
2026-12-11: ~90% of non-ESX array hosts match.

Postgres only (the CMDB isn't on SQL Server): profiles() returns {} elsewhere.
Results are cached per key for 30 minutes; the CMDB reloads daily.
"""

import logging
import threading
import time
from typing import Dict, Iterable, List, Optional

from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.cmdb")

CACHE_TTL_S = 1800
CACHE_MAX = 60_000
CHUNK = 5000
_cache: Dict[str, tuple] = {}          # key -> (monotonic ts, profile | None)
_lock = threading.Lock()


def host_keys(host_name: Optional[str]) -> List[str]:
    """Candidate CMDB names for an array host name, most likely first."""
    base = (host_name or "").strip().split(".")[0]
    keys: List[str] = []
    for part in [p for p in base.split("_") if p][:2]:
        k = part.strip().upper()
        if k and k not in keys:
            keys.append(k)
    return keys


HYPERVISOR_APPS = {"VSPHERE", "HYPER-V", "HYPERV"}


def is_hypervisor(host_name: Optional[str], profile: Optional[dict] = None) -> bool:
    """ESX / Hyper-V hosts: their VMs are backed up, not the hypervisor itself."""
    if "esx" in (host_name or "").lower():
        return True
    os_name = ((profile or {}).get("os") or "").lower()
    if "esx" in os_name or "vmware" in os_name:
        return True
    return any(a["acronym"].upper() in HYPERVISOR_APPS for a in (profile or {}).get("apps", []))


def profile_for(host_name: Optional[str], profiles: Dict[str, dict]) -> Optional[dict]:
    for k in host_keys(host_name):
        if k in profiles:
            return profiles[k]
    return None


def profiles(keys: Iterable[str]) -> Dict[str, dict]:
    """CMDB profile per upper-case server name, for those found. Cached 30 min."""
    if not is_postgres():
        return {}
    wanted = {k for k in keys if k}
    now = time.monotonic()
    out: Dict[str, dict] = {}
    missing: List[str] = []
    with _lock:
        for k in wanted:
            hit = _cache.get(k)
            if hit and now - hit[0] < CACHE_TTL_S:
                if hit[1]:
                    out[k] = hit[1]
            else:
                missing.append(k)
    if missing:
        fetched: Dict[str, dict] = {}
        for i in range(0, len(missing), CHUNK):
            fetched.update(_fetch(missing[i:i + CHUNK]))
        with _lock:
            if len(_cache) + len(missing) > CACHE_MAX:
                _cache.clear()
            for k in missing:
                _cache[k] = (now, fetched.get(k))
        out.update(fetched)
    return out


def _fetch(keys: List[str]) -> Dict[str, dict]:
    with get_db_cursor() as cur:
        cur.execute_native(
            'SELECT DISTINCT ON (upper("NAME")) upper("NAME") AS k, "NAME", "STATUS", "SUPPORT_GROUP", '
            '"SVR_PHYSICAL_VIRTUAL", "OPERATINGSYSTEM", "SERVER_FUNCTION" '
            'FROM stormart."CMSHost" WHERE upper("NAME") = ANY(%s) AND "ASSIGNMENT" = \'In Use\' '
            # duplicate names: prefer the production record, then the newest
            'ORDER BY upper("NAME"), ("STATUS" = \'PRODUCTION\') DESC, "LASTID" DESC NULLS LAST',
            (keys,))
        hosts = cur.fetchall()
        cur.execute_native(
            'SELECT upper(m."SERVER_NAME"), a."ACRONYM", a."NAME", '
            '(a."SOX_CRITICAL" = \'Yes\' OR m."APP_SERVER_ASSN_SOX_CRITICAL" = 1), '
            'a."BIA_CRITICAL" = \'Yes\', a."CRITICALITY" = \'Critical\', a."RECOVERY_TIER" '
            'FROM stormart."CMSMal2Server" m JOIN stormart."CMSMalApps" a ON a."APPID" = m."APPID" '
            'WHERE upper(m."SERVER_NAME") = ANY(%s) AND coalesce(a."ASSIGNMENT", \'\') <> \'Retired\'',
            (keys,))
        apps = cur.fetchall()
        cur.execute_native(
            'SELECT DISTINCT upper("ServerDB_Hostname") FROM stormart."ASR_SOX_InScope" '
            'WHERE "SOX" = \'In Scope\' AND upper("ServerDB_Hostname") = ANY(%s)',
            (keys,))
        in_scope = {r[0] for r in cur.fetchall()}

    out: Dict[str, dict] = {}

    def blank(k: str) -> dict:
        return {"cmdb_name": None, "environment": None, "support_group": None,
                "physical_virtual": None, "os": None, "server_function": None,
                "apps": [], "sox": False, "sox_in_scope": False, "bia": False, "critical": False}

    for k, name, status, group, pv, os_name, func in hosts:
        p = out.setdefault(k, blank(k))
        p.update(cmdb_name=name, environment=(status or None), support_group=(group or None),
                 physical_virtual=(pv or None), os=(os_name or None), server_function=(func or None))
    for k, acronym, app_name, sox, bia, critical, tier in apps:
        p = out.setdefault(k, blank(k))
        label = (acronym or app_name or "").strip()
        if not label:
            continue
        existing = next((a for a in p["apps"] if a["acronym"] == label), None)
        if existing:   # one app linked twice (per environment): merge flags
            existing["sox"] |= bool(sox); existing["bia"] |= bool(bia); existing["critical"] |= bool(critical)
            continue
        p["apps"].append({"acronym": label, "name": (app_name or "").strip() or label,
                          "sox": bool(sox), "bia": bool(bia), "critical": bool(critical),
                          "tier": (tier or "").strip() or None})
    for k in in_scope:
        out.setdefault(k, blank(k))["sox_in_scope"] = True
    for p in out.values():
        p["apps"].sort(key=lambda a: (not a["sox"], not a["critical"], not a["bia"], a["acronym"]))
        p["sox"] = p["sox_in_scope"] or any(a["sox"] for a in p["apps"])
        p["bia"] = any(a["bia"] for a in p["apps"])
        p["critical"] = any(a["critical"] for a in p["apps"])
    return out


def clear_cache() -> None:
    with _lock:
        _cache.clear()


# ── Aggregates (Hosts filters, array "Apps & owners", volume context) ─────────

DECOM_STATES = {"DECOM-SOAK", "REUSE-PARTITION DECOMMISSIONED", "DECOMMISSIONED"}


def is_decom(profile: Optional[dict]) -> bool:
    """CMDB says the server is being or has been decommissioned: storage still
    mapped to it is a reclaim candidate."""
    return bool(profile) and (profile.get("environment") or "").upper() in DECOM_STATES


def merge(found: List[dict]) -> Optional[dict]:
    """Combine the profiles of several servers (a volume mapped to many hosts)."""
    if not found:
        return None
    apps: Dict[str, dict] = {}
    for p in found:
        for a in p.get("apps", []):
            cur = apps.get(a["acronym"])
            if cur is None:
                apps[a["acronym"]] = dict(a)
            else:
                cur["sox"] |= a["sox"]; cur["bia"] |= a["bia"]; cur["critical"] |= a["critical"]
    app_list = sorted(apps.values(), key=lambda a: (not a["sox"], not a["critical"], not a["bia"], a["acronym"]))
    return {
        "servers": len(found),
        "environments": sorted({p["environment"] for p in found if p.get("environment")}),
        "owners": sorted({p["support_group"] for p in found if p.get("support_group")}),
        "apps": app_list,
        "sox": any(p.get("sox") for p in found),
        "bia": any(p.get("bia") for p in found),
        "critical": any(p.get("critical") for p in found),
        "decom": any(is_decom(p) for p in found),
    }


def summarize(rows: List[dict], top_apps: int = 200,
              fleet_rows: Optional[List[dict]] = None) -> dict:
    """Roll up hosts (dicts with host_name, array_name and `cmdb` profile or None).

    Counts are distinct servers: one server zoned to two arrays (or listed twice on
    one) counts once. Unmatched hosts count by their array host name. Hypervisor
    hosts (ESX / Hyper-V) are counted apart: their VMs, not the host, carry apps.
    """
    def server_key(r: dict) -> str:
        p = r.get("cmdb")
        return (p["cmdb_name"].upper() if p and p.get("cmdb_name") else "~" + (r.get("host_name") or "").upper())

    servers: Dict[str, dict] = {}
    for r in rows:
        s = servers.setdefault(server_key(r), {"p": r.get("cmdb"), "arrays": set(), "host_name": r.get("host_name")})
        if r.get("array_name"):
            s["arrays"].add(r["array_name"])
    for r in fleet_rows or []:
        s = servers.get(server_key(r))
        if s is not None and r.get("array_name"):
            s["arrays"].add(r["array_name"])

    envs: Dict[str, int] = {}
    owners: Dict[str, dict] = {}
    apps: Dict[str, dict] = {}
    matched = hyper = sox = critical = decom = 0
    for s in servers.values():
        p = s["p"]
        if is_hypervisor(s["host_name"], p):
            hyper += 1
            continue
        if not p:
            continue
        matched += 1
        env = p.get("environment") or "Unknown"
        envs[env] = envs.get(env, 0) + 1
        sox += bool(p.get("sox"))
        critical += bool(p.get("critical"))
        decom += is_decom(p)
        team = p.get("support_group")
        if team:
            o = owners.setdefault(team, {"team": team, "servers": 0, "sox_servers": 0})
            o["servers"] += 1
            o["sox_servers"] += bool(p.get("sox"))
        for a in p.get("apps", []):
            e = apps.setdefault(a["acronym"], {"acronym": a["acronym"], "name": a["name"], "tier": a.get("tier"),
                                               "sox": False, "bia": False, "critical": False,
                                               "servers": 0, "arrays": set(), "environments": set()})
            e["sox"] |= a["sox"]; e["bia"] |= a["bia"]; e["critical"] |= a["critical"]
            e["servers"] += 1
            e["arrays"] |= s["arrays"]
            if p.get("environment"):
                e["environments"].add(p["environment"])

    total = len(servers)
    candidates = total - hyper
    app_list = sorted(apps.values(), key=lambda a: (not a["sox"], not a["critical"], -a["servers"], a["acronym"]))
    for a in app_list:
        a["arrays"] = sorted(a["arrays"])
        a["environments"] = sorted(a["environments"])
    return {
        "servers": total,
        "hypervisors": hyper,
        "matched": matched,
        "unmatched": candidates - matched,
        "match_pct": round(100.0 * matched / candidates, 1) if candidates else None,
        "sox_servers": sox,
        "critical_servers": critical,
        "decom_servers": decom,
        "environments": [{"environment": k, "servers": v} for k, v in sorted(envs.items(), key=lambda kv: -kv[1])],
        "owners": sorted(owners.values(), key=lambda o: (-o["servers"], o["team"])),
        "apps_total": len(app_list),
        "apps": app_list[:top_apps],
    }
