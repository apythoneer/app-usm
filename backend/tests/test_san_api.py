"""
SAN fabric API (app/api/v1/san.py): WWN ownership (ORBITS hosts, Hitachi host groups,
array ports), fabric alerts (optics, MAPS, switch health, hardware events) with the
hosts and arrays behind them, coverage, and one host's SAN path. No database: a
scripted cursor answers each query by SQL substring.

    cd backend && python tests/test_san_api.py
"""

import asyncio
from datetime import datetime, timedelta, timezone

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from app.api.v1 import san as api

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(days=3)          # cleared three days ago
ANCIENT = NOW - timedelta(days=60)     # cleared outside the default 30-day window
RX = [10.0, 1258.9, 15.8, 1000.0]
TX = [125.9, 631.0, 158.5, 562.3]
H1A, H1B = "10:00:00:90:fa:00:00:01", "10:00:00:90:fa:00:00:02"   # host1 on fabrics A and B
H2A, H2B = "10:00:00:90:fa:00:00:03", "10:00:00:90:fa:00:00:04"   # host2: both on fabric A
HIT = "10:00:00:00:c9:9a:f1:6d"                                     # Hitachi host group WWN
AP1, AP2 = "20:31:00:02:ac:02:78:7f", "50:06:0e:80:12:b2:a5:42"     # HPE 03g8 port, Hitachi port

ANSWERS = {
    "managed_arrays": [("03g8", "hpe", True), ("HVOMP5475", "hitachi", True), ("off", "pure", False),
                       ("filer3", "netapp", False)],
    "hosts_cache": [("03g8", "host1", f"{api.wwn(H1A)},{api.wwn(H1B)},{api.wwn(H1A)}"),
                    ("03g8", "host2", f"{api.wwn(H2A)},{api.wwn(H2B)}"),
                    ("HVOMP5475", "lxomp25q", None), ("off", "ghost", "10000090FA0000FF")],
    "hitachi_bridge_host_group_wwn": [("hitachi:hvomp5475", "LXOMP25Q", api.wwn(HIT))],
    "HPE_ArrayPort": [(api.wwn(AP1), "03g8", "0:3:1")],
    "HITACHI_ArrayPort": [(api.wwn(AP2), "HVOMP5475", "CL1-A")],
    "pure_dim_port": [],
    "brocade_bridge_port_login": [("brocade:swa", "1/1", H1A), ("brocade:swb", "2/1", H1B),
                                  ("brocade:swa", "1/2", H2A), ("brocade:swa", "1/3", H2B),
                                  ("brocade:swa", "3/0", AP1), ("brocade:swa", "4/0", AP2),
                                  ("brocade:swa", "4/1", HIT)],
    "cisco_bridge_flogi": [("cisco:c1", "fc1/1", 200, "10:00:00:00:00:00:00:99", "unknown-dev")],
    "brocade_dim_switch": [("brocade:swa", "SWA", "fab-a", "X6", "DDC"), ("brocade:swb", "SWB", "fab-b", "X6", "DDC")],
    "cisco_dim_switch": [("cisco:c1", "c1", "MDS 9710", "ODC")],
    "brocade_dim_port": [("brocade:swa", "1/1", "Online", "N16", "p1"), ("brocade:swa", "3/0", "Online", "N16", "ap"),
                         ("brocade:swa", "4/0", "Online", "N16", "hv"), ("brocade:swa", "9/9", "No_Light", "N16", "")],
    "cisco_dim_port": [("cisco:c1", "fc1/1", "up", "16G", "esx1"), ("cisco:c1", "fc1/2", "errDisabled", "16G", "--")],
    "brocade_fact_sfp_reading": [
        ("brocade:swa", "1/1", 500.0, 400.0, RX, TX, NOW),        # fine
        ("brocade:swa", "3/0", 0.5, 400.0, RX, TX, NOW),          # Rx below alarm: critical
        ("brocade:swa", "4/0", 12.0, 400.0, RX, TX, NOW),         # Rx below warn: warning
        ("brocade:swa", "9/9", 0.0, None, RX, TX, NOW),           # dark port: not an alert
    ],
    "cisco_fact_transceiver_dom": [("cisco:c1", "fc1/1", -9.0, -15.0, 3.0, -12.0, 0.0, -2.0, -11.0, -9.0, NOW)],
    "brocade_fact_maps_violation": [
        ("brocade:swa", "4/0", "F-Port", "Port Health", "defALL_TARGET_PORTSC3TXTO_10", 2, 3, NOW, "71 Timeouts"),
        ("brocade:swa", "4/0", "F-Port", "Port Health", "defALL_TARGET_PORTSC3TXTO_6", 2, 3, NOW, "71 Timeouts"),
        ("brocade:swa", "2/16", "E-Port", "Port Health", "Bottleneck_stuckvc", 5, 40, NOW, "STUCK VC"),
    ],
    "brocade_fact_health": [("brocade:swb", "MARGINAL", {"Flash monitor": "MARGINAL", "Fans monitor": "HEALTHY"}, NOW),
                            ("brocade:swa", "HEALTHY", {}, NOW)],
    "ops_switch_hw_event": [
        ("cisco", "c1", "fc1/1", "port_errdisabled", "cisco:c1", "medium", "fc1/1 errDisabled", NOW, NOW, 1, None),
        ("cisco", "c1", "xbar5", "module_powered_dn", "cisco:c1", "high", "xbar5 powered-dn", NOW, NOW, 1, None),
        ("cisco", "c1", "PS1", "power_supply_shutdown", "cisco:c1", "high", "PS1 shut down", OLD, OLD, 2, OLD),
        ("cisco", "c1", "sup", "eem:2026-12-09 11:30:54 module-failure __lcm_module_failure", "cisco:c1", "high",
         None, ANCIENT, ANCIENT, 1, ANCIENT)],
    "ops_bridge_hw_event": [
        ("filer3", "IDC2", "0b.31", "env_shelf_status", "high", "shelf 0b.31: Shelf status: information condition",
         OLD, OLD, 1, OLD),
        ("filer3", "IDC2", "0a.12", "disk_failed", "high", "disk 0a.12 failed", OLD, OLD, 1, OLD),
        ("indnp0010n01", "DDC", "NVRAM6-battery-1 is", "env_charging", "medium", "NVRAM6-battery-1 is: charging",
         ANCIENT, ANCIENT, 3, ANCIENT)],
    "brocade_bridge_effective_zone_member": [("fab-a", "z_host1_03g8", H1A), ("fab-a", "z_host1_03g8", AP1),
                                             ("fab-a", "z_host2", H2A)],
    "cisco_bridge_zone_member": [],
}


