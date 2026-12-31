"""
Context from the shared stormart tables: CMDB profiles for hosts
(app/services/cmdb.py), backup coverage (GET /backup/coverage) and lifecycle
expiry (GET /lifecycle/expiring). No database: a scripted cursor answers each
query by SQL substring.

    cd backend && python tests/test_stormart_context.py
"""

import asyncio
from datetime import datetime, timedelta, timezone

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from app.services import cmdb
from app.api.v1 import backup, hosts as hosts_api, lifecycle

NOW = datetime.now(timezone.utc)


class Cur:
    """execute() / execute_native() recorder; `answers` maps SQL substring -> rows."""

    def __init__(self, answers):
        self.answers, self.calls, self._rows = answers, [], []

    def _run(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))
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

    def fetchone(self):
        return self._rows[0] if self._rows else None


def _patch(module, **attrs):
    saved = {k: getattr(module, k) for k in attrs}
    for k, v in attrs.items():
        setattr(module, k, v)
    return lambda: [setattr(module, k, v) for k, v in saved.items()]


# ── CMDB ─────────────────────────────────────────────────────────────────────

def test_host_keys_cover_array_naming():
    assert cmdb.host_keys("usddcora168_orad15ddc") == ["USDDCORA168", "ORAD15DDC"]   # HPE server_alias
    assert cmdb.host_keys("g20-24b1_orad07idc") == ["G20-24B1", "ORAD07IDC"]           # location_server
    assert cmdb.host_keys("sapappd01.corp.intranet") == ["SAPAPPD01"]                  # FQDN
    assert cmdb.host_keys("lxomp32t") == ["LXOMP32T"]
    assert cmdb.host_keys("") == [] and cmdb.host_keys(None) == []


def test_profiles_merge_apps_flags_and_sox_scope():
    cur = Cur({
        'FROM stormart."CMSHost"': [("SRV1", "srv1", "PRODUCTION", "NA UNIX", "Physical", "AIX 7.2", "DB")],
        'FROM stormart."CMSMal2Server"': [
            ("SRV1", "BILL", "Billing", False, True, False, None),
            ("SRV1", "BILL", "Billing", True, False, False, None),      # same app, second link: flags merge
            ("SRV1", "CRM", "Customer", False, False, True, "01. Tier"),
            ("APPONLY", "X", "X app", False, False, False, None),
        ],
        'FROM stormart."ASR_SOX_InScope"': [("SRV2",)],
    })
    restore = _patch(cmdb, get_db_cursor=fake_cursor(cur), is_postgres=lambda: True)
    cmdb.clear_cache()
    try:
        p = cmdb.profiles(["SRV1", "SRV2", "APPONLY", "MISSING"])
        again = cmdb.profiles(["SRV1"])
    finally:
        restore(); cmdb.clear_cache()
    s1 = p["SRV1"]
    assert s1["environment"] == "PRODUCTION" and s1["support_group"] == "NA UNIX"
    assert [a["acronym"] for a in s1["apps"]] == ["BILL", "CRM"]           # SOX first
    assert s1["apps"][0]["sox"] and s1["apps"][0]["bia"]                   # merged
    assert s1["sox"] and s1["bia"] and s1["critical"]
    assert p["SRV2"]["sox"] and p["SRV2"]["sox_in_scope"] and p["SRV2"]["cmdb_name"] is None
    assert "MISSING" not in p and p["APPONLY"]["apps"][0]["acronym"] == "X"
    assert again["SRV1"] is s1 and len(cur.calls) == 3                     # second call cached
    # people columns are never selected
    assert not any("DIRECTOR" in sql or "MANAGER" in sql or "CONTACT" in sql for sql, _ in cur.calls)


def test_profiles_off_postgres_is_empty():
    restore = _patch(cmdb, is_postgres=lambda: False)
    try:
        assert cmdb.profiles(["SRV1"]) == {}
    finally:
        restore()


def test_hypervisors_are_recognised():
    assert cmdb.is_hypervisor("odcesx12_x")
    assert cmdb.is_hypervisor("blade1", {"os": "VMware ESXi 8.0", "apps": []})
    assert cmdb.is_hypervisor("hcdnx20q-b1", {"os": "Windows", "apps": [{"acronym": "VSPHERE"}]})
    assert not cmdb.is_hypervisor("lxomp32t", {"os": "Red Hat", "apps": [{"acronym": "CRM"}]})


