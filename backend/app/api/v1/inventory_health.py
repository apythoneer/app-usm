"""
Inventory health API: can each collector network reach each array, and does the storage
inventory sheet agree with what the arrays report?

  GET /inventory/summary   counts (reach verdicts, wrong collector zone, sheet drift) and
                           the worst few arrays (for the Overview and the sidebar)
  GET /inventory           one row per enabled ORBITS array: reach from every probe
                           runner, the array's own health, and its open sheet drift;
                           plus the drift rows that match no ORBITS array

Sources (read-only; written by the storage-ops inventory platform, Postgres only):
  stormart.inv_target        probe targets (name, FQDN, management IP)
  stormart.inv_reachability  daily probe per runner and target: DNS, ports, TLS, latency
  stormart.inv_drift         open differences between the storage sheet and the arrays

An array is matched to its probe target by name, FQDN, short name or management IP. An
A400 cluster's ORBITS entries (the n2 node and "<cluster>-mgmt") match the cluster target
by name or by node family. A runner's zone is the first part of its id (aws-eks -> aws).

Rating: Critical when no runner reaches the array (Unreachable), or when the runner of the
array's own collector zone can't reach it but another runner can (Wrong zone: the array
should move zone). Warning when it is reachable but the sheet disagrees with it
(code level, serial, model, DNS, not seen). "Code level missing in the sheet" and other
info-level drift is listed but not rated.
"""

import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.inventory_health")
router = APIRouter(prefix="/inventory", tags=["inventory"])

CACHE_TTL_S = 15 * 60
PROBE_DAYS = 3
LEVELS = ("critical", "warning", "ok", "unprobed")
VERDICTS = ("all", "some", "none", "unprobed")

_cache: Dict[str, tuple] = {}
_lock = threading.Lock()

TARGET_SQL = """
SELECT target_key, coalesce(name, ''), coalesce(mgmt_fqdn, ''), coalesce(host(mgmt_ip), ''),
       coalesce(source_key, ''), coalesce(status, '')
FROM stormart.inv_target
"""

REACH_SQL = f"""
SELECT DISTINCT ON (runner_id, target_key)
       runner_id, target_key, reachable, dns_ok, ports_tested, ports_open, tls_ok,
       http_status, latency_ms, error, best_address, collected_at
FROM stormart.inv_reachability
WHERE snapshot_date >= CURRENT_DATE - {PROBE_DAYS}
ORDER BY runner_id, target_key, collected_at DESC
"""

DRIFT_SQL = """
SELECT drift_id, coalesce(device_key, ''), coalesce(target_key, ''), coalesce(vendor, ''),
       coalesce(category, ''), field, kind, coalesce(severity, ''), sheet_value, observed_value,
       proposed_value, needs_human, first_seen_at, last_seen_at
FROM stormart.inv_drift
WHERE sheet = 'storage' AND status = 'open'
"""


def node_family(name: str) -> str:
    """nadnp01n1-rc and nadnp01n2-rc are the two nodes of one A400 cluster."""
    return re.sub(r"n\d+(?=[^0-9]*$)", "n#", name)


def _short(host: str) -> str:
    return (host or "").strip().lower().split(".")[0]


def array_keys(name: str, fqdn: str = "", ip: str = "") -> List[str]:
    """Lookup keys for an ORBITS array: name, short name, FQDN, IP, and the cluster name of
    an A400 "<cluster>-mgmt.corp.intranet" entry."""
    n = (name or "").strip().lower()
    keys = [n, _short(n), (fqdn or "").strip().lower(), _short(fqdn), (ip or "").strip()]
    if _short(n).endswith("-mgmt"):
        keys.append(_short(n)[:-5])
    return [k for k in dict.fromkeys(keys) if k]


def target_keys(tk: str, name: str, fqdn: str, ip: str, source: str) -> List[str]:
    keys = [tk.split(":", 1)[-1].lower(), name.lower(), fqdn.lower(), _short(fqdn), ip, source.lower()]
    return [k for k in dict.fromkeys(keys) if k]


