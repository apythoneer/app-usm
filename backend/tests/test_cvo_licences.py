"""
CVO licence term (collectors/hardware_rules.ontap_licenses + api/v1/lifecycle.py):
the ONTAP licence parser, the "CVO licence" lifecycle item and GET /lifecycle/cvo.
No database: a scripted cursor answers each query by SQL substring.

    cd backend && python tests/test_cvo_licences.py
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from app.api.v1 import lifecycle as api
from app.collectors.hardware_rules import ontap_licenses

NOW = datetime.now(timezone.utc)
TIB = 1024 ** 4


def iso(days):
    return (NOW + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


# Shape of a live CVO response (2026-12-31 probe), owners/serials removed.
CVO_PAYLOAD = {"records": [
    {"name": "nfs", "scope": "cluster", "state": "compliant",
     "licenses": [{"active": True, "compliance": {"state": "compliant"}, "evaluation": False,
                   "installed_license": "Legacy Key", "serial_number": "X", "owner": "O"}]},
    {"name": "cloud", "scope": "node", "state": "compliant",
     "licenses": [{"active": True, "evaluation": False, "expiry_time": iso(15), "serial_number": "A"},
                  {"active": True, "evaluation": False, "expiry_time": iso(14), "serial_number": "B"}]},
    {"name": "s3", "scope": "site", "state": "compliant",
     "licenses": [{"active": True, "capacity": {"maximum_size": 2 * TIB}, "installed_license": "ONTAP ONE"}]},
]}


def inv(licences):
    return json.dumps({"groups": [{"id": "n1"}], "licenses": licences})


class Cur:
    def __init__(self, answers):
        self.answers, self._rows, self.rowcount = answers, [], 0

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


def with_db(answers, fn, postgres=False):
    saved = (api.get_db_cursor, api.is_postgres)
    api.get_db_cursor = fake_cursor(Cur(answers))
    api.is_postgres = lambda: postgres
    try:
        return fn()
    finally:
        api.get_db_cursor, api.is_postgres = saved


def test_parser_keeps_terms_drops_identity():
    out = {p["package"]: p for p in ontap_licenses(CVO_PAYLOAD)}
    assert out["cloud"]["expires"] == iso(14)              # the earliest node's term
    assert out["cloud"]["entries"] == 2 and out["cloud"]["scope"] == "node" and out["cloud"]["active"]
    assert out["nfs"]["expires"] is None and out["nfs"]["installed"] == "Legacy Key"
    assert out["s3"]["max_bytes"] == 2 * TIB
    assert "serial_number" not in json.dumps(out) and '"O"' not in json.dumps(out)
    assert ontap_licenses(None) == []


LIC = ontap_licenses(CVO_PAYLOAD)
EXPIRING = {
    "managed_arrays": [("NetappCVOInformaticaNonProdCUS01", "netapp", None, None), ("ddc-a400", "netapp", None, None)],
    "hardware_inventory": [
        ("NetappCVOInformaticaNonProdCUS01", inv(LIC), "2026-12-31T10:00:00"),
        ("ddc-a400", inv([{"package": "nfs", "expires": None}]), "2026-12-31T10:00:00"),   # no term
        ("RetiredCVO", inv(LIC), "2026-10-01T10:00:00"),                                    # not managed
        ("old-collector", json.dumps({"groups": []}), None),                                # no licences key
    ],
}


def test_cvo_licence_is_a_lifecycle_item():
    out = with_db(EXPIRING, api._collect)
    lic = [i for i in out["items"] if i["kind"] == "license"]
    assert len(lic) == 1, lic
    it = lic[0]
    assert it["item"] == "CVO licence" and it["vendor"] == "netapp" and it["level"] == "critical"
    assert it["array_name"] == "NetappCVOInformaticaNonProdCUS01" and it["days_left"] in (13, 14)
    assert it["detail"] == "2 nodes · read from ONTAP"
    assert out["sources"]["ontap_licences"] == "ok"


def test_inventory_failure_is_isolated():
    out = with_db(dict(EXPIRING, hardware_inventory=RuntimeError("no table")), api._collect)
    assert out["sources"]["ontap_licences"].startswith("failed") and out["sources"]["inventory"] == "ok"


CVO = {
    "managed_arrays": [("NetappCVOInformaticaNonProdCUS01", "Azure", "CVO", True),
                       ("gcpuse4bcvoblpd01", "GCP", "CVO", True),
                       ("gcpuse4acvoblpd02", "GCP", None, True),         # no model, but a cloud licence
                       ("ddc-a400", "ODC", "AFF A400", True),            # on-prem: not a CVO
                       ("NetAppCVOETLNPEUS203", "Azure", "CVO", False)],
    "metrics_current": [("NetappCVOInformaticaNonProdCUS01", 8 * TIB, 2 * TIB, NOW - timedelta(hours=1)),
                        ("gcpuse4bcvoblpd01", 60 * TIB, 12 * TIB, NOW - timedelta(days=3))],
    "volumes_cache": [("NetappCVOInformaticaNonProdCUS01", 4 * TIB), ("gcpuse4bcvoblpd01", 90 * TIB)],
    "hardware_inventory": [
        ("NetappCVOInformaticaNonProdCUS01", inv(LIC), "2026-12-31T10:00:00"),
        ("gcpuse4acvoblpd02", inv([{"package": "cloud", "scope": "node", "entries": 1, "expires": iso(200)}]),
         "2026-12-31T10:00:00"),
        ("ddc-a400", inv([{"package": "nfs", "expires": None}]), "2026-12-31T10:00:00"),
    ],
}


def test_cvo_endpoint_shape():
    out = with_db(CVO, api._cvo_collect)
    names = [i["array_name"] for i in out["items"]]
    assert "ddc-a400" not in names and names[-1] == "NetAppCVOETLNPEUS203"    # disabled last
    first = out["items"][0]
    assert first["array_name"] == "NetappCVOInformaticaNonProdCUS01"
    assert first["licence"]["level"] == "critical" and first["licence"]["nodes"] == 2
    assert first["licence"]["features"] == ["nfs", "s3"]
    assert first["usable_tib"] == 8.0 and first["used_pct"] == 25.0 and first["provisioned_pct"] == 50.0
    assert first["reporting"] is True
    by = {i["array_name"]: i for i in out["items"]}
    assert by["gcpuse4acvoblpd02"]["licence"]["level"] == "ok"
    assert by["gcpuse4bcvoblpd01"]["licence"] is None and by["gcpuse4bcvoblpd01"]["reporting"] is False
    assert by["gcpuse4bcvoblpd01"]["provisioned_pct"] == 150.0                 # thin / tiered
    assert out["counts"] == {"expired": 0, "critical": 1, "warning": 0, "ok": 1, "unknown": 1}
    assert out["totals"]["usable_tib"] == 68.0 and out["totals"]["provisioned_tib"] == 94.0


def test_cvo_endpoint_caches():
    saved = api._cvo_collect
    calls = []
    api._cvo_collect = lambda: calls.append(1) or {"items": []}
    api._cache.pop("cvo", None)
    try:
        asyncio.run(api.cvo_licensing())
        asyncio.run(api.cvo_licensing())
        assert len(calls) == 1
    finally:
        api._cvo_collect = saved
        api._cache.pop("cvo", None)


if __name__ == "__main__":
    run_tests(dict(globals()), "CVO licences")
