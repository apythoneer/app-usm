"""
SAN fabric API: which switch ports carry ORBITS hosts and arrays, and which fabric problems
affect them.

  GET /san/summary          alert counts, fabric coverage of ORBITS WWNs, the worst alerts,
                            open hardware event counts
  GET /san/alerts           fabric alerts, worst first, each with the ORBITS hosts and arrays
                            logged in behind it; filter by level and kind
  GET /san/hw-events        switch and 7-Mode filer hardware events, open and recently cleared,
                            each switch port event with the hosts and arrays behind it
  GET /san/path             one host's SAN path: per WWN, the switch port it is logged into
                            (state, speed, optics), its zones and the array ports zoned with it

Sources (read-only; loaded by the storage-ops collection platform, Postgres only):
  brocade_bridge_port_login, cisco_bridge_flogi        which WWN is logged into which port
  brocade_dim_switch / _port, cisco_dim_switch / _port  switch and port names, state, speed
  brocade_bridge_effective_zone_member, cisco_bridge_zone_member   zoning
  brocade_fact_sfp_reading, cisco_fact_transceiver_dom optics (Rx / Tx power)
  brocade_fact_maps_violation                          MAPS rule violations (last 24 h)
  brocade_fact_health                                  switch health (MARGINAL monitors)
  ops_switch_hw_event, ops_bridge_hw_event            switch / 7-Mode filer hardware events
  "HPE_ArrayPort", "HITACHI_ArrayPort", pure_dim_port  array port WWNs
  hitachi_bridge_host_group_wwn                        Hitachi host WWNs (ORBITS has none)
ORBITS hosts_cache gives the host WWNs for HPE and Pure.

Alerts: an SFP past its alarm threshold on an Online port with a login is Critical, past
its warning threshold Warning (dark ports are skipped: thousands of unused SFPs sit in
warn). MAPS violations of the last 24 h are Warning, frame loss and Class 3 timeouts
(dropped frames) Critical; "…CLEAR" rules are skipped. A MARGINAL switch is Warning. Open
hardware events take their own severity (high = Critical, medium = Warning, info = Info; a shelf
"information condition" is Info whatever its severity says).
"""

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.san")
router = APIRouter(prefix="/san", tags=["san"])

CACHE_TTL_S = 15 * 60
MAPS_HOURS = 24
HOSTS_LISTED = 50
LEVELS = ("critical", "warning")
CRITICAL_RULES = ("FRAME_LOSS", "C3TXTO")
HW_DAYS = 90            # cleared hardware events kept for the history view
HW_LEVELS = ("critical", "warning", "info")
HW_WORDS = ((r"\bdn\b", "down"), (r"^env\s+", ""), (r"\baggr\b", "aggregate"), (r"\berrdisabled\b", "error-disabled"),
            (r"^charging\b", "battery charging"))

_cache: Dict[str, tuple] = {}
_lock = threading.Lock()