def runner_zone(runner_id: str) -> str:
    return (runner_id or "").split("-")[0].lower()


def _ports(text: Optional[str]) -> List[int]:
    out = set()
    for part in (text or "").split(","):
        p = part.strip().rsplit(":", 1)
        if len(p) == 2 and p[1].isdigit():
            out.add(int(p[1]))
    return sorted(out)


def zone_label(zone: str) -> str:
    return zone.upper() if len(zone) <= 3 else zone.capitalize()


def rate_reach(zone: str, probes: Dict[str, dict]) -> dict:
    """Reach verdict and level for one array from its per-runner probes."""
    if not probes:
        return {"verdict": "unprobed", "level": "unprobed", "reason": "Not probed by the inventory platform"}
    ok = sorted(r for r, p in probes.items() if p["reachable"])
    mine = [p for r, p in probes.items() if runner_zone(r) == zone]
    if not ok:
        errs = {r: p["error"] for r, p in sorted(probes.items()) if p.get("error")}
        uniq = list(dict.fromkeys(errs.values()))
        why = uniq[0] if len(uniq) == 1 else "; ".join(f"{zone_label(runner_zone(r))}: {e}" for r, e in errs.items())
        return {"verdict": "none", "level": "critical",
                "reason": "No runner reaches it" + (f" ({why})" if why else "")}
    verdict = "all" if len(ok) == len(probes) else "some"
    if mine and not any(p["reachable"] for p in mine):
        others = ", ".join(dict.fromkeys(zone_label(runner_zone(r)) for r in ok))
        return {"verdict": verdict, "level": "critical", "wrong_zone": True, "suggest_zone": runner_zone(ok[0]),
                "reason": f"Its {zone_label(zone)} collector can't reach it; {others} can"}
    if verdict == "all":
        return {"verdict": verdict, "level": "ok", "reason": "Reachable from every runner"}
    return {"verdict": verdict, "level": "ok",
            "reason": f"Reachable from {', '.join(dict.fromkeys(zone_label(runner_zone(r)) for r in ok))} only (its collector zone)"}


def drift_text(field: str, kind: str, sheet: Optional[str], seen: Optional[str]) -> str:
    sv, ov = sheet or "—", seen or "—"
    if kind == "not_seen":
        if (seen or "").startswith("never"):
            return "Never collected by the inventory platform"
        return f"Not seen by the inventory platform since {ov[:10]}"
    if field == "fqdn" and kind == "dns":
        return f"Sheet FQDN {sv} does not resolve"
    label = {"code_level": "Code level", "serial": "Serial", "model": "Model"}.get(field, field.replace("_", " ").capitalize())
    if kind == "missing_in_sheet":
        return f"{label} missing in the sheet (array reports {ov})"
    if kind == "missing":
        return f"{label} missing (sheet {sv})"
    if kind == "mismatch":
        return f"{label}: sheet {sv}, array reports {ov}"
    return f"{label} {kind.replace('_', ' ')}: sheet {sv}, observed {ov}"