class Cur:
    def __init__(self, answers):
        self.answers, self._rows = answers, []

    def _run(self, sql, params=None):
        for key, rows in self.answers.items():
            if key in sql:
                if isinstance(rows, Exception):
                    raise rows
                self._rows = list(rows)
                return self
        self._rows = []
        return self

    execute = execute_native = _run

    def fetchall(self):
        return list(self._rows)


def _collect(answers=ANSWERS):
    saved = api.get_db_cursor
    api.get_db_cursor = fake_cursor(Cur(answers))
    try:
        return api._collect()
    finally:
        api.get_db_cursor = saved


def test_rating_helpers():
    assert api.wwn("10:00:00:90:fa:2c:44:1e") == "10000090FA2C441E"
    assert api.rate_sfp(500, 400, RX, TX) == (None, "")
    assert api.rate_sfp(0.5, 400, RX, TX)[0] == "critical"
    lvl, why = api.rate_sfp(12, 400, RX, TX)
    assert lvl == "warning" and why == "Rx power 12 µW, below its warning threshold (15.8 µW)"
    assert api.rate_sfp(500, 100, RX, TX)[0] == "critical"                  # Tx below alarm
    assert api.rate_dom(-9, -15, 3, -12, 0, -2, -11, -9) == (None, "")
    assert api.rate_dom(-13, -15, 3, -12, 0, -2, -11, -9)[0] == "warning"
    assert api.rate_dom(-16, -15, 3, -12, 0, -2, -11, -9)[0] == "critical"
    assert api.rule_text("defALL_TARGET_PORTSITW_21") == "Invalid transmission words (array ports)"
    assert api.rule_text("Bottleneck_stuckvc") == "Stuck virtual channel"
    assert api.first_value("62 ITWs43 ITWs46 ITWs") == "62 ITWs"
    assert api.first_value("IO_PERF_IMPACTIO_PERF_IMPACT") == "IO_PERF_IMPACT"
    assert api.first_value("90.98 %") == "90.98 %" and api.first_value(None) == ""