CUR = "is_current AND NOT is_deleted"
SQL = {
    "hitachi_wwn": f"SELECT target_key, host_group_name, wwn FROM stormart.hitachi_bridge_host_group_wwn WHERE {CUR}",
    "hpe_ports": """SELECT "PortWWPN", "ArrayNamekey", "NodeSlotPort" FROM stormart."HPE_ArrayPort"
                    WHERE "Date" = (SELECT max("Date") FROM stormart."HPE_ArrayPort") AND "PortProtocol" = 'FC'""",
    "hitachi_ports": """SELECT "PortWWPN", "ArrayNamekey", "CLPort" FROM stormart."HITACHI_ArrayPort"
                        WHERE "Date" = (SELECT max("Date") FROM stormart."HITACHI_ArrayPort")""",
    "pure_ports": f"SELECT target_key, port_name, wwn FROM stormart.pure_dim_port WHERE {CUR} AND wwn IS NOT NULL",
    "b_login": f"SELECT target_key, port_ref, device_wwpn FROM stormart.brocade_bridge_port_login WHERE {CUR}",
    "c_flogi": f"""SELECT target_key, interface, vsan_id, port_wwn, coalesce(device_alias, '')
                   FROM stormart.cisco_bridge_flogi WHERE {CUR}""",
    "b_switch": f"""SELECT target_key, switch_name, coalesce(fabric_wwn, ''), coalesce(model_name, ''), coalesce(location, '')
                    FROM stormart.brocade_dim_switch WHERE {CUR}""",
    "c_switch": f"""SELECT target_key, switch_name, coalesce(model, ''), coalesce(inventory_site, '')
                    FROM stormart.cisco_dim_switch WHERE {CUR}""",
    "b_port": f"""SELECT target_key, port_ref, coalesce(state, ''), coalesce(speed, ''), coalesce(port_name, '')
                  FROM stormart.brocade_dim_port WHERE {CUR}""",
    "c_port": f"""SELECT target_key, interface, coalesce(status, ''), coalesce(oper_speed, ''), coalesce(description, '')
                  FROM stormart.cisco_dim_port WHERE {CUR}""",
    "b_sfp": """SELECT DISTINCT ON (target_key, port_ref) target_key, port_ref, rx_power_uw, tx_power_uw,
                       thresholds -> 'RX Power', thresholds -> 'TX Power', collected_at
                FROM stormart.brocade_fact_sfp_reading WHERE snapshot_date >= CURRENT_DATE - 2
                ORDER BY target_key, port_ref, collected_at DESC""",
    "c_dom": """SELECT DISTINCT ON (target_key, interface) target_key, interface, rx_power_dbm,
                       rx_power_alarm_lo, rx_power_alarm_hi, rx_power_warn_lo, rx_power_warn_hi,
                       tx_power_dbm, tx_power_alarm_lo, tx_power_warn_lo, collected_at
                FROM stormart.cisco_fact_transceiver_dom WHERE snapshot_date >= CURRENT_DATE - 2
                ORDER BY target_key, interface, collected_at DESC""",
    "maps": f"""SELECT target_key, substring(object_name from '(\\d+/\\d+)'), split_part(object_name, ' ', 1),
                       category, rule_name, count(*), sum(coalesce(repeat_count, 1)), max(occurred_at),
                       (array_agg(triggered_value ORDER BY occurred_at DESC))[1]
                FROM stormart.brocade_fact_maps_violation
                WHERE occurred_at > now() - interval '{MAPS_HOURS} hours' AND rule_name NOT ILIKE '%clear%'
                GROUP BY 1, 2, 3, 4, 5""",
    "health": """SELECT DISTINCT ON (target_key) target_key, health_status, monitors, collected_at
                 FROM stormart.brocade_fact_health WHERE snapshot_date >= CURRENT_DATE - 2
                 ORDER BY target_key, collected_at DESC""",
    "hw": f"""SELECT coalesce(vendor, ''), coalesce(system, ''), coalesce(component, ''), coalesce(event, ''),
                    coalesce(target_key, ''), coalesce(severity, ''), coalesce(detail, ''), first_seen, last_seen,
                    occurrences, cleared_at
             FROM stormart.ops_switch_hw_event
             WHERE cleared_at IS NULL OR last_seen > now() - interval '{HW_DAYS} days'""",
    "bridge_hw": f"""SELECT coalesce(system, ''), coalesce(site, ''), coalesce(component, ''), coalesce(event, ''),
                           coalesce(severity, ''), coalesce(detail, ''), first_seen, last_seen, occurrences, cleared_at
                    FROM stormart.ops_bridge_hw_event
                    WHERE cleared_at IS NULL OR last_seen > now() - interval '{HW_DAYS} days'""",
    "b_zone": f"""SELECT fabric_wwn, zone_name, member FROM stormart.brocade_bridge_effective_zone_member
                  WHERE {CUR} AND member_type = 'wwn'""",
    "c_zone": f"""SELECT DISTINCT vsan_id, zone_name, member_pwwn FROM stormart.cisco_bridge_zone_member
                  WHERE {CUR} AND member_pwwn IS NOT NULL""",
}


def wwn(v) -> str:
    """10:00:00:90:fa:2c:44:1e -> 10000090FA2C441E."""
    return re.sub(r"[^0-9A-Fa-f]", "", str(v or "")).upper()


def _num(v) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _jlist(v) -> Optional[list]:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return None
    return v if isinstance(v, list) and len(v) >= 4 else None


def rate_sfp(rx: Optional[float], tx: Optional[float], rx_th, tx_th) -> Tuple[Optional[str], str]:
    """(level, reason) of a Brocade SFP; thresholds are [alarm lo, alarm hi, warn lo, warn hi] in µW."""
    worst, why = None, ""
    for name, val, th in (("Rx", rx, _jlist(rx_th)), ("Tx", tx, _jlist(tx_th))):
        if val is None or th is None:
            continue
        a_lo, a_hi, w_lo, w_hi = (float(x) for x in th[:4])
        if val < a_lo or val > a_hi:
            lvl, edge = "critical", f"{'below' if val < a_lo else 'above'} its alarm threshold ({a_lo if val < a_lo else a_hi:g} µW)"
        elif val < w_lo or val > w_hi:
            lvl, edge = "warning", f"{'below' if val < w_lo else 'above'} its warning threshold ({w_lo if val < w_lo else w_hi:g} µW)"
        else:
            continue
        if worst != "critical":
            worst, why = lvl, f"{name} power {val:g} µW, {edge}"
    return worst, why


