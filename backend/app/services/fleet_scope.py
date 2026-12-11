"""
Fleet scope — ONE definition of "the fleet" for every aggregate.

Dashboard, Capacity, Fleet, the arrays table, daily_stats and the forecast used to
each decide for themselves which metrics_current rows to count, so the same fleet
showed 97, 99, 101 and 103 arrays and three different utilisation figures. They
now all read this module.

An array identity is in exactly one state:

  disabled   managed_arrays.enabled = 0                  -> not shown, not counted
  duplicate  another identity of the SAME NetApp cluster  -> not shown, not counted
  never      enabled, but no metrics_current row yet      -> listed as Offline / "never collected"
  stale      metrics_current.collected_at older than FLEET_FRESHNESS_HOURS (24 h)
                                                          -> listed (flagged stale), NOT in
                                                             capacity/utilisation/perf totals
  reporting  everything else                              -> listed and counted

"Members" = never + stale + reporting: the array count, alert/volume/host counts.
"Reporting" = the arrays whose capacity and performance are summed.

Duplicate NetApp identities
---------------------------
Each AFF-A400 cluster is registered three times: the hand-added cluster-management
name (`*-a400-cluster-mgmt.corp.intranet`) and both node names (`na*p01n1-rc`,
`na*p01n2-rc`) that the nightly DimStorageFinance sync (services/inventory.py)
re-asserts. ONTAP's REST API is cluster-wide, so all three rows carry identical
capacity, volumes and alerts. The collector records the cluster UUID (GET
/api/cluster) in the array's hardware inventory document; identities sharing a UUID
— or, for rows written before the UUID was recorded, the same set of node names —
are one cluster. Because this is decided at read time from what each identity
reports, it survives the inventory sync re-adding or re-enabling node rows.

The counted identity is chosen deterministically, in this order:
  1. a fresh (reporting) identity beats a stale one — if one node's management LIF
     is down, the cluster keeps being counted through a partner identity;
  2. an identity backed by the DimStorageFinance inventory (has array_serial)
     beats a hand-added one — it carries the model, site and serial the reports
     group by, and the nightly sync keeps it up to date;
  3. lowest array_name (case-insensitive) — a stable tie-break.
"""

import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional

from app.collectors import health as health_mod
from app.core.config import get_settings
from app.services import array_lifecycle, capacity_policy
from app.db.session import get_db_cursor, rows_to_dicts

logger = logging.getLogger("usm.fleet_scope")
settings = get_settings()
SCHEMA = settings.db_schema

TIB = 1099511627776.0  # bytes per TiB — every *_tb value the API returns is TiB

REPORTING, STALE, NEVER, DUPLICATE, DISABLED = "reporting", "stale", "never", "duplicate", "disabled"
MEMBER_STATES = (REPORTING, STALE, NEVER)


@dataclass
class ArrayState:
    name: str
    vendor: Optional[str] = None
    group: Optional[str] = None
    model: Optional[str] = None
    serial: Optional[str] = None
    managed: bool = False           # has a managed_arrays row
    enabled: bool = True
    has_metrics: bool = False
    collected_at: Optional[str] = None
    age_s: Optional[float] = None   # seconds since collected_at
    duplicate_of: Optional[str] = None
    cluster_size: int = 1           # identities registered for this array's cluster
    eol: Optional[str] = None       # array_lifecycle.EOSL / PHASE_OUT: totals count used only
    eosl_date: Optional[str] = None

    @property
    def status(self) -> str:
        if not self.enabled:
            return DISABLED
        if self.duplicate_of:
            return DUPLICATE
        if not self.has_metrics:
            return NEVER
        if self.age_s is None or self.age_s > _freshness_s():
            return STALE
        return REPORTING

    @property
    def fresh(self) -> bool:
        return self.has_metrics and self.age_s is not None and self.age_s <= _freshness_s()


def _freshness_s() -> float:
    return float(settings.fleet_freshness_hours) * 3600.0


