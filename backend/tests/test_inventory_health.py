"""
Inventory health API (app/api/v1/inventory_health.py): array <-> probe target matching
(including A400 cluster entries), per-runner reach verdicts, wrong collector zone, and
open storage-sheet drift per array. No database: a scripted cursor answers each query
by SQL substring.

    cd backend && python tests/test_inventory_health.py
"""

import asyncio
from datetime import datetime, timezone

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from app.api.v1 import arrays as arrays_api
from app.api.v1 import inventory_health as api

NOW = datetime.now(timezone.utc)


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


def probe(runner, tk, ok, err=None, opened="h:443,h:22"):
    return (runner, tk, ok, True, "h:443,h:80,h:22", opened if ok else "h:22", ok, 200 if ok else None,
            40 if ok else None, err, "h" if ok else None, NOW)


def drift(dev, tk, field, kind, sv, ov, sev="medium"):
    return (1, dev, tk, "x", "Primary", field, kind, sev, sv, ov, ov, False, NOW, NOW)


ANSWERS = {
    # name, vendor, model, fqdn, ip, zone, group, enabled
    "managed_arrays": [
        ("PSDNPA040", "pure", "FA-X70", "psdnpa040.corp.intranet", None, None, "DDC", True),
        ("purecbs-eus2-11", "pure", "CBS", None, "10.1.1.1", "azure", "Azure", True),
        ("cvo-dead", "netapp", "CVO", "cvo-dead.corp.intranet", None, None, "AWS", True),
        ("3par-wrong", "hpe", "8440", None, "10.2.2.2", None, "ODC", True),
        ("nadnp01n2-rc", "netapp", "A400", "nadnp01n2-rc.corp.intranet", None, None, "DDC", True),
        ("ddc-a400-cluster-mgmt.corp.intranet", "netapp", "A400", None, None, None, "DDC", True),
        ("never-probed", "dell", "Unity", None, None, None, "DDC", True),
        ("disabled-one", "pure", "FA", None, None, None, "DDC", False),
    ],
    "stormart.inv_target": [
        ("pure:psdnpa040", "psdnpa040", "psdnpa040.corp.intranet", "1.1.1.1", "psdnpa040", "active"),
        ("pure:purecbs-eus2-11", "purecbs-eus2-11", "", "10.1.1.1", "", "active"),
        ("ontap:cvo-dead", "cvo-dead", "cvo-dead.corp.intranet", "", "", "active"),
        ("hpe:3par-wrong", "3par-wrong", "", "10.2.2.2", "", "active"),
        ("ontap:ddc-a400-cluster", "ddc-a400-cluster", "nadnp01n1-rc.corp.intranet", "151.0.0.58", "", "active"),
        ("ontap:nadnpha01", "nadnpha01", "", "", "", "retired"),
    ],
    "stormart.inv_reachability": [
        probe("aws-eks", "pure:psdnpa040", True), probe("azure-k8s", "pure:psdnpa040", True),
        probe("aws-eks", "pure:purecbs-eus2-11", False, "no API port open on any address"),
        probe("azure-k8s", "pure:purecbs-eus2-11", True),
        probe("aws-eks", "ontap:cvo-dead", False, "no API port open on any address; "),
        probe("azure-k8s", "ontap:cvo-dead", False, "no API port open on any address"),
        probe("aws-eks", "hpe:3par-wrong", False, "ReadTimeout"), probe("azure-k8s", "hpe:3par-wrong", True),
        probe("aws-eks", "ontap:ddc-a400-cluster", True), probe("azure-k8s", "ontap:ddc-a400-cluster", True),
    ],
    "stormart.inv_drift": [
        drift("PSDNPA040", "pure:psdnpa040", "code_level", "mismatch", "6.5.1", "6.7.2"),
        drift("psdnpa040", "pure:psdnpa040", "serial", "missing_in_sheet", None, "PCT1", sev="info"),
        drift("nadnp01n1-rc", "ontap:ddc-a400-cluster", "serial", "mismatch", "9522", "9521"),   # via cluster target
        drift("cvo-dead", "ontap:cvo-dead", "alive", "not_seen", "active", "2026-11-19T02:00:07+00:00"),
        drift("MDCSWING", "", "alive", "not_seen", "active", "never collected"),
        drift("nadn2an01", "storagegrid:x", "code_level", "missing_in_sheet", None, "12.1", sev="info"),
    ],
}

HEALTH = {"cvo-dead": ("offline", "no data"), "PSDNPA040": ("healthy", ""), "never-probed": ("offline", "x"),
          "3par-wrong": ("offline", "no data")}


def _collect(answers=ANSWERS, health=HEALTH):
    cur = Cur(answers)
    restore = [(api, "get_db_cursor", api.get_db_cursor),
               (arrays_api, "_fetch_array_table", arrays_api._fetch_array_table),
               (arrays_api, "_health", arrays_api._health)]
    api.get_db_cursor = fake_cursor(cur)
    if isinstance(health, Exception):
        def boom():
            raise health
        arrays_api._fetch_array_table = boom
    else:
        arrays_api._fetch_array_table = lambda: [{"array_name": n} for n in health]
        arrays_api._health = lambda r: health[r["array_name"]]
    try:
        return api._collect()
    finally:
        for mod, name, val in restore:
            setattr(mod, name, val)


def by_name(out):
    return {i["array_name"]: i for i in out["items"]}