def rate_dom(rx, a_lo, a_hi, w_lo, w_hi, tx, ta_lo, tw_lo) -> Tuple[Optional[str], str]:
    """(level, reason) of a Cisco transceiver (dBm)."""
    rx, tx = _num(rx), _num(tx)
    a_lo, a_hi, w_lo, w_hi, ta_lo, tw_lo = (_num(x) for x in (a_lo, a_hi, w_lo, w_hi, ta_lo, tw_lo))
    if rx is not None and ((a_lo is not None and rx < a_lo) or (a_hi is not None and rx > a_hi)):
        return "critical", f"Rx power {rx:g} dBm, outside its alarm range"
    if tx is not None and ta_lo is not None and tx < ta_lo:
        return "critical", f"Tx power {tx:g} dBm, below its alarm threshold ({ta_lo:g} dBm)"
    if rx is not None and ((w_lo is not None and rx < w_lo) or (w_hi is not None and rx > w_hi)):
        return "warning", f"Rx power {rx:g} dBm, outside its warning range"
    if tx is not None and tw_lo is not None and tx < tw_lo:
        return "warning", f"Tx power {tx:g} dBm, below its warning threshold ({tw_lo:g} dBm)"
    return None, ""


def rule_text(rule: str) -> str:
    """defALL_TARGET_PORTSITW_21 -> 'Invalid transmission words (array ports)'."""
    r = rule.upper()
    side = " (array ports)" if "TARGET_PORTS" in r else " (host ports)" if "HOST_PORTS" in r else ""
    for key, text in (("ITW", "Invalid transmission words"), ("C3TXTO", "Class 3 frame timeouts"),
                      ("FRAME_LOSS", "I/O frame loss"), ("IO_PERF_IMPACT", "I/O performance impact"),
                      ("IO_LATENCY", "I/O latency"), ("LOSS_SYNC", "Loss of sync"), ("LOSS_SIGNAL", "Loss of signal"),
                      ("CRC", "CRC errors"), ("LR_", "Link resets"), ("STUCKVC", "Stuck virtual channel"),
                      ("BOTTLENECK_TIMEOUT", "Bottleneck timeout"), ("RX_", "Receive utilisation high"),
                      ("TX_", "Transmit utilisation high"), ("SWITCHSEC", "Switch security"), ("_RX", "Receive utilisation high"),
                      ("_TX", "Transmit utilisation high")):
        if key in r:
            return text + side
    return rule + side


def first_value(trig) -> str:
    """MAPS repeats the triggered value per occurrence ("62 ITWs43 ITWs", "IO_X IO_X"): keep the first."""
    t = str(trig or "").strip()
    m = re.match(r"^(.+?)\1+$", t)
    if m:
        return m.group(1)
    return re.split(r"(?<=[A-Za-z%])(?=\d)", t)[0]


def _epoch(ts: Optional[str]) -> float:
    """ISO-8601 (as iso_utc writes it) -> epoch seconds; 0 when missing or unparseable."""
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return 0.0


def hw_level(severity: str, detail: str = "") -> str:
    """Platform severity -> alert level. Shelf 'information condition' events are logged as high
    but clear within one poll: they are Info."""
    if "information condition" in (detail or "").lower():
        return "info"
    sev = (severity or "").lower()
    return "critical" if sev in ("high", "critical") else "warning" if sev in ("medium", "warning") else "info"


def hw_title(event: str) -> str:
    """port_errdisabled -> Port errdisabled; 'eem:<ts> module-failure __lcm_module_failure' ->
    Module failure; 'eem:<ts> SM15_EEM_EVENT_TYPE_INFO __SM15_EEM_POLICY_SERDES_SYNC' -> Sm15 serdes sync."""
    ev = (event or "").strip()
    if ev.lower().startswith("eem:"):
        parts = ev.split()
        name = next((p for p in parts[1:] if ":" not in p and not p.startswith("__")
                     and "EEM_EVENT_TYPE" not in p.upper()), None)
        if name is None:
            tail = next((p for p in reversed(parts) if p.startswith("__")), parts[-1])
            name = re.sub(r"EEM_(POLICY_)?", "", tail.lstrip("_"), flags=re.I)
        ev = name
    ev = re.sub(r"[_\-]+", " ", ev).strip().lower()
    for pat, sub in HW_WORDS:
        ev = re.sub(pat, sub, ev)
    ev = ev.strip()
    return ev[:1].upper() + ev[1:] if ev else "Hardware event"