def test_alerts_and_affected():
    out = _collect()
    al = {(a["kind"], a["switch"], a["port"]): a for a in out["alerts"]}
    crit = al[("optics", "SWA", "3/0")]
    assert crit["level"] == "critical" and crit["arrays"] == ["03g8"] and crit["array_ports"] == ["03g8 0:3:1"]
    warn = al[("optics", "SWA", "4/0")]
    assert warn["level"] == "warning" and warn["arrays"] == ["HVOMP5475"]
    assert ("optics", "SWA", "9/9") not in al and ("optics", "SWA", "1/1") not in al
    c3 = [a for a in out["alerts"] if a["kind"] == "maps" and a["port"] == "4/0"]
    assert len(c3) == 1 and c3[0]["level"] == "critical" and c3[0]["title"] == "Class 3 frame timeouts (array ports)"
    isl = al[("maps", "SWA", "2/16")]
    assert isl["isl"] and isl["arrays"] == [] and "inter-switch link" in isl["detail"]
    sh = al[("switch_health", "SWB", None)]
    assert sh["detail"] == "Marginal: Flash" and sh["hosts"] == [{"array_name": "03g8", "host_name": "host1"}]
    assert al[("hw_event", "c1", None)]["level"] == "critical"                  # module: switch-wide
    assert al[("hw_event", "c1", "fc1/1")]["level"] == "warning"
    assert al[("hw_event", "c1", None)]["title"] == "Module powered down"
    assert sum(a["kind"] == "hw_event" for a in out["alerts"]) == 2             # cleared ones are history only
    levels = [a["level"] for a in out["alerts"]]
    assert levels == sorted(levels, key=api.LEVELS.index)


def test_coverage_and_hitachi():
    out = _collect()
    cov = out["coverage"]
    assert cov["hosts"] == 3 and cov["host_wwns"] == 5 and cov["logged_in"] == 5   # 'off' array skipped
    assert cov["single_fabric_hosts"] == 1 and cov["multi_wwn_hosts"] == 2          # host2
    assert out["switches"] == {"total": 3, "marginal": 1}
    assert all(v == "ok" for v in out["sources"].values())


def test_host_path():
    d = _collect()
    p = api.host_path(d, "03G8", "HOST1")
    assert p["known"] and p["verdict"] == "redundant" and p["fabrics"] == 2
    w = {x["wwn"]: x for x in p["wwns"]}
    a = w[api.wwn(H1A)]
    assert a["logins"][0]["switch"] == "SWA" and a["logins"][0]["state"] == "Online"
    assert a["logins"][0]["optics"]["level"] is None and a["zones"] == ["z_host1_03g8"]
    assert a["array_ports"] == [{"array_name": "03g8", "port": "0:3:1", "wwn": api.wwn(AP1), "logged_in": True}]
    assert w[api.wwn(H1B)]["logins"][0]["alerts"][0]["title"] == "Switch health MARGINAL"   # switch-wide alert
    p2 = api.host_path(d, "03g8", "host2")
    assert p2["verdict"] == "single_fabric"
    hv = api.host_path(d, "HVOMP5475", "lxomp25q")
    assert hv["known"] and hv["wwns"][0]["logins"][0]["port"] == "4/1"
    assert api.host_path(d, "03g8", "nope") == {"array_name": "03g8", "host_name": "nope", "known": False,
                                                "wwns": [], "fabrics": 0}


def test_hw_helpers():
    assert api.hw_level("high") == "critical" and api.hw_level("medium") == "warning" and api.hw_level("info") == "info"
    assert api.hw_level("high", "shelf 0b.31: Shelf status: information condition") == "info"
    assert api.hw_title("port_errdisabled") == "Port error-disabled"
    assert api.hw_title("eem:2026-12-09 11:30:54 module-failure __lcm_module_failure") == "Module failure"
    assert api.hw_title("eem:2026-12-09 10:50:36 System_switchover __sysmgr_swover_ok") == "System switchover"
    assert api.hw_title("eem:2026-12-08 14:21:39 TOR_ARB_EEM_EVENT_TYPE_WARNIN __TOR_ARB_EEM_POLICY_SYNC_ERR") \
        == "Tor arb sync err"
    assert api.hw_title("eem:2026-12-08 14:21:39 SM15_EEM_EVENT_TYPE_INFO __SM15_EEM_POLICY_SERDES_SYNC") \
        == "Sm15 serdes sync"
    assert api.hw_title("aggr_degraded") == "Aggregate degraded" and api.hw_title("env_charging") == "Battery charging"
    assert api.hw_title("env_shelf_status") == "Shelf status"
    assert api.hw_title("") == "Hardware event"
    assert api._epoch(None) == 0 and api._epoch("garbage") == 0 and api._epoch("2026-12-31T00:00:00Z") > 0