class FleetScope:
    def __init__(self, states: Dict[str, ArrayState]):
        self.states = states

    def get(self, name: str) -> Optional[ArrayState]:
        return self.states.get(name)

    def status(self, name: str) -> str:
        """Status of an array name. A name with no managed_arrays row and no
        metrics row (e.g. alerts for an array we no longer know) counts as a
        member, which matches the old 'everything not disabled' behaviour."""
        st = self.states.get(name)
        return st.status if st else NEVER

    def row_status(self, name: str, collected_at) -> str:
        """Status for a metrics_current row read after this scope was cached: an
        array that started reporting since then is judged by its own timestamp
        instead of showing as never collected."""
        st = self.status(name)
        if st != NEVER:
            return st
        age = health_mod.age_seconds(collected_at)
        return REPORTING if age is not None and age <= _freshness_s() else STALE

    def names(self, *statuses: str) -> List[str]:
        return sorted((n for n, s in self.states.items() if s.status in statuses), key=str.lower)

    @property
    def excluded(self) -> set:
        """Identities that must never be counted: disabled + duplicate."""
        return {n for n, s in self.states.items() if s.status in (DISABLED, DUPLICATE)}

    def is_member(self, name: str) -> bool:
        return self.status(name) in MEMBER_STATES

    def eol(self, name: str) -> Optional[str]:
        """End-of-life reason (array_lifecycle.EOSL / PHASE_OUT) or None."""
        st = self.states.get(name)
        return st.eol if st else None

    def eol_names(self, *statuses: str) -> List[str]:
        """End-of-life arrays, optionally only those in the given statuses."""
        return sorted((n for n, s in self.states.items()
                       if s.eol and (not statuses or s.status in statuses)), key=str.lower)

    def counts(self) -> dict:
        out = {k: 0 for k in (REPORTING, STALE, NEVER, DUPLICATE, DISABLED)}
        for s in self.states.values():
            out[s.status] += 1
        return out


# ── loading ───────────────────────────────────────────────────────────────────

def _cluster_keys(inventory_json) -> List[str]:
    """Identity keys of the ONTAP cluster behind a hardware-inventory document:
    the cluster UUID the collector records, and the sorted node names (fallback
    for documents written before the UUID was recorded)."""
    try:
        inv = json.loads(inventory_json or "{}")
    except (TypeError, ValueError):
        return []
    keys = []
    cluster = inv.get("cluster") or {}
    if cluster.get("uuid"):
        keys.append(f"uuid:{cluster['uuid']}")
    nodes = sorted(str(g.get("id")) for g in inv.get("groups") or []
                   if isinstance(g, dict) and g.get("kind") == "node" and g.get("id"))
    if nodes:
        keys.append("nodes:" + ",".join(nodes))
    return keys


def _mark_duplicates(states: Dict[str, ArrayState], keys_by_name: Dict[str, List[str]]) -> None:
    """Union identities that share a cluster key; keep one per cluster."""
    parent: Dict[str, str] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner: Dict[str, str] = {}
    for name, keys in keys_by_name.items():
        st = states.get(name)
        if not st or not st.enabled:
            continue  # a disabled identity is already excluded; never let it "win"
        for k in keys:
            if k in owner:
                parent[find(name)] = find(owner[k])
            else:
                owner[k] = name
                find(name)

    clusters: Dict[str, List[str]] = {}
    for name in parent:
        clusters.setdefault(find(name), []).append(name)
    for members in clusters.values():
        if len(members) < 2:
            continue
        ranked = sorted(members, key=lambda n: (
            0 if states[n].fresh else 1,
            0 if (states[n].serial or "").strip() else 1,
            n.lower(),
        ))
        keep = ranked[0]
        for n in members:
            states[n].cluster_size = len(members)
            if n != keep:
                states[n].duplicate_of = keep


def _load() -> FleetScope:
    states: Dict[str, ArrayState] = {}
    cols = ("SELECT array_name, vendor, group_label, model, array_serial, enabled, "
            "site, technology, eosl_date{} FROM " + f"{SCHEMA}.managed_arrays WITH (NOLOCK)")
    try:
        with get_db_cursor() as cursor:
            cursor.execute(cols.format(", phase_out"))
            managed = rows_to_dicts(cursor, cursor.fetchall())
    except Exception as e:  # phase_out not migrated yet (collector runs migrations): EOSL rule only
        logger.warning(f"managed_arrays.phase_out unreadable, EOSL-only EOL rule: {type(e).__name__}")
        with get_db_cursor() as cursor:
            cursor.execute(cols.format(""))
            managed = rows_to_dicts(cursor, cursor.fetchall())
    with get_db_cursor() as cursor:
        for r in managed:
            name = r.get("array_name")
            if not name:
                continue
            en = r.get("enabled")
            states[name] = ArrayState(
                name=name, vendor=r.get("vendor"), group=r.get("group_label"),
                model=r.get("model"), serial=r.get("array_serial"), managed=True,
                enabled=True if en is None else bool(en),
                eol=array_lifecycle.eol_reason(r.get("group_label"), r.get("site"), r.get("technology"),
                                               r.get("eosl_date"), r.get("phase_out")),
                eosl_date=None if r.get("eosl_date") is None else str(r.get("eosl_date"))[:10],
            )

        cursor.execute(f"SELECT array_name, vendor, collected_at FROM {SCHEMA}.metrics_current WITH (NOLOCK)")
        for name, vendor, collected_at in cursor.fetchall():
            st = states.get(name) or states.setdefault(name, ArrayState(name=name, vendor=vendor))
            st.vendor = st.vendor or vendor
            st.has_metrics = True
            st.collected_at = None if collected_at is None else str(collected_at)
            st.age_s = health_mod.age_seconds(collected_at)

        keys_by_name: Dict[str, List[str]] = {}
        try:
            cursor.execute(
                f"SELECT array_name, inventory FROM {SCHEMA}.hardware_inventory WITH (NOLOCK) "
                f"WHERE vendor = 'netapp'"
            )
            for name, inv in cursor.fetchall():
                if name in states and states[name].has_metrics:
                    keys_by_name[name] = _cluster_keys(inv)
        except Exception as e:  # table missing on a fresh schema: no de-duplication
            logger.warning(f"cluster identity read skipped: {e}")
    _mark_duplicates(states, keys_by_name)
    return FleetScope(states)