def _collect() -> dict:
    now = datetime.now(timezone.utc)
    st = get_settings()
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name, vendor, enabled FROM {st.db_schema}.managed_arrays")
        managed = {str(n).lower(): (n, (v or "").lower()) for n, v, e in cur.fetchall() if e}
        cur.execute(f"SELECT array_name, host_name, wwn FROM {st.db_schema}.hosts_cache")
        host_rows = cur.fetchall()

    sources: Dict[str, str] = {}

    def run(key: str):
        try:
            with get_db_cursor() as cur:
                cur.execute_native(SQL[key])
                rows = cur.fetchall()
            sources[key] = "ok"
            return rows
        except Exception as e:      # one missing source must not blank the page
            logger.warning(f"san source {key} unavailable: {type(e).__name__}: {str(e)[:160]}")
            sources[key] = "unavailable"
            return []

    def orbits(name_or_key: str) -> Optional[str]:
        m = managed.get(str(name_or_key or "").split(":", 1)[-1].lower())
        return m[0] if m else None

    # Who owns each WWN: ORBITS hosts (initiators) and array ports (targets).
    host_by_wwn: Dict[str, List[Tuple[str, str]]] = {}
    host_wwns: Dict[Tuple[str, str], List[str]] = {}

    def add_host(arr: str, host: str, w: str):
        w = wwn(w)
        if len(w) != 16:
            return
        k = (arr, host)
        if w not in host_wwns.setdefault(k, []):
            host_wwns[k].append(w)
            host_by_wwn.setdefault(w, []).append(k)

    for arr, host, ws in host_rows:
        a = orbits(arr)
        if a and ws:
            for w in str(ws).split(","):
                add_host(a, host, w)
    hitachi_hosts = {(orbits(a), str(h).lower()): h for a, h, _ in host_rows if orbits(a)}
    for tk, hg, w in run("hitachi_wwn"):
        a = orbits(tk)
        if a:
            add_host(a, hitachi_hosts.get((a, str(hg).lower()), hg), w)

    array_by_wwn: Dict[str, Tuple[str, str]] = {}
    for key in ("hpe_ports", "hitachi_ports", "pure_ports"):
        for row in run(key):
            if key == "pure_ports":
                tk, port, w = row
                arr = orbits(tk) or tk.split(":", 1)[-1]
            else:
                w, arr_key, port = row
                arr = orbits(arr_key) or arr_key
            if len(wwn(w)) == 16:
                array_by_wwn[wwn(w)] = (arr, port)

    # Fabric: switches, ports, logins.
    switches: Dict[str, dict] = {}
    for tk, name, fab, model, loc in run("b_switch"):
        switches[tk] = {"key": tk, "name": name or tk.split(":", 1)[-1], "vendor": "brocade",
                        "fabric": fab or None, "model": model or None, "site": loc or None}
    for tk, name, model, site in run("c_switch"):
        switches[tk] = {"key": tk, "name": name or tk.split(":", 1)[-1], "vendor": "cisco",
                        "fabric": None, "model": model or None, "site": site or None}

    ports: Dict[Tuple[str, str], dict] = {}
    for tk, ref, state, speed, pname in run("b_port"):
        ports[(tk, ref)] = {"state": state or None, "speed": speed or None, "name": pname or None}
    for tk, ifc, status, speed, desc in run("c_port"):
        ports[(tk, ifc)] = {"state": status or None, "speed": speed or None,
                            "name": desc if desc and desc.strip("- ") else None}   # NX-OS shows "--" for none

    logins: Dict[str, List[dict]] = {}              # wwn -> where it is logged in
    on_port: Dict[Tuple[str, str], List[str]] = {}  # (switch, port) -> wwns
    on_switch: Dict[str, set] = {}
    for tk, ref, w in run("b_login"):
        w = wwn(w)
        logins.setdefault(w, []).append({"switch_key": tk, "port": ref, "vsan": None, "alias": None})
        on_port.setdefault((tk, ref), []).append(w)
        on_switch.setdefault(tk, set()).add(w)
    for tk, ifc, vsan, w, alias in run("c_flogi"):
        w = wwn(w)
        logins.setdefault(w, []).append({"switch_key": tk, "port": ifc, "vsan": vsan, "alias": alias or None})
        on_port.setdefault((tk, ifc), []).append(w)
        on_switch.setdefault(tk, set()).add(w)

    def affected(wwns) -> dict:
        hosts = sorted({k for w in wwns for k in host_by_wwn.get(w, [])}, key=lambda k: (k[0].lower(), k[1].lower()))
        arrays = {array_by_wwn[w][0] for w in wwns if w in array_by_wwn} | {k[0] for k in hosts}
        return {"hosts": [{"array_name": a, "host_name": h} for a, h in hosts[:HOSTS_LISTED]],
                "hosts_total": len(hosts),
                "array_ports": sorted({f"{array_by_wwn[w][0]} {array_by_wwn[w][1]}" for w in wwns if w in array_by_wwn}),
                "arrays": sorted(arrays, key=str.lower)}

    def sw(tk: str) -> dict:
        return switches.get(tk) or {"key": tk, "name": tk.split(":", 1)[-1], "vendor": tk.split(":", 1)[0],
                                    "fabric": None, "model": None, "site": None}

    alerts: List[dict] = []
    optics: Dict[Tuple[str, str], dict] = {}

    def alert(level, kind, tk, port, title, detail, last, wwns, **extra):
        s = sw(tk)
        a = {"id": f"{kind}|{tk}|{port or ''}|{extra.get('rule', '')}", "level": level, "kind": kind,
             "switch": s["name"], "switch_key": tk, "switch_vendor": s["vendor"], "site": s["site"],
             "port": port, "port_name": (ports.get((tk, port)) or {}).get("name") if port else None,
             "title": title, "detail": detail, "last_seen": iso_utc(last), **affected(wwns), **extra}
        alerts.append(a)

    for tk, ref, rx, tx, rx_th, tx_th, col in run("b_sfp"):
        lvl, why = rate_sfp(_num(rx), _num(tx), rx_th, tx_th)
        optics[(tk, ref)] = {"rx": _num(rx), "tx": _num(tx), "unit": "µW", "level": lvl, "reason": why or None}
        if lvl and (ports.get((tk, ref)) or {}).get("state") == "Online" and on_port.get((tk, ref)):
            alert(lvl, "optics", tk, ref, "SFP optical power out of range", why, col, on_port[(tk, ref)])
    for tk, ifc, rx, a_lo, a_hi, w_lo, w_hi, tx, ta_lo, tw_lo, col in run("c_dom"):
        lvl, why = rate_dom(rx, a_lo, a_hi, w_lo, w_hi, tx, ta_lo, tw_lo)
        optics[(tk, ifc)] = {"rx": _num(rx), "tx": _num(tx), "unit": "dBm", "level": lvl, "reason": why or None}
        if lvl and on_port.get((tk, ifc)):
            alert(lvl, "optics", tk, ifc, "Transceiver optical power out of range", why, col, on_port[(tk, ifc)])

    # One alert per switch port and kind of violation (rules differ only by threshold: C3TXTO_6 / _10).
    viol: Dict[tuple, dict] = {}
    for tk, ref, ptype, cat, rule, n, reps, last, trig in run("maps"):
        k = (tk, ref, rule_text(rule or ""))
        v = viol.setdefault(k, {"rules": [], "n": 0, "reps": 0, "last": None, "trig": None, "cat": cat,
                                "isl": (ptype or "").upper().startswith("E-PORT")})
        v["rules"].append(rule)
        v["n"] += int(n or 0)
        v["reps"] = max(v["reps"], int(reps or n or 0))
        if last and (v["last"] is None or last > v["last"]):
            v["last"], v["trig"] = last, trig
    for (tk, ref, text), v in viol.items():
        lvl = "critical" if any(c in (r or "").upper() for r in v["rules"] for c in CRITICAL_RULES) else "warning"
        alert(lvl, "maps", tk, ref, text,
              f"{v['reps']:,} in {MAPS_HOURS} h{' on an inter-switch link' if v['isl'] else ''}"
              + (f"; last: {first_value(v['trig'])[:60]}" if v["trig"] else ""), v["last"],
              on_port.get((tk, ref), []) if ref else [],
              rule=", ".join(sorted(set(filter(None, v["rules"])))), category=v["cat"], isl=v["isl"], events=v["n"])

    marginal = 0
    for tk, status, monitors, col in run("health"):
        if (status or "").upper() != "MARGINAL":
            continue
        marginal += 1
        mons = monitors if isinstance(monitors, dict) else json.loads(monitors) if isinstance(monitors, str) else {}
        bad = [k.replace(" monitor", "") for k, v in (mons or {}).items() if str(v).upper() != "HEALTHY"]
        alert("warning", "switch_health", tk, None, "Switch health MARGINAL",
              ("Marginal: " + ", ".join(bad)) if bad else "Switch reports MARGINAL", col, on_switch.get(tk, set()))

    # Hardware events: open ones are fabric alerts; open and recently cleared ones form the history.
    hw_events: List[dict] = []
    for vendor, system, comp, event, tk, sev, detail, first, last, occ, cleared in run("hw"):
        tk = tk or f"{vendor}:{system}".lower()
        is_port = bool(re.match(r"^(fc|eth)?\d+/\d+$", comp or ""))
        wwns = on_port.get((tk, comp), []) if is_port else on_switch.get(tk, set())
        lvl, title = hw_level(sev, detail), hw_title(event)
        if cleared is None and lvl in LEVELS:
            alert(lvl, "hw_event", tk, comp if is_port else None, title,
                  detail or comp, last, wwns, first_seen=iso_utc(first), component=comp)
        s = sw(tk)
        # Port events: who is behind that port. Switch-wide events name the arrays only.
        aff = affected(wwns) if is_port or cleared is None else {"hosts": [], "hosts_total": 0,
                                                                  "array_ports": [], "arrays": []}
        hw_events.append({
            "id": f"switch|{tk}|{comp}|{event}|{iso_utc(first)}", "source": "switch", "level": lvl,
            "system": s["name"], "system_key": tk, "vendor": s["vendor"] or vendor or None, "site": s["site"],
            "component": comp or None, "port": comp if is_port else None,
            "port_name": (ports.get((tk, comp)) or {}).get("name") if is_port else None,
            "title": title, "severity": sev or None, "detail": detail or None,
            "first_seen": iso_utc(first), "last_seen": iso_utc(last), "cleared_at": iso_utc(cleared),
            "active": cleared is None, "occurrences": int(occ or 1), "monitored": None,
            # EEM entries are one-off switch log lines: the platform clears them when it reads them.
            "log_event": (event or "").lower().startswith("eem:"),
            "arrays": aff["arrays"], "hosts": aff["hosts"], "hosts_total": aff["hosts_total"]})
    for system, site, comp, event, sev, detail, first, last, occ, cleared in run("bridge_hw"):
        comp = re.sub(r"\s+is$", "", comp or "")          # "NVRAM6-battery-1 is" (parsed from "... is charging")
        hw_events.append({
            "id": f"filer|{system}|{comp}|{event}|{iso_utc(first)}", "source": "filer",
            "level": hw_level(sev, detail), "system": orbits(system) or system, "system_key": system,
            "vendor": "netapp", "site": site or None, "component": comp or None, "port": None, "port_name": None,
            "title": hw_title(event), "severity": sev or None, "detail": detail or None,
            "first_seen": iso_utc(first), "last_seen": iso_utc(last), "cleared_at": iso_utc(cleared),
            "active": cleared is None, "occurrences": int(occ or 1), "monitored": orbits(system) is not None,
            "log_event": False,
            "arrays": [], "hosts": [], "hosts_total": 0})
    hw_events.sort(key=lambda e: (not e["active"], HW_LEVELS.index(e["level"]), -_epoch(e["last_seen"])))

    alerts.sort(key=lambda a: (LEVELS.index(a["level"]), -len(a["arrays"]), -a["hosts_total"], a["switch"], a["port"] or ""))

    # Zones: wwn -> [(fabric, zone)], zone -> members.
    zones_of: Dict[str, List[Tuple[str, str]]] = {}
    members: Dict[Tuple[str, str], List[str]] = {}
    for fab, zone, m in run("b_zone"):
        k = (fab or "", zone)
        members.setdefault(k, []).append(wwn(m))
    for vsan, zone, m in run("c_zone"):
        k = (f"vsan {vsan}", zone)
        members.setdefault(k, []).append(wwn(m))
    for k, ms in members.items():
        for m in set(ms):
            zones_of.setdefault(m, []).append(k)

    # Coverage: ORBITS host WWNs logged into the fabric, and hosts on one fabric only.
    all_wwns = set(host_by_wwn)
    logged = {w for w in all_wwns if w in logins}

    def fabric_of(l: dict) -> str:
        s = sw(l["switch_key"])
        return s["fabric"] or (f"vsan {l['vsan']}" if l.get("vsan") is not None else s["key"])

    single = 0
    multi_wwn_hosts = 0
    host_issues: List[dict] = []
    for (arr, host), ws in host_wwns.items():
        ls = [l for w in ws for l in logins.get(w, [])]
        if not ls:
            host_issues.append({"array_name": arr, "host_name": host, "issue": "not_logged_in", "wwns": len(ws),
                                "logged_in": 0, "fabric": None, "switches": []})
        elif len(ws) >= 2:
            multi_wwn_hosts += 1
            fabs = {fabric_of(l) for l in ls}
            if len(fabs) == 1:
                single += 1
                host_issues.append({"array_name": arr, "host_name": host, "issue": "single_fabric", "wwns": len(ws),
                                    "logged_in": sum(1 for w in ws if w in logins), "fabric": next(iter(fabs)),
                                    "switches": sorted({sw(l["switch_key"])["name"] for l in ls})})
    host_issues.sort(key=lambda h: (h["issue"], h["array_name"].lower(), h["host_name"].lower()))

    counts = {lv: sum(1 for a in alerts if a["level"] == lv) for lv in LEVELS}
    by_kind: Dict[str, int] = {}
    for a in alerts:
        by_kind[a["kind"]] = by_kind.get(a["kind"], 0) + 1
    hit_hosts = {(h["array_name"], h["host_name"]) for a in alerts for h in a["hosts"]}
    hit_arrays = {x for a in alerts for x in a["arrays"]}
    return {
        "generated_at": iso_utc(now),
        "counts": counts,
        "by_kind": by_kind,
        "switches": {"total": len(switches), "marginal": marginal},
        "coverage": {"host_wwns": len(all_wwns), "logged_in": len(logged), "hosts": len(host_wwns),
                     "hosts_logged_in": sum(1 for ws in host_wwns.values() if any(w in logins for w in ws)),
                     "single_fabric_hosts": single, "multi_wwn_hosts": multi_wwn_hosts},
        "affected": {"hosts": len(hit_hosts), "arrays": len(hit_arrays)},
        "maps_hours": MAPS_HOURS,
        "sources": sources,
        "alerts": alerts,
        "host_issues": host_issues,
        "hw_events": hw_events,
        "hardware": {
            "open": {lv: sum(1 for e in hw_events if e["active"] and e["level"] == lv) for lv in HW_LEVELS},
            # Open critical events on switches and monitored filers, for Overview's Needs attention.
            "critical": [{k: e[k] for k in ("source", "system", "component", "port", "title", "detail", "first_seen",
                                             "arrays", "hosts_total")}
                         for e in hw_events if e["active"] and e["level"] == "critical"
                         and (e["source"] == "switch" or e["monitored"])][:5],
        },
        # Kept for /san/path; never returned whole.
        "_idx": {"host_wwns": host_wwns, "logins": logins, "switches": switches, "ports": ports, "optics": optics,
                 "zones_of": zones_of, "members": members, "array_by_wwn": array_by_wwn, "host_by_wwn": host_by_wwn,
                 "alerts_by_port": _alerts_by_port(alerts)},
    }