def test_hw_events_history():
    ev = _collect()["hw_events"]
    assert [e["active"] for e in ev] == [True, True, False, False, False, False, False]
    port = next(e for e in ev if e["port"] == "fc1/1")
    assert port["source"] == "switch" and port["port_name"] == "esx1" and port["site"] == "ODC"
    assert port["level"] == "warning" and port["arrays"] == []                  # unknown device behind fc1/1
    assert _collect()["_idx"]["ports"][("cisco:c1", "fc1/2")]["name"] is None   # NX-OS "--"
    mod = next(e for e in ev if e["component"] == "xbar5")
    assert mod["level"] == "critical" and mod["port"] is None
    ps = next(e for e in ev if e["component"] == "PS1")
    assert not ps["active"] and ps["cleared_at"] and ps["occurrences"] == 2 and ps["arrays"] == []
    shelf = next(e for e in ev if e["component"] == "0b.31")
    assert shelf["source"] == "filer" and shelf["level"] == "info" and shelf["monitored"] is False
    assert next(e for e in ev if e["title"] == "Disk failed")["level"] == "critical"
    assert next(e for e in ev if e["title"] == "Module failure")["log_event"] and not ps["log_event"]
    assert next(e for e in ev if e["title"] == "Battery charging")["component"] == "NVRAM6-battery-1"


def test_source_failure_is_isolated():
    out = _collect(dict(ANSWERS, brocade_fact_maps_violation=RuntimeError("relation does not exist")))
    assert out["sources"]["maps"] == "unavailable" and not any(a["kind"] == "maps" for a in out["alerts"])
    assert any(a["kind"] == "optics" for a in out["alerts"])


def test_endpoints():
    data = _collect()
    saved = api._data

    async def fake():
        return data
    api._data = fake
    try:
        s = asyncio.run(api.san_summary())
        assert "alerts" not in s and "_idx" not in s and "hosts" not in s["worst"][0]
        assert s["hardware"]["open"] == {"critical": 1, "warning": 1, "info": 0}
        assert [(e["system"], e["component"]) for e in s["hardware"]["critical"]] == [("c1", "xbar5")]
        allx = asyncio.run(api.san_alerts(level=None, kind=None, q=None))
        assert "_idx" not in allx and allx["total"] == len(data["alerts"])
        aff = asyncio.run(api.san_alerts(level="affecting", kind=None, q=None))["items"]
        assert aff and all(a["arrays"] for a in aff)
        assert {a["kind"] for a in asyncio.run(api.san_alerts(level=None, kind="optics", q=None))["items"]} == {"optics"}
        assert [a["port"] for a in asyncio.run(api.san_alerts(level="critical", kind=None, q="hvomp"))["items"]] == ["4/0"]
        assert asyncio.run(api.san_path(array="03g8", host="host2"))["verdict"] == "single_fabric"
        sf = asyncio.run(api.san_hosts(issue="single_fabric", array=None))["items"]
        assert [(h["host_name"], h["fabric"], h["switches"]) for h in sf] == [("host2", "fab-a", ["SWA"])]
        assert asyncio.run(api.san_hosts(issue="not_logged_in", array="03g8"))["total"] == 0

        def hw(**kw):
            args = dict(status="active", level=None, source=None, days=30, q=None) | kw
            pg, api.is_postgres = api.is_postgres, lambda: True
            try:
                return asyncio.run(api.san_hw_events(**args))
            finally:
                api.is_postgres = pg
        act = hw()
        assert act["available"] and act["total"] == 2 and act["counts"]["active"] == {"critical": 1, "warning": 1, "info": 0}
        assert act["counts"]["resolved"] == 3                                    # the 60-day-old one is outside 30 days
        assert hw(status="resolved", days=90)["total"] == 5
        assert hw(status="all")["total"] == 5
        assert [e["title"] for e in hw(status="resolved", source="filer")["items"]] == ["Disk failed", "Shelf status"]
        assert hw(status="all", level="critical")["total"] == 3
        assert [e["component"] for e in hw(status="all", q="xbar")["items"]] == ["xbar5"]
    finally:
        api._data = saved
    restore = api.is_postgres
    api.is_postgres = lambda: False
    api._cache.clear()
    try:
        try:
            asyncio.run(api.san_summary())
            raise AssertionError("expected 503")
        except api.HTTPException as e:
            assert e.status_code == 503
        assert asyncio.run(api.san_hw_events(status="active", level=None, source=None, days=30, q=None)) \
            == {"available": False, "total": 0, "items": [], "counts": {}}
    finally:
        api.is_postgres = restore


if __name__ == "__main__":
    run_tests(dict(globals()), "SAN fabric API")
