"""
SAN fabric API (app/api/v1/san.py): WWN ownership (ORBITS hosts, Hitachi host groups,
array ports), fabric alerts (optics, MAPS, switch health, hardware events) with the
hosts and arrays behind them, coverage, and one host's SAN path. No database: a
scripted cursor answers each query by SQL substring.

    cd backend && python tests/test_san_api.py
"""

import asyncio
from datetime import datetime, timezone

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from app.api.v1 import san as api

NOW = datetime.now(timezone.utc)
RX = [10.0, 1258.9, 15.8, 1000.0]
TX = [125.9, 631.0, 158.5, 562.3]
H1A, H1B = "10:00:00:90:fa:00:00:01", "10:00:00:90:fa:00:00:02"   # host1 on fabrics A and B
H2A, H2B = "10:00:00:90:fa:00:00:03", "10:00:00:90:fa:00:00:04"   # host2: both on fabric A
HIT = "10:00:00:00:c9:9a:f1:6d"                                     # Hitachi host group WWN
AP1, AP2 = "20:31:00:02:ac:02:78:7f", "50:06:0e:80:12:b2:a5:42"     # HPE 03g8 port, Hitachi port

ANSWERS = {
    "managed_arrays": [("03g8", "hpe", True), ("HVOMP5475", "hitachi", True), ("off", "pure", False)],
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
    "cisco_dim_port": [("cisco:c1", "fc1/1", "up", "16G", "esx1")],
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
    "ops_switch_hw_event": [("cisco", "c1", "fc1/1", "port_errdisabled", "cisco:c1", "medium", "fc1/1 errDisabled", NOW, NOW, 1),
                            ("cisco", "c1", "xbar5", "module_powered_dn", "cisco:c1", "high", "xbar5 powered-dn", NOW, NOW, 1)],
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
    finally:
        api.is_postgres = restore


if __name__ == "__main__":
    run_tests(dict(globals()), "SAN fabric API")
