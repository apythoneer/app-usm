"""
Lifecycle API — what is about to expire across the fleet.

  GET /lifecycle/expiring   licences, support contracts, certificates and
                            end-of-support dates that have expired or expire soon
  GET /lifecycle/cvo        Cloud Volumes ONTAP licence term per CVO, next to its
                            usable / used / provisioned capacity

Sources (all read-only):
  managed_arrays.eosl_date / maint_end_date   synced nightly from DimStorageFinance
                                              (services/inventory.py)
  stormart.storagegrid_dim_grid               licence / support end, management cert
  stormart.pure_dim_certificate               array certificates
  stormart.ontap_dim_certificate              cluster / SVM server and client certs
  pure1_subscriptions / pure1_licenses /      Pure1 subscription and licence end dates;
  pure1_assets (services/pure1.py, daily)     per-array support contracts that end on a
                                              different date than the array's subscription
  hardware_inventory.inventory["licenses"]    ONTAP licence packages per cluster, written by
                                              the NetApp metrics collector; the CVO licence
                                              term is the `cloud` package's expiry
The stormart tables belong to the storage-ops collection platform (loaded daily,
SCD2: only `is_current AND NOT is_deleted` rows). They are read only on Postgres;
on SQL Server just the managed_arrays dates are returned.

Each item's warning window depends on how much lead time it needs: certificates,
licences and support 90 days, maintenance 180, end of support 365. Expired items
are always included. ONTAP CA certificates (trust store) are left out, and of
several certificates with the same name only the newest counts (older copies
stay behind after a renewal).
"""

import json
import logging
import threading
import time
from datetime import date, datetime, timezone
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.lifecycle")
router = APIRouter(prefix="/lifecycle", tags=["lifecycle"])

HORIZON_DAYS = {"certificate": 90, "license": 90, "support": 90, "maintenance": 180, "eosl": 365}
CRITICAL_DAYS = 30
CACHE_TTL_S = 1800
_cache: Dict[str, tuple] = {}
_lock = threading.Lock()