_cache_lock = threading.Lock()
_cache: dict = {}
_TTL = 30


def load_scope(max_age: float = _TTL) -> FleetScope:
    """The current fleet scope, cached for `max_age` seconds (3 small queries)."""
    hit = _cache.get("scope")
    if hit and time.monotonic() - hit[0] < max_age:
        return hit[1]
    with _cache_lock:
        hit = _cache.get("scope")
        if hit and time.monotonic() - hit[0] < max_age:
            return hit[1]
        scope = _load()
        _cache["scope"] = (time.monotonic(), scope)
        return scope


# ── aggregates ────────────────────────────────────────────────────────────────

# One "active alert" = one open problem: the latest open, unsuppressed row per
# (array, event, component). NetApp EMS (and some other sources) store every firing
# of an event as its own row, so counting rows put e.g. 1,803 identical "cooling
# scan has not run" alerts on one array. The repeats stay in the table (they feed
# the Occurrences column and the Resolved/All history); counts and the Active list
# use this.
def open_alert_groups_sql(where: str = "") -> str:
    """Derived-table SQL: one row per active alert (latest open row per array +
    event + component), with columns id, array_name, event, severity (lower-cased),
    opened.
    `where` adds AND-conditions on the messages table aliased `m0`."""
    extra = f" AND {where}" if where else ""
    return (
        f"(SELECT id, array_name, event, LOWER(severity) AS severity, opened FROM ("
        f"SELECT m0.id, m0.array_name, m0.event, m0.severity, m0.opened, ROW_NUMBER() OVER ("
        f"PARTITION BY m0.array_name, m0.event, COALESCE(m0.component_name, '') "
        f"ORDER BY m0.id DESC) AS rn "
        f"FROM {SCHEMA}.messages m0 WITH (NOLOCK) "
        f"WHERE m0.resolved = 0 AND m0.suppressed = 0{extra}) g0 WHERE g0.rn = 1)"
    )

def _f(v) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _avg_nonzero(values: Iterable) -> Optional[float]:
    """Mean of the reported values. Arrays that don't report a metric store 0 (or
    NULL), which would drag a fleet latency average toward 0 — skip both, and
    return None when nobody reported."""
    vals = [x for x in (_f(v) for v in values) if x is not None and x > 0]
    return sum(vals) / len(vals) if vals else None


def capacity_totals(rows: Iterable[dict], scope: Optional["FleetScope"] = None) -> dict:
    """Capacity-weighted totals over metrics_current rows (bytes in, TiB out).
    Utilisation is SUM(used)/SUM(usable) — never an average of per-array %.
    With a scope, end-of-life arrays add only their used capacity (array_lifecycle)."""
    rows = list(rows)
    vendor_total = total = used = exempt = eol_free = 0.0
    eol_n = 0
    for r in rows:
        t, u = _f(r.get("capacity_total")) or 0.0, _f(r.get("capacity_used")) or 0.0
        reason = scope.eol(r.get("array_name")) if scope else None
        vendor_total += t
        used += u
        total += array_lifecycle.counted_usable(t, u, reason)
        if reason:
            eol_n += 1
            exempt += u
            eol_free += max(t - u, 0.0)
    # Data reduction weighted by used capacity: sum(logical) / sum(physical).
    dr_pairs = [(_f(r.get("data_reduction")), _f(r.get("capacity_used")) or 0.0) for r in rows]
    dr_pairs = [(d, u) for d, u in dr_pairs if d is not None and d > 0 and u > 0]
    dr_w = sum(u for _, u in dr_pairs)
    return {
        "arrays": len(rows),
        "total_capacity_tb": total / TIB,
        "total_used_tb": used / TIB,
        "utilization_pct": (used / total * 100.0) if total > 0 else None,
        # capacity policy: usable less the operating reserve, and used / that
        "effective_usable_tb": capacity_policy.effective_usable(total, exempt) / TIB,
        "effective_utilization_pct": capacity_policy.effective_util_pct(used, total, exempt),
        # end-of-life arrays: vendor usable before the rule, and the free space it removed
        "vendor_capacity_tb": vendor_total / TIB,
        "eol_arrays": eol_n,
        "eol_used_tb": exempt / TIB,
        "eol_excluded_tb": eol_free / TIB,
        "avg_data_reduction": (sum(d * u for d, u in dr_pairs) / dr_w) if dr_w > 0 else None,
    }