def test_hosts_api_attaches_cmdb_per_page():
    prof = {"cmdb_name": "SRV1", "environment": "TEST", "apps": []}
    restore = _patch(hosts_api, is_postgres=lambda: True)
    restore2 = _patch(cmdb, profiles=lambda keys: {"SRV1": prof} if "SRV1" in keys else {})
    try:
        rows = [{"host_name": "srv1_alias"}, {"host_name": "nobody"}]
        assert hosts_api._attach_cmdb(rows) is True
        assert rows[0]["cmdb"] is prof and rows[1]["cmdb"] is None
    finally:
        restore(); restore2()
    restore = _patch(hosts_api, is_postgres=lambda: False)
    try:
        rows = [{"host_name": "srv1"}]
        assert hosts_api._attach_cmdb(rows) is False and "cmdb" not in rows[0]
    finally:
        restore()


# ── Backup coverage ──────────────────────────────────────────────────────────

def _coverage(job_rows, env="PRODUCTION", days=7):
    profiles = {
        "OK1": {"cmdb_name": "ok1", "environment": "PRODUCTION", "apps": [], "sox": False, "bia": False, "critical": False},
        "RISK1": {"cmdb_name": "risk1", "environment": "PRODUCTION", "apps": [{"acronym": "BILL"}], "sox": True, "bia": False, "critical": False},
        "NONE1": {"cmdb_name": "none1", "environment": "PRODUCTION", "apps": [], "sox": False, "bia": True, "critical": False},
        "TEST1": {"cmdb_name": "test1", "environment": "TEST", "apps": [], "sox": False, "bia": False, "critical": False},
        "HYP1": {"cmdb_name": "hyp1", "environment": "PRODUCTION", "apps": [{"acronym": "VSPHERE"}]},
    }
    cur = Cur({
        "hosts_cache": [("ok1_a", "arr1", "hpe"), ("ok1_b", "arr2", "pure"), ("risk1", "arr1", "hpe"),
                        ("none1.corp", "arr3", "hitachi"), ("test1", "arr1", "hpe"),
                        ("hyp1", "arr1", "hpe"), ("esx01", "arr1", "hpe"), ("ghost", "arr1", "hpe")],
        "GROUP BY 1": job_rows,
        "SELECT min(start_time)": [(NOW - timedelta(days=50),)],
    })
    r1 = _patch(backup, get_db_cursor=fake_cursor(cur))
    r2 = _patch(cmdb, profiles=lambda keys: {k: v for k, v in profiles.items() if k in keys})
    try:
        return backup._query_coverage(env, days), cur
    finally:
        r1(); r2()


def test_coverage_statuses_and_scope():
    d, cur = _coverage([
        ("OK1", NOW - timedelta(days=1), NOW - timedelta(days=1), "Completed", 3, 0),
        ("RISK1", NOW - timedelta(days=20), NOW - timedelta(hours=5), "Failed", 4, 4),
    ])
    by = {r["server"]: r for r in d["rows"]}
    assert set(by) == {"ok1", "risk1", "none1"}                # TEST, hypervisors, unmatched left out
    assert by["ok1"]["status"] == "protected" and by["ok1"]["arrays"] == ["arr1", "arr2"]
    assert by["risk1"]["status"] == "at_risk" and by["risk1"]["failed_window"] == 4
    assert by["none1"]["status"] == "not_backed_up" and by["none1"]["last_job"] is None
    assert [r["server"] for r in d["rows"]] == ["none1", "risk1", "ok1"]   # worst first
    s = d["summary"]
    assert (s["servers"], s["protected"], s["at_risk"], s["not_backed_up"]) == (3, 1, 1, 1)
    assert s["sox_gaps"] == 1 and s["critical_gaps"] == 1
    assert s["hypervisors_excluded"] == 2 and s["array_hosts_not_in_cmdb"] == 1
    assert d["environments"] == {"PRODUCTION": 3, "TEST": 1}
    jobs_sql, params = next(c for c in cur.calls if "GROUP BY 1" in c[0])
    assert "job_status = ANY(%s)" in jobs_sql and params[1] == 7 and sorted(params[3]) == ["NONE1", "OK1", "RISK1"]


def test_coverage_all_environments_and_window():
    d, _ = _coverage([("OK1", NOW - timedelta(days=5), NOW - timedelta(days=5), "Completed", 1, 0)], env="ALL", days=3)
    by = {r["server"]: r["status"] for r in d["rows"]}
    assert by == {"ok1": "at_risk", "risk1": "not_backed_up", "none1": "not_backed_up", "test1": "not_backed_up"}