def _alerts_by_port(alerts: List[dict]) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    for a in alerts:
        key = f"{a['switch_key']}|{a['port'] or ''}"
        out.setdefault(key, []).append({"level": a["level"], "title": a["title"], "detail": a["detail"]})
    return out


def host_path(d: dict, array: str, host: str) -> dict:
    ix = d["_idx"]
    key = next((k for k in ix["host_wwns"] if k[0].lower() == array.lower() and k[1].lower() == host.lower()), None)
    if not key:
        return {"array_name": array, "host_name": host, "known": False, "wwns": [], "fabrics": 0}
    out, fabrics = [], set()
    for w in ix["host_wwns"][key]:
        ls = []
        for l in ix["logins"].get(w, []):
            s = ix["switches"].get(l["switch_key"]) or {"name": l["switch_key"].split(":", 1)[-1], "fabric": None, "vendor": None}
            fab = s.get("fabric") or (f"vsan {l['vsan']}" if l.get("vsan") is not None else l["switch_key"])
            fabrics.add(fab)
            p = ix["ports"].get((l["switch_key"], l["port"])) or {}
            ls.append({"switch": s["name"], "switch_key": l["switch_key"], "switch_vendor": s.get("vendor"),
                       "fabric": fab, "port": l["port"], "vsan": l.get("vsan"), "state": p.get("state"),
                       "speed": p.get("speed"), "port_name": p.get("name"),
                       "optics": ix["optics"].get((l["switch_key"], l["port"])),
                       "alerts": ix["alerts_by_port"].get(f"{l['switch_key']}|{l['port']}", [])
                       + ix["alerts_by_port"].get(f"{l['switch_key']}|", [])})
        zs, peers = [], {}
        for zk in ix["zones_of"].get(w, []):
            zs.append(zk[1])
            for m in ix["members"].get(zk, []):
                if m != w and m in ix["array_by_wwn"]:
                    arr, port = ix["array_by_wwn"][m]
                    peers[m] = {"array_name": arr, "port": port, "wwn": m, "logged_in": m in ix["logins"]}
        out.append({"wwn": w, "logins": ls, "zones": sorted(set(zs)),
                    "array_ports": sorted(peers.values(), key=lambda p: (p["array_name"], str(p["port"])))})
    logged = [x for x in out if x["logins"]]
    if not logged:
        verdict, why = "not_logged_in", "None of its WWNs is logged into a monitored switch"
    elif len(fabrics) == 1 and len(out) > 1:
        verdict, why = "single_fabric", "All of its logins are on one fabric: no fabric redundancy"
    elif len(logged) < len(out):
        verdict, why = "partial", f"{len(logged)} of its {len(out)} WWNs are logged in"
    else:
        verdict, why = "redundant", f"Logged in on {len(fabrics)} fabric{'s' if len(fabrics) != 1 else ''}"
    if any(a["level"] == "critical" for x in out for l in x["logins"] for a in l["alerts"]):
        why += "; a port on its path has a critical fabric alert"
    return {"array_name": key[0], "host_name": key[1], "known": True, "wwns": out, "fabrics": len(fabrics),
            "verdict": verdict, "reason": why, "generated_at": d["generated_at"]}