def _as_dt(v) -> Optional[datetime]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _item(kind: str, vendor: str, system: str, array_name: Optional[str], what: str,
          detail: str, when, now: datetime) -> Optional[dict]:
    dt = _as_dt(when)
    if dt is None:
        return None
    days_left = (dt - now).total_seconds() / 86400
    if days_left > HORIZON_DAYS[kind]:
        return None
    level = "expired" if days_left < 0 else "critical" if days_left <= CRITICAL_DAYS else "warning"
    return {"kind": kind, "vendor": vendor, "system": system, "array_name": array_name,
            "item": what, "detail": detail, "expires_at": iso_utc(dt),
            "days_left": int(days_left // 1), "level": level}


TIB = 1024 ** 4


def _tib(v) -> Optional[float]:
    return round(float(v) / TIB, 1) if v is not None else None


def _licence_arrays(lic: dict, data: dict) -> int:
    """Arrays assigned to a licence now (its subscription assets); Pure1's own
    resources list also keeps arrays that have left it."""
    n = sum(1 for a in data["pure1_assets"] if a.get("license_name") == lic.get("name"))
    return n or (lic.get("array_count") or 0)


def _pure1_items(now: datetime, by_lower: Dict[str, str], sources: Dict[str, str]) -> List[dict]:
    """Pure1 licence / subscription end dates, and per-array support contracts that the
    array's subscription doesn't cover (it covers any contract ending on or before its end)."""
    from app.services import pure1
    try:
        data = pure1.read_all()
    except Exception as e:
        logger.warning(f"lifecycle source pure1 failed: {e}")
        sources["pure1"] = f"failed: {type(e).__name__}"
        return []
    if not any(data.values()):
        return []
    sources["pure1"] = "ok"
    out: List[dict] = []
    licensed_subs = set()
    for l in data["pure1_licenses"]:
        licensed_subs.add(l.get("subscription_name"))
        reserved, used = _tib(l.get("reserved_bytes")), _tib(l.get("effective_used_bytes"))
        cap = (f"{reserved:,.0f} TiB reserved, {used:,.0f} TiB effective used ({used / reserved * 100:.0f}%)"
               if reserved and used is not None else "Evergreen subscription licence")
        it = _item("license", "pure", f"Pure1 licence {l.get('name')} ({l.get('subscription_name')})", None,
                   f"Evergreen licence ({l.get('service_tier') or 'Pure1'})",
                   f"{cap} · {_licence_arrays(l, data)} arrays", l.get("expiration_date"), now)
        if it:
            out.append(it)
    sub_end: Dict[str, object] = {}
    for sub in data["pure1_subscriptions"]:
        sub_end[sub.get("name")] = sub.get("expiration_date")
        if sub.get("name") in licensed_subs:
            continue  # its licence row above carries the same dates plus capacity
        arrays = sorted(a["name"] for a in data["pure1_assets"] if a.get("subscription_name") == sub.get("name"))
        it = _item("license", "pure", f"Pure1 subscription {sub.get('name')}",
                   by_lower.get(arrays[0].lower()) if len(arrays) == 1 else None,
                   f"{sub.get('service') or 'Pure'} subscription",
                   (", ".join(arrays[:4]) + (" …" if len(arrays) > 4 else "")) if arrays else (sub.get("status") or ""),
                   sub.get("expiration_date"), now)
        if it:
            out.append(it)
    for a in data["pure1_assets"]:
        end = a.get("support_end")
        if end is None:
            continue
        # An array on a subscription is supported for the subscription's term. A contract
        # ending on or before that date (e.g. a pre-subscription contract Pure1 still lists
        # for Cloud Block Store arrays) is covered: the subscription's own item carries the date.
        covered_to = sub_end.get(a.get("subscription_name")) if a.get("subscription_name") else None
        if covered_to is not None and end <= covered_to:
            continue
        it = _item("support", "pure", a.get("array_name") or a["name"], a.get("array_name"),
                   "Pure support contract", f"{a.get('model') or 'FlashArray'} · Pure1", end, now)
        if it:
            out.append(it)
    return out


CVO_PACKAGE = "cloud"
REPORTING_HOURS = 24


def _ontap_licences(sources: Dict[str, str]) -> List[tuple]:
    """(array_name, collected_at, licences) from the NetApp collector's inventory
    documents. Arrays collected by an older collector have no "licenses" key."""
    schema = get_settings().db_schema
    try:
        with get_db_cursor() as cur:
            cur.execute(f"SELECT array_name, inventory, collected_at FROM {schema}.hardware_inventory "
                        f"WHERE vendor = 'netapp'")
            rows = cur.fetchall()
    except Exception as e:
        logger.warning(f"lifecycle source ontap_licences failed: {e}")
        sources["ontap_licences"] = f"failed: {type(e).__name__}"
        return []
    out = []
    for name, inv, at in rows:
        try:
            lic = (json.loads(inv) if isinstance(inv, str) else inv or {}).get("licenses")
        except (ValueError, AttributeError):
            continue
        if isinstance(lic, list):
            out.append((name, at, [x for x in lic if isinstance(x, dict)]))
    sources["ontap_licences"] = "ok"
    return out


def _licence_label(pkg: dict) -> str:
    return "CVO licence" if pkg.get("package") == CVO_PACKAGE else f"ONTAP licence: {pkg.get('package')}"


def _licence_detail(pkg: dict) -> str:
    n = pkg.get("entries") or 0
    bits = [f"{n} node{'' if n == 1 else 's'}" if pkg.get("scope") == "node" else (pkg.get("scope") or "cluster")]
    if pkg.get("evaluation"):
        bits.append("evaluation")
    return " · ".join(bits + ["read from ONTAP"])


def _collect() -> dict:
    now = datetime.now(timezone.utc)
    schema = get_settings().db_schema
    items: List[dict] = []
    sources: Dict[str, str] = {}

    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, vendor, eosl_date, maint_end_date "
                    f"FROM {schema}.managed_arrays WHERE enabled = 1")
        arrays = cur.fetchall()
    by_lower = {str(a[0]).lower(): a[0] for a in arrays}
    for name, vendor, eosl, maint in arrays:
        for it in (_item("eosl", vendor, name, name, "End of support (EOSL)",
                         "Model end of support; plan the refresh", eosl, now),
                   _item("maintenance", vendor, name, name, "Maintenance contract ends",
                         "Hardware maintenance / support contract", maint, now)):
            if it:
                items.append(it)
    sources["inventory"] = "ok"

    # ONTAP licence terms (CVO licence first of all), from the collector's inventory.
    for name, _at, lic in _ontap_licences(sources):
        arr = by_lower.get(str(name).lower())
        if not arr:
            continue          # disabled or removed array
        for pkg in lic:
            it = _item("license", "netapp", arr, arr, _licence_label(pkg), _licence_detail(pkg),
                       pkg.get("expires"), now)
            if it:
                items.append(it)

    if is_postgres():
        def mapped(target_key: str) -> Optional[str]:
            return by_lower.get((target_key or "").split(":", 1)[-1].lower())

        def run(label: str, sql: str):
            try:
                with get_db_cursor() as cur:
                    cur.execute_native(sql)
                    rows = cur.fetchall()
                sources[label] = "ok"
                return rows
            except Exception as e:  # one source failing must not hide the others
                logger.warning(f"lifecycle source {label} failed: {e}")
                sources[label] = f"failed: {type(e).__name__}"
                return []

        for tk, name, lic_end, sup_end, cert_end, lic_tb in run("storagegrid", (
                "SELECT target_key, name, license_end, support_end, mgmt_cert_not_after, license_capacity_tb "
                "FROM stormart.storagegrid_dim_grid WHERE is_current AND NOT is_deleted")):
            system = f"{name} ({tk.split(':', 1)[-1]})"
            cap = f"{int(lic_tb):,} TB licensed" if lic_tb else "StorageGRID licence"
            for it in (_item("license", "storagegrid", system, mapped(tk), "StorageGRID licence", cap, lic_end, now),
                       _item("support", "storagegrid", system, mapped(tk), "StorageGRID support", "NetApp support entitlement", sup_end, now),
                       _item("certificate", "storagegrid", system, mapped(tk), "Management interface certificate", "Grid management certificate", cert_end, now)):
                if it:
                    items.append(it)

        for tk, cname, common, status, not_after in run("pure", (
                "SELECT target_key, certificate_name, common_name, status, not_after "
                "FROM stormart.pure_dim_certificate WHERE is_current AND NOT is_deleted")):
            arr = tk.split(":", 1)[-1]
            it = _item("certificate", "pure", mapped(tk) or arr, mapped(tk), f"Certificate '{cname}'",
                       f"{common or 'no common name'} · {status or 'unknown'}", not_after, now)
            if it:
                items.append(it)

        ontap = run("ontap", (
            "SELECT target_key, svm_name, scope, type, certificate_name, common_name, expiry_time "
            "FROM stormart.ontap_dim_certificate WHERE is_current AND NOT is_deleted "
            "AND type IN ('server', 'client')"))
        latest: Dict[tuple, datetime] = {}
        for tk, svm, scope, ctype, cname, common, exp in ontap:
            k = (tk, svm or "", ctype, common or cname)
            d = _as_dt(exp)
            if d and (k not in latest or d > latest[k]):
                latest[k] = d
        for tk, svm, scope, ctype, cname, common, exp in ontap:
            d = _as_dt(exp)
            k = (tk, svm or "", ctype, common or cname)
            if d and d < latest.get(k, d):
                continue   # an older copy: a newer certificate with the same name exists
            cluster = tk.split(":", 1)[-1]
            where = f"SVM {svm}" if scope == "svm" and svm else "cluster"
            it = _item("certificate", "netapp", cluster, mapped(tk), f"{ctype.capitalize()} certificate ({where})",
                       common or cname or "", exp, now)
            if it:
                items.append(it)

        items.extend(_pure1_items(now, by_lower, sources))

    order = {"expired": 0, "critical": 1, "warning": 2}
    items.sort(key=lambda i: (order[i["level"]], i["days_left"], i["system"]))
    counts = {lvl: sum(1 for i in items if i["level"] == lvl) for lvl in order}
    return {"generated_at": iso_utc(now), "horizon_days": HORIZON_DAYS, "critical_days": CRITICAL_DAYS,
            "counts": counts, "sources": sources, "items": items}


def _level(days: Optional[int]) -> Optional[str]:
    if days is None:
        return None
    return "expired" if days < 0 else "critical" if days <= CRITICAL_DAYS else \
        "warning" if days <= HORIZON_DAYS["license"] else "ok"


def _cvo_collect() -> dict:
    """Every CVO (model CVO, or a `cloud` licence package) with its licence term and
    capacity. Licensed capacity is not in ONTAP (it lives in the NetApp Console's
    digital wallet), so consumption here is the CVO's own usable / used / provisioned."""
    now = datetime.now(timezone.utc)
    schema = get_settings().db_schema
    sources: Dict[str, str] = {}
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, group_label, model, enabled FROM {schema}.managed_arrays "
                    f"WHERE vendor = 'netapp'")
        arrays = cur.fetchall()
        cur.execute(f"SELECT array_name, capacity_total, capacity_used, health_checked_at "
                    f"FROM {schema}.metrics_current WHERE vendor = 'netapp'")
        metrics = {str(r[0]).lower(): r for r in cur.fetchall()}
        cur.execute(f"SELECT array_name, SUM(size) FROM {schema}.volumes_cache "
                    f"WHERE vendor = 'netapp' GROUP BY array_name")
        prov = {str(r[0]).lower(): r[1] for r in cur.fetchall()}
    lic = {str(n).lower(): (at, l) for n, at, l in _ontap_licences(sources)}

    def tib3(v):   # CVOs can be a few GiB: finer than _tib's 0.1 TiB
        return round(float(v) / TIB, 3) if v is not None else None

    items = []
    for name, site, model, enabled in arrays:
        key = str(name).lower()
        at, pkgs = lic.get(key, (None, []))
        cloud = next((p for p in pkgs if p.get("package") == CVO_PACKAGE), None)
        if (model or "").strip().upper() != "CVO" and not cloud:
            continue
        exp = _as_dt(cloud.get("expires")) if cloud else None
        days = int((exp - now).total_seconds() // 86400) if exp else None
        m = metrics.get(key)
        usable, used, checked = (m[1], m[2], _as_dt(m[3])) if m else (None, None, None)
        p = prov.get(key)
        pct = lambda v: round(float(v) / float(usable) * 100, 1) if v is not None and usable else None
        items.append({
            "array_name": name, "site": site, "enabled": bool(enabled),
            "licence": {
                "expires_at": iso_utc(exp), "days_left": days, "level": _level(days),
                "nodes": cloud.get("entries") if cloud else None,
                "evaluation": bool(cloud.get("evaluation")) if cloud else False,
                "state": cloud.get("state") if cloud else None,
                "features": sorted(x.get("package") for x in pkgs if x.get("package") not in (None, CVO_PACKAGE)
                                   and x.get("active") is not False),
                "seen_at": iso_utc(at),
            } if cloud else None,
            "usable_tib": tib3(usable), "used_tib": tib3(used), "provisioned_tib": tib3(p),
            "used_pct": pct(used), "provisioned_pct": pct(p),
            "reporting": bool(checked and (now - checked).total_seconds() <= REPORTING_HOURS * 3600),
            "checked_at": iso_utc(checked),
        })
    rank = {"expired": 0, "critical": 1, "warning": 2, "ok": 3, None: 4}
    items.sort(key=lambda i: (not i["enabled"], rank[(i["licence"] or {}).get("level")],
                              (i["licence"] or {}).get("days_left") or 10 ** 6, str(i["array_name"]).lower()))
    live = [i for i in items if i["enabled"]]
    counts = {lvl: sum(1 for i in live if (i["licence"] or {}).get("level") == lvl)
              for lvl in ("expired", "critical", "warning", "ok")}
    counts["unknown"] = sum(1 for i in live if not i["licence"])
    tot = lambda k: round(sum(i[k] or 0 for i in live), 3)
    return {"generated_at": iso_utc(now), "critical_days": CRITICAL_DAYS, "warn_days": HORIZON_DAYS["license"],
            "counts": counts, "totals": {"usable_tib": tot("usable_tib"), "used_tib": tot("used_tib"),
                                         "provisioned_tib": tot("provisioned_tib")},
            "sources": sources, "items": items}


@router.get("/cvo")
async def cvo_licensing():
    """CVO licence term per CVO (from ONTAP) with its usable / used / provisioned capacity."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get("cvo")
    if hit and now - hit[0] < 600:
        return hit[1]
    try:
        data = await run_in_threadpool(_cvo_collect)
    except Exception as e:
        raise HTTPException(502, f"CVO licence query failed: {type(e).__name__}: {str(e)[:200]}")
    with _lock:
        _cache["cvo"] = (now, data)
    return data


@router.get("/pure1")
async def pure1_licensing():
    """Pure1 Evergreen licences (reserved vs effective used), subscriptions and
    per-array support contracts, as last collected (services/pure1.py, daily)."""
    from app.services import pure1
    try:
        data = await run_in_threadpool(pure1.read_all)
    except Exception as e:
        raise HTTPException(502, f"Pure1 data unavailable: {type(e).__name__}: {str(e)[:200]}")
    today = datetime.now(timezone.utc).date()

    def days_left(d):
        return (d - today).days if d else None

    licenses = []
    for l in data["pure1_licenses"]:
        reserved, used = _tib(l.get("reserved_bytes")), _tib(l.get("effective_used_bytes"))
        licenses.append({
            "name": l.get("name"), "subscription": l.get("subscription_name"),
            "service_tier": l.get("service_tier"),
            "start_date": l.get("start_date"), "expiration_date": l.get("expiration_date"),
            "days_left": days_left(l.get("expiration_date")),
            "reserved_tib": reserved, "effective_used_tib": used,
            "used_pct": round(used / reserved * 100, 1) if reserved and used is not None else None,
            "on_demand_avg_tib": _tib(l.get("on_demand_avg_bytes")),
            "data_reduction": round(l["data_reduction"], 2) if l.get("data_reduction") else None,
            "array_count": _licence_arrays(l, data),
            "arrays": sorted(a.get("array_name") or a["name"] for a in data["pure1_assets"]
                             if a.get("license_name") == l.get("name")),
        })
    subscriptions = [{**{k: sub.get(k) for k in ("name", "service", "status", "start_date",
                                                 "expiration_date", "term_months")},
                      "days_left": days_left(sub.get("expiration_date"))}
                     for sub in data["pure1_subscriptions"]]
    arrays = [{**{k: a.get(k) for k in ("name", "array_name", "model", "license_name", "subscription_name",
                                        "activation_date", "support_start", "support_end")},
               "support_days_left": days_left(a.get("support_end"))}
              for a in data["pure1_assets"]]
    collected = max((r.get("collected_at") for rows in data.values() for r in rows if r.get("collected_at")),
                    default=None)
    return {"collected_at": iso_utc(collected), "licenses": licenses,
            "subscriptions": sorted(subscriptions, key=lambda x: (x["expiration_date"] is None, x["expiration_date"] or today)),
            "arrays": sorted(arrays, key=lambda x: x["name"]),
            "note": "Evergreen//One capacity is effective (after data reduction), not physical."}


@router.get("/expiring")
async def expiring():
    """Licences, support, certificates and end-of-support dates expired or expiring soon."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get("expiring")
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    try:
        data = await run_in_threadpool(_collect)
    except Exception as e:
        raise HTTPException(502, f"Lifecycle query failed: {type(e).__name__}: {str(e)[:200]}")
    with _lock:
        _cache["expiring"] = (now, data)
    return data