def fleet_summary(scope: Optional[FleetScope] = None) -> dict:
    """Every fleet-level figure, computed one way. Backs /arrays/fleet-stats and
    the nightly daily_stats row (so the trend/forecast match the dashboard)."""
    scope = scope or load_scope()
    with get_db_cursor() as cursor:
        cursor.execute(f"SELECT * FROM {SCHEMA}.metrics_current WITH (NOLOCK)")
        mc = rows_to_dicts(cursor, cursor.fetchall())
        cursor.execute(
            f"SELECT a.array_name, a.severity, COUNT(*) AS n "
            f"FROM {open_alert_groups_sql()} a "
            f"GROUP BY a.array_name, a.severity"
        )
        alerts = cursor.fetchall()
        cursor.execute(f"SELECT array_name, COUNT(*) FROM {SCHEMA}.volumes_cache WITH (NOLOCK) GROUP BY array_name")
        vols = cursor.fetchall()
        cursor.execute(f"SELECT array_name, COUNT(*) FROM {SCHEMA}.hosts_cache WITH (NOLOCK) GROUP BY array_name")
        hosts = cursor.fetchall()

    excluded = scope.excluded
    reporting = [r for r in mc if scope.status(r.get("array_name")) == REPORTING]
    cap = capacity_totals(reporting, scope)

    sev = {"critical": 0, "warning": 0, "info": 0}
    for name, severity, n in alerts:
        if name in excluded:
            continue
        key = severity if severity in ("critical", "warning") else "info"
        sev[key] += int(n or 0)

    counts = scope.counts()
    members = counts[REPORTING] + counts[STALE] + counts[NEVER]
    total_iops = sum((_f(r.get("read_iops")) or 0) + (_f(r.get("write_iops")) or 0) for r in reporting)
    return {
        # one array count: every enabled, de-duplicated identity (incl. stale / never collected)
        "total_arrays": members,
        "reporting_arrays": counts[REPORTING],
        "stale_arrays": counts[STALE],
        "never_collected_arrays": counts[NEVER],
        "duplicate_identities": counts[DUPLICATE],
        "stale_array_names": scope.names(STALE),
        "never_collected_array_names": scope.names(NEVER),
        "freshness_hours": settings.fleet_freshness_hours,
        # capacity (reporting arrays only), TiB
        "total_capacity_tb": cap["total_capacity_tb"],
        "total_used_tb": cap["total_used_tb"],
        "utilization_pct": cap["utilization_pct"],
        # kept for older clients: now the same capacity-weighted figure
        "avg_utilization_pct": cap["utilization_pct"],
        # capacity policy (services/capacity_policy): usable less the reserve;
        # utilisation against it is what the UI shows and colours
        "effective_usable_tb": cap["effective_usable_tb"],
        "effective_utilization_pct": cap["effective_utilization_pct"],
        "capacity_reserve_pct": capacity_policy.reserve_pct(),
        # end-of-life arrays (array_lifecycle) count used only in the totals above
        "vendor_capacity_tb": cap["vendor_capacity_tb"],
        "eol_arrays": cap["eol_arrays"],
        "eol_used_tb": cap["eol_used_tb"],
        "eol_excluded_tb": cap["eol_excluded_tb"],
        "eol_array_names": scope.eol_names(REPORTING),
        "avg_data_reduction": cap["avg_data_reduction"],
        # performance (reporting arrays; zeros = "not reported", ignored)
        "total_iops": int(total_iops),
        "avg_read_latency_us": _avg_nonzero(r.get("read_latency_us") for r in reporting),
        "avg_write_latency_us": _avg_nonzero(r.get("write_latency_us") for r in reporting),
        # counts across members (a stale array's open alerts still matter); one per
        # array + event + component (open_alert_groups_sql), same as the Alerts page
        "active_alerts": sev["critical"] + sev["warning"] + sev["info"],
        "critical_alerts": sev["critical"],
        "warning_alerts": sev["warning"],
        "info_alerts": sev["info"],
        "total_volumes": sum(int(n or 0) for name, n in vols if name not in excluded),
        "total_hosts": sum(int(n or 0) for name, n in hosts if name not in excluded),
    }