async def _data() -> dict:
    if not is_postgres():
        raise HTTPException(503, "SAN fabric data needs the Postgres database (DB_ENGINE=postgres)")
    now = time.monotonic()
    with _lock:
        hit = _cache.get("all")
    if hit and now - hit[0] < CACHE_TTL_S:
        return hit[1]
    try:
        data = await run_in_threadpool(_collect)
    except Exception as e:
        raise HTTPException(502, f"SAN query failed: {type(e).__name__}: {str(e)[:200]}")
    with _lock:
        _cache["all"] = (now, data)
    return data


_SUMMARY_KEYS = ("generated_at", "counts", "by_kind", "switches", "coverage", "affected", "maps_hours", "sources",
                 "hardware")


@router.get("/summary")
async def san_summary():
    """Alert counts, coverage and the worst few alerts (without their host lists)."""
    d = await _data()
    worst = [{k: v for k, v in a.items() if k != "hosts"} for a in d["alerts"]][:5]
    return {k: d[k] for k in _SUMMARY_KEYS} | {"worst": worst}


@router.get("/alerts")
async def san_alerts(level: Optional[str] = Query(None, pattern="^(critical|warning|affecting|all)$"),
                     kind: Optional[str] = Query(None, pattern="^(optics|maps|switch_health|hw_event)$"),
                     q: Optional[str] = Query(None, max_length=128)):
    """Fabric alerts worst first. level: one level, or affecting (has ORBITS hosts or arrays
    behind it); kind; q: switch / port / array / host text."""
    d = await _data()
    items = d["alerts"]
    if level == "affecting":
        items = [a for a in items if a["arrays"]]
    elif level in LEVELS:
        items = [a for a in items if a["level"] == level]
    if kind:
        items = [a for a in items if a["kind"] == kind]
    if q:
        ql = q.lower()
        items = [a for a in items if ql in a["switch"].lower() or ql in (a["port"] or "").lower()
                 or any(ql in x.lower() for x in a["arrays"])
                 or any(ql in h["host_name"].lower() for h in a["hosts"])]
    return {k: d[k] for k in _SUMMARY_KEYS} | {"total": len(items), "items": items}