def test_coverage_endpoint_validates():
    restore = _patch(backup, is_postgres=lambda: True)
    try:
        try:
            asyncio.run(backup.backup_coverage(env="PRODUCTION", days=5))
            raise AssertionError("days=5 accepted")
        except backup.HTTPException as e:
            assert e.status_code == 422
    finally:
        restore()
    restore = _patch(backup, is_postgres=lambda: False)
    try:
        try:
            asyncio.run(backup.backup_coverage(env="PRODUCTION", days=7))
            raise AssertionError("served without Postgres")
        except backup.HTTPException as e:
            assert e.status_code == 503
    finally:
        restore()


# ── Lifecycle ────────────────────────────────────────────────────────────────

def _lifecycle(answers, postgres=True):
    cur = Cur(answers)
    restore = _patch(lifecycle, get_db_cursor=fake_cursor(cur), is_postgres=lambda: postgres)
    try:
        return lifecycle._collect()
    finally:
        restore()


def d(days):
    return NOW + timedelta(days=days)


BASE = {
    "managed_arrays": [("054d", "hpe", d(-100).date(), None), ("01mr", "hpe", d(200), d(400)),
                       ("far", "pure", d(800), d(170))],
    "storagegrid_dim_grid": [("storagegrid:nadn1an01", "LUMEN", d(19).date(), d(19).date(), d(800), 4100)],
    "pure_dim_certificate": [("pure:psdnpa040", "management", "array.corp", "imported", d(60)),
                             ("pure:psdnpa040", "kmip", "k.corp", "imported", d(400))],
    "ontap_dim_certificate": [
        ("ontap:c1", "svm1", "svm", "server", "c-old", "svm1.corp", d(-200)),   # renewed below
        ("ontap:c1", "svm1", "svm", "server", "c-new", "svm1.corp", d(300)),
        ("ontap:c1", "svm2", "svm", "server", "a", "svm2.corp", d(-500)),       # two expired copies:
        ("ontap:c1", "svm2", "svm", "server", "b", "svm2.corp", d(-150)),       # only the newest counts
    ],
}


def test_lifecycle_windows_levels_and_mapping():
    out = _lifecycle(BASE)
    got = {(i["kind"], i["system"], i["item"]): i for i in out["items"]}
    assert ("eosl", "054d", "End of support (EOSL)") in got and got[("eosl", "054d", "End of support (EOSL)")]["level"] == "expired"
    assert ("eosl", "01mr", "End of support (EOSL)") in got                    # 200 days: inside 365
    assert not any(i["system"] == "01mr" and i["kind"] == "maintenance" for i in out["items"])   # 400 > 180
    assert any(i["system"] == "far" and i["kind"] == "maintenance" for i in out["items"])        # 170 <= 180
    lic = next(i for i in out["items"] if i["kind"] == "license")
    assert lic["level"] == "critical" and lic["detail"] == "4,100 TB licensed" and lic["array_name"] is None
    pure = [i for i in out["items"] if i["vendor"] == "pure" and i["kind"] == "certificate"]
    assert len(pure) == 1 and pure[0]["level"] == "warning"                   # 400 days left out
    ontap = [i for i in out["items"] if i["vendor"] == "netapp"]
    assert len(ontap) == 1 and ontap[0]["detail"] == "svm2.corp" and -151 <= ontap[0]["days_left"] <= -150
    assert [i["level"] for i in out["items"]] == sorted((i["level"] for i in out["items"]),
                                                        key={"expired": 0, "critical": 1, "warning": 2}.get)
    assert out["counts"]["expired"] == 2 and all(v == "ok" for v in out["sources"].values())


def test_lifecycle_source_failure_is_isolated():
    answers = dict(BASE, pure_dim_certificate=RuntimeError("relation does not exist"))
    out = _lifecycle(answers)
    assert out["sources"]["pure"].startswith("failed") and out["sources"]["ontap"] == "ok"
    assert any(i["vendor"] == "storagegrid" for i in out["items"])


def test_lifecycle_off_postgres_uses_inventory_only():
    out = _lifecycle(BASE, postgres=False)
    # ORBITS' own tables only: inventory dates and the collector's ONTAP licences, no stormart
    assert set(out["sources"]) == {"inventory", "ontap_licences"}
    assert {i["kind"] for i in out["items"]} <= {"eosl", "maintenance"}


if __name__ == "__main__":
    run_tests(dict(globals()), "stormart context")