def _collect() -> dict:
    from app.api.v1 import arrays as arrays_api   # heavy module; import when first used

    now = datetime.now(timezone.utc)
    st = get_settings()
    home = (st.collector_home_zone or "aws").strip().lower()
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, vendor, model, array_fqdn, mgmt_ip, collector_zone, group_label, enabled "
                    f"FROM {st.db_schema}.managed_arrays")
        managed = [r[:7] for r in cur.fetchall() if r[7]]

    def run(sql: str):
        with get_db_cursor() as cur:
            cur.execute_native(sql)
            return cur.fetchall()

    health: Dict[str, tuple] = {}
    try:
        for r in arrays_api._fetch_array_table():
            health[str(r.get("array_name") or "").lower()] = arrays_api._health(r)
    except Exception as e:     # health is context only; the page still works without it
        logger.warning(f"array health unavailable: {type(e).__name__}: {str(e)[:160]}")

    idx: Dict[str, set] = {}
    status: Dict[str, str] = {}
    families: Dict[str, set] = {}
    for tk, name, fqdn, ip, source, stt in run(TARGET_SQL):
        status[tk] = stt
        for k in target_keys(tk, name, fqdn, ip, source):
            idx.setdefault(k, set()).add(tk)
        if tk.startswith("ontap:") and _short(fqdn):
            families.setdefault(node_family(_short(fqdn)), set()).add(tk)

    probes: Dict[str, Dict[str, dict]] = {}
    runners: Dict[str, dict] = {}
    for (rid, tk, ok, dns, tested, opened, tls, http, lat, err, best, col) in run(REACH_SQL):
        probes.setdefault(tk, {})[rid] = {
            "runner": rid, "zone": runner_zone(rid), "reachable": bool(ok), "dns_ok": dns,
            "ports_tested": _ports(tested), "ports_open": _ports(opened), "tls_ok": tls,
            "http_status": http, "latency_ms": lat, "error": (err or "").strip().rstrip(";").strip() or None,
            "best_address": best or None, "collected_at": iso_utc(col)}
        r = runners.setdefault(rid, {"id": rid, "zone": runner_zone(rid), "targets": 0, "last_probe": None})
        r["targets"] += 1
        r["last_probe"] = max(filter(None, (r["last_probe"], iso_utc(col))), default=None)

    def match(name: str, vendor: str, fqdn: str, ip: str) -> Optional[str]:
        cands = set()
        for k in array_keys(name, fqdn, ip):
            cands |= idx.get(k, set())
        if not cands and (vendor or "").lower() == "netapp":
            for k in (_short(fqdn), _short(name)):
                cands |= families.get(node_family(k), set()) if k else set()
        if not cands:
            return None
        # Prefer an active target, then one with probe rows, then the shortest key.
        return sorted(cands, key=lambda t: (status.get(t) != "active", t not in probes, len(t), t))[0]

    items: List[dict] = []
    by_name: Dict[str, dict] = {}
    by_target: Dict[str, List[dict]] = {}
    for name, vendor, model, fqdn, ip, zone, group in managed:
        zone = (zone or "").strip().lower() or home
        tk = match(name, vendor, fqdn or "", str(ip or ""))
        pr = probes.get(tk, {}) if tk else {}
        r = rate_reach(zone, pr)
        if not tk:
            r["reason"] = "No inventory probe target matches this array"
        h, hr = health.get(str(name).lower(), (None, None))
        it = {"array_name": name, "vendor": (vendor or "unknown").lower(), "model": model, "group": group,
              "zone": zone, "target_key": tk, "health": h, "health_reason": hr,
              "probes": sorted(pr.values(), key=lambda p: p["runner"]), **r,
              "reach_level": r["level"], "drift": []}
        items.append(it)
        by_name[str(name).lower()] = it
        if tk:
            by_target.setdefault(tk, []).append(it)

    sheet_only: List[dict] = []
    for (did, dev, tk, vendor, cat, field, kind, sev, sv, ov, pv, human, first, last) in run(DRIFT_SQL):
        d = {"id": did, "device": dev, "target_key": tk or None, "category": cat, "field": field, "kind": kind,
             "severity": sev or "medium", "sheet_value": sv, "observed_value": ov, "proposed_value": pv,
             "needs_human": bool(human), "first_seen_at": iso_utc(first), "last_seen_at": iso_utc(last),
             "text": drift_text(field, kind, sv, ov)}
        owner = by_name.get(dev.lower()) or (by_target.get(tk) or [None])[0]
        if owner:
            owner["drift"].append(d)
        else:
            sheet_only.append(d | {"vendor": vendor or None})

    for it in items:
        it["drift"].sort(key=lambda d: (d["severity"] == "info", d["field"], d["device"]))
        rated = [d for d in it["drift"] if d["severity"] != "info"]
        it["drift_open"] = len(rated)
        it["drift_info"] = len(it["drift"]) - len(rated)
        if it["level"] in ("ok", "unprobed") and rated:
            it["level"] = "warning"
            it["reason"] = rated[0]["text"] + (f" (+{len(rated) - 1} more)" if len(rated) > 1 else "")
        it["explains_offline"] = it["health"] == "offline" and it["reach_level"] == "critical"
        it["offline_reachable"] = it["health"] == "offline" and it["reach_level"] == "ok"
    items.sort(key=lambda i: (LEVELS.index(i["level"]), not i["explains_offline"], -i["drift_open"],
                              i["array_name"].lower()))
    sheet_only.sort(key=lambda d: (d["severity"] == "info", d["field"], d["device"].lower()))

    reach = {v: sum(1 for i in items if i["verdict"] == v) for v in VERDICTS}
    counts = {lv: sum(1 for i in items if i["level"] == lv) for lv in LEVELS}
    drift_by: Dict[str, int] = {}
    for d in (x for i in items for x in i["drift"]):
        if d["severity"] != "info":
            drift_by[d["field"]] = drift_by.get(d["field"], 0) + 1
    return {
        "generated_at": iso_utc(now),
        "home_zone": home,
        "runners": sorted(runners.values(), key=lambda r: r["id"]),
        "counts": counts,
        "reach": reach,
        "unreachable": sum(1 for i in items if i["verdict"] == "none"),
        "wrong_zone": sum(1 for i in items if i.get("wrong_zone")),
        "offline_explained": sum(1 for i in items if i["explains_offline"]),
        "offline_reachable": sum(1 for i in items if i["offline_reachable"]),
        "drift": {"arrays": sum(1 for i in items if i["drift_open"]),
                  "open": sum(i["drift_open"] for i in items),
                  "info": sum(i["drift_info"] for i in items),
                  "by_field": drift_by,
                  "sheet_only": sum(1 for d in sheet_only if d["severity"] != "info")},
        "items": items,
        "sheet_only": sheet_only,
    }