@router.get("/hw-events")
async def san_hw_events(status: str = Query("active", pattern="^(active|resolved|all)$"),
                        level: Optional[str] = Query(None, pattern="^(critical|warning|info)$"),
                        source: Optional[str] = Query(None, pattern="^(switch|filer)$"),
                        days: int = Query(30, ge=1, le=HW_DAYS),
                        q: Optional[str] = Query(None, max_length=128)):
    """Switch and 7-Mode filer hardware events. status: active (open), resolved (cleared within
    `days`) or all (open plus cleared within `days`); level; source; q: system / component /
    event / array text. Off Postgres: {"available": false}."""
    if not is_postgres():
        return {"available": False, "total": 0, "items": [], "counts": {}}
    d = await _data()
    since = datetime.now(timezone.utc).timestamp() - days * 86400

    pool = [e for e in d["hw_events"] if e["active"] or _epoch(e["cleared_at"] or e["last_seen"]) >= since]
    if source:
        pool = [e for e in pool if e["source"] == source]
    counts = {"active": {lv: sum(1 for e in pool if e["active"] and e["level"] == lv) for lv in HW_LEVELS},
              "resolved": sum(1 for e in pool if not e["active"])}
    items = [e for e in pool if status == "all" or e["active"] == (status == "active")]
    if level:
        items = [e for e in items if e["level"] == level]
    if q:
        ql = q.lower()
        items = [e for e in items if any(ql in (e[k] or "").lower() for k in ("system", "component", "title", "detail"))
                 or any(ql in x.lower() for x in e["arrays"])]
    return {"available": True, "generated_at": d["generated_at"], "days": days,
            "sources": {k: d["sources"].get(k) for k in ("hw", "bridge_hw")},
            "counts": counts, "total": len(items), "items": items}


@router.get("/hosts")
async def san_hosts(issue: str = Query("single_fabric", pattern="^(single_fabric|not_logged_in)$"),
                    array: Optional[str] = Query(None, max_length=128)):
    """ORBITS hosts with a path issue: single_fabric (two or more WWNs, all logged in on one
    fabric) or not_logged_in (no WWN seen on any monitored switch)."""
    d = await _data()
    items = [h for h in d["host_issues"] if h["issue"] == issue
             and (not array or h["array_name"].lower() == array.lower())]
    return {"generated_at": d["generated_at"], "total": len(items), "items": items}


@router.get("/path")
async def san_path(array: str = Query(..., max_length=128), host: str = Query(..., max_length=256)):
    """One ORBITS host's SAN path: per WWN, its switch logins (with optics and alerts),
    zones, and the array ports zoned with it."""
    return host_path(await _data(), array, host)