def test_matching_including_a400():
    a = by_name(_collect())
    assert "disabled-one" not in a
    assert a["PSDNPA040"]["target_key"] == "pure:psdnpa040"
    assert a["purecbs-eus2-11"]["target_key"] == "pure:purecbs-eus2-11"           # by IP
    assert a["nadnp01n2-rc"]["target_key"] == "ontap:ddc-a400-cluster"            # node family of the n1 FQDN
    assert a["ddc-a400-cluster-mgmt.corp.intranet"]["target_key"] == "ontap:ddc-a400-cluster"
    assert a["never-probed"]["target_key"] is None and a["never-probed"]["verdict"] == "unprobed"
    assert api.array_keys("odc-a400-cluster-mgmt.corp.intranet") == [
        "odc-a400-cluster-mgmt.corp.intranet", "odc-a400-cluster-mgmt", "odc-a400-cluster"]


def test_reach_verdicts_and_zone():
    a = by_name(_collect())
    assert a["PSDNPA040"]["verdict"] == "all" and a["PSDNPA040"]["reach_level"] == "ok"
    cbs = a["purecbs-eus2-11"]                               # Azure zone, reachable from Azure only: fine
    assert cbs["verdict"] == "some" and cbs["level"] == "ok" and "Azure only" in cbs["reason"]
    dead = a["cvo-dead"]
    assert dead["verdict"] == "none" and dead["level"] == "critical"
    assert dead["reason"] == "No runner reaches it (no API port open on any address)"
    assert dead["explains_offline"] and not dead["offline_reachable"]
    wrong = a["3par-wrong"]                                  # AWS zone, only Azure reaches it
    assert wrong["level"] == "critical" and wrong["wrong_zone"] and wrong["suggest_zone"] == "azure"
    assert wrong["reason"] == "Its AWS collector can't reach it; Azure can"
    p = {x["runner"]: x for x in a["PSDNPA040"]["probes"]}
    assert p["aws-eks"]["ports_open"] == [22, 443] and p["aws-eks"]["ports_tested"] == [22, 80, 443]
    assert api.rate_reach("aws", {})["verdict"] == "unprobed"


def test_drift_attached_and_rated():
    out = _collect()
    a = by_name(out)
    pd = a["PSDNPA040"]
    assert pd["level"] == "warning" and pd["drift_open"] == 1 and pd["drift_info"] == 1
    assert pd["reason"] == "Code level: sheet 6.5.1, array reports 6.7.2"
    assert a["nadnp01n2-rc"]["drift_open"] == 1 and a["nadnp01n2-rc"]["drift"][0]["device"] == "nadnp01n1-rc"
    assert a["cvo-dead"]["level"] == "critical"                                  # reach outranks drift
    assert a["cvo-dead"]["drift"][0]["text"] == "Not seen by the inventory platform since 2026-11-19"
    assert [d["device"] for d in out["sheet_only"]] == ["MDCSWING", "nadn2an01"]  # info last
    assert out["sheet_only"][0]["text"] == "Never collected by the inventory platform"
    assert api.drift_text("fqdn", "dns", "x.corp.intranet", "does not resolve") == "Sheet FQDN x.corp.intranet does not resolve"


def test_counts_and_order():
    out = _collect()
    assert out["counts"] == {"critical": 2, "warning": 2, "ok": 2, "unprobed": 1}
    assert out["reach"] == {"all": 3, "some": 2, "none": 1, "unprobed": 1}
    assert out["unreachable"] == 1 and out["wrong_zone"] == 1 and out["offline_explained"] == 2
    assert out["offline_reachable"] == 0
    assert out["drift"]["open"] == 3 and out["drift"]["arrays"] == 3 and out["drift"]["sheet_only"] == 1
    assert out["drift"]["by_field"] == {"code_level": 1, "serial": 1, "alive": 1}
    assert [i["array_name"] for i in out["items"]][:2] == ["cvo-dead", "3par-wrong"]   # explains offline first
    assert {r["id"]: r["targets"] for r in out["runners"]} == {"aws-eks": 5, "azure-k8s": 5}


def test_health_failure_is_isolated():
    out = _collect(health=RuntimeError("metrics_current missing"))
    assert all(i["health"] is None for i in out["items"]) and out["counts"]["critical"] == 2


def test_endpoint_filters_and_off_postgres():
    data = _collect()
    saved = api._data

    async def fake():
        return data
    api._data = fake
    try:
        probs = asyncio.run(api.inventory(level=None, vendor=None, q=None))
        assert probs["total"] == 7 and probs["sheet_only"]
        assert {i["level"] for i in asyncio.run(api.inventory(level="problems", vendor=None, q=None))["items"]} == {"critical", "warning"}
        assert [i["array_name"] for i in asyncio.run(api.inventory(level="all", vendor="hpe", q=None))["items"]] == ["3par-wrong"]
        assert {i["array_name"] for i in asyncio.run(api.inventory(level="offline", vendor=None, q=None))["items"]} == \
            {"cvo-dead", "3par-wrong", "never-probed"}
        assert [i["array_name"] for i in asyncio.run(api.inventory(level="all", vendor=None, q="a400-cluster"))["items"]] == \
            ["nadnp01n2-rc", "ddc-a400-cluster-mgmt.corp.intranet"]
        s = asyncio.run(api.inventory_summary())
        assert "items" not in s and s["worst"][0]["array_name"] == "cvo-dead" and s["worst"][1]["wrong_zone"]
    finally:
        api._data = saved
    restore = api.is_postgres
    api.is_postgres = lambda: False
    api._cache.clear()
    try:
        try:
            asyncio.run(api.inventory_summary())
            raise AssertionError("expected 503")
        except api.HTTPException as e:
            assert e.status_code == 503
    finally:
        api.is_postgres = restore


if __name__ == "__main__":
    run_tests(dict(globals()), "inventory health API")