async def _data() -> dict:
    if not is_postgres():
        raise HTTPException(503, "Inventory health needs the Postgres database (DB_ENGINE=postgres)")
    now = time.monotonic()
    with _lock:
        hit = _cache.get("all")
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    try:
        data = await run_in_threadpool(_collect)
    except Exception as e:
        raise HTTPException(502, f"Inventory query failed: {type(e).__name__}: {str(e)[:200]}")
    with _lock:
        _cache["all"] = (now, data)
    return data


_SUMMARY_KEYS = ("generated_at", "home_zone", "runners", "counts", "reach", "unreachable", "wrong_zone",
                 "offline_explained", "offline_reachable", "drift")


@router.get("/summary")
async def inventory_summary():
    """Counts and the worst few arrays."""
    d = await _data()
    worst = [{k: i[k] for k in ("array_name", "vendor", "level", "reason", "verdict", "zone", "health",
                                "explains_offline", "drift_open")} | {"wrong_zone": bool(i.get("wrong_zone"))}
             for i in d["items"] if i["level"] in ("critical", "warning")][:5]
    return {k: d[k] for k in _SUMMARY_KEYS} | {"worst": worst}


@router.get("")
async def inventory(level: Optional[str] = Query(None, pattern="^(problems|critical|warning|ok|unprobed|drift|offline|all)$"),
                    vendor: Optional[str] = Query(None, max_length=32),
                    q: Optional[str] = Query(None, max_length=128)):
    """Arrays worst first. level: problems (critical + warning), drift (any open drift),
    offline (offline in ORBITS), or one level; vendor; q: array name / reason text."""
    d = await _data()
    items = d["items"]
    if level == "problems":
        items = [i for i in items if i["level"] in ("critical", "warning")]
    elif level == "drift":
        items = [i for i in items if i["drift"]]
    elif level == "offline":
        items = [i for i in items if i["health"] == "offline"]
    elif level and level != "all":
        items = [i for i in items if i["level"] == level]
    if vendor:
        items = [i for i in items if i["vendor"] == vendor.lower()]
    if q:
        ql = q.lower()
        items = [i for i in items if ql in i["array_name"].lower() or ql in (i["reason"] or "").lower()
                 or ql in (i["target_key"] or "")]
    return {k: d[k] for k in _SUMMARY_KEYS} | {"total": len(items), "items": items, "sheet_only": d["sheet_only"]}
