"""
CMDB context beyond the per-page lookup: Hosts filters (environment / SOX / owner /
decommissioning / app search), the who-depends roll-up (GET /hosts/cmdb-summary,
used by the array dialog's Apps & owners tab) and volume context (GET /volumes).
No database: profiles and host rows are stubbed.

    cd backend && python tests/test_cmdb_context.py
"""

import asyncio

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import fake_cursor, run_tests

from app.services import cmdb
from app.api.v1 import hosts as hosts_api, volumes as volumes_api


def app(acr, sox=False, bia=False, critical=False):
    return {"acronym": acr, "name": acr.title(), "sox": sox, "bia": bia, "critical": critical, "tier": None}


def prof(name, env, team, apps=(), sox=None):
    apps = list(apps)
    return {"cmdb_name": name, "environment": env, "support_group": team, "physical_virtual": None, "os": "Linux",
            "server_function": None, "apps": apps, "sox_in_scope": False,
            "sox": any(a["sox"] for a in apps) if sox is None else sox,
            "bia": any(a["bia"] for a in apps), "critical": any(a["critical"] for a in apps)}


PROFILES = {
    "ORA1": prof("ora1", "PRODUCTION", "NA UNIX", [app("BILL", sox=True, critical=True)]),
    "ORA2": prof("ora2", "PRODUCTION", "NA UNIX", [app("BILL", sox=True), app("CRM")]),
    "WEB1": prof("web1", "TEST", "NA WINDOWS", [app("CRM")]),
    "OLD1": prof("old1", "DECOM-SOAK", "NA UNIX", [], sox=True),       # SOX by audit scope, no apps
    "ESX01": prof("esx01", "PRODUCTION", "NA VIRTUAL INFRA", [app("VSPHERE")]),
}

HOSTS = [  # array_name, host_name — ora1 is zoned to two arrays, once with two entries
    ("arr1", "a1-01_ora1"), ("arr1", "ora1"), ("arr2", "ora1.corp.intranet"),
    ("arr1", "ora2"), ("arr2", "web1"), ("arr1", "old1"), ("arr1", "esx01"), ("arr1", "ghost"),
]


def _rows(array=None):
    return [{"array_name": a, "host_name": h, "vendor": "hpe", "host_group": None}
            for a, h in HOSTS if array is None or a == array]


def _patch(module, **attrs):
    saved = {k: getattr(module, k) for k in attrs}
    for k, v in attrs.items():
        setattr(module, k, v)
    return lambda: [setattr(module, k, v) for k, v in saved.items()]


class PageCur:
    """Answers the page fetch (SELECT * ... WHERE (array_name = ? AND host_name = ?) OR ...)."""

    def __init__(self):
        self._rows = []

    def execute(self, sql, params=None):
        pairs = list(zip(params[0::2], params[1::2]))
        self._rows = [{"array_name": a, "host_name": h, "vendor": "hpe", "volumes": '["v1"]'} for a, h in pairs]
        return self

    def fetchall(self):
        return self._rows


def _with_stubs(fn):
    restore = [
        _patch(cmdb, profiles=lambda keys: {k: v for k, v in PROFILES.items() if k in keys}),
        _patch(hosts_api, _host_keys_rows=lambda array_name, vendor: _rows(array_name),
               get_db_cursor=fake_cursor(PageCur()), rows_to_dicts=lambda cur, rows: rows,
               is_postgres=lambda: True),
    ]
    hosts_api._summary_cache.clear()
    try:
        return fn()
    finally:
        for r in restore:
            r()
        hosts_api._summary_cache.clear()


def _list(**kw):
    args = dict(array_name=None, search=None, vendor=None, environment=None, sox=None, owner=None, decom=None,
                limit=50, offset=0, sort_by=None, sort_dir="asc")
    args.update(kw)
    return _with_stubs(lambda: asyncio.run(hosts_api.list_hosts(**args)))


def names(out):
    return [(h["array_name"], h["host_name"]) for h in out["data"]]


def test_filters_environment_sox_owner_decom():
    assert {h for _, h in names(_list(environment="PRODUCTION"))} == {"a1-01_ora1", "ora1", "ora1.corp.intranet", "ora2", "esx01"}
    assert {h for _, h in names(_list(environment="none"))} == {"ghost"}
    sox = _list(sox=True)
    assert {h for _, h in names(sox)} == {"a1-01_ora1", "ora1", "ora1.corp.intranet", "ora2", "old1"}
    assert sox["cmdb_available"] is True and all(h["cmdb"]["sox"] for h in sox["data"])
    assert names(_list(owner="na windows")) == [("arr2", "web1")]                   # case-insensitive, exact
    assert names(_list(decom=True)) == [("arr1", "old1")]
    assert names(_list(environment="PRODUCTION", array_name="arr2")) == [("arr2", "ora1.corp.intranet")]


def test_search_matches_app_and_owner_and_pages():
    assert {h for _, h in names(_list(search="crm"))} == {"ora2", "web1"}            # app acronym
    assert {h for _, h in names(_list(search="windows"))} == {"web1"}                # owner team
    assert names(_list(search="ghost")) == [("arr1", "ghost")]                       # host name still works
    page = _list(sox=True, limit=2, offset=2)
    assert page["total"] == 5 and len(page["data"]) == 2
    assert page["data"][0]["volumes"] == ["v1"]                                      # full row fetched for the page


def test_cmdb_sort_keeps_blanks_last():
    for d in ("asc", "desc"):
        out = _list(sort_by="support_group", sort_dir=d)
        teams = [(h["cmdb"] or {}).get("support_group") for h in out["data"]]
        assert teams[-1] is None and None not in teams[:-1]
    asc = [(h["cmdb"] or {}).get("support_group") for h in _list(sort_by="support_group")["data"]][:-1]
    assert asc == sorted(asc)


def test_plain_listing_stays_in_sql():
    called = []
    restore = _patch(hosts_api, _fetch_hosts=lambda *a: called.append(a) or {"total": 0, "rows": []})
    try:
        out = _list()
    finally:
        restore()
    assert called and out["data"] == []


def test_summary_counts_distinct_servers():
    s = _with_stubs(lambda: asyncio.run(hosts_api.hosts_cmdb_summary(array_name=None, vendor=None)))
    assert s["available"] and s["hosts"] == 8
    assert s["servers"] == 6 and s["hypervisors"] == 1                              # ora1 counted once
    assert s["matched"] == 4 and s["unmatched"] == 1 and s["match_pct"] == 80.0
    assert s["sox_servers"] == 3 and s["critical_servers"] == 1 and s["decom_servers"] == 1
    assert s["environments"][0] == {"environment": "PRODUCTION", "servers": 2}
    assert s["owners"][0] == {"team": "NA UNIX", "servers": 3, "sox_servers": 3}
    bill = s["apps"][0]
    assert bill["acronym"] == "BILL" and bill["sox"] and bill["critical"] and bill["servers"] == 2
    assert bill["arrays"] == ["arr1", "arr2"] and [a["acronym"] for a in s["apps"]] == ["BILL", "CRM"]
    assert all(a["acronym"] != "VSPHERE" for a in s["apps"])                        # hypervisor apps left out


def test_array_summary_shows_other_arrays():
    s = _with_stubs(lambda: asyncio.run(hosts_api.hosts_cmdb_summary(array_name="arr1", vendor=None)))
    assert s["hosts"] == 6 and s["matched"] == 3
    bill = next(a for a in s["apps"] if a["acronym"] == "BILL")
    assert bill["arrays"] == ["arr1", "arr2"]                                       # ora1 is also on arr2
    crm = next(a for a in s["apps"] if a["acronym"] == "CRM")
    assert crm["servers"] == 1 and crm["arrays"] == ["arr1"]                         # web1 (arr2) is out of scope


def test_summary_unavailable_off_postgres():
    restore = _patch(hosts_api, is_postgres=lambda: False)
    try:
        assert asyncio.run(hosts_api.hosts_cmdb_summary(array_name=None, vendor=None)) == {"available": False}
    finally:
        restore()


def test_merge_and_decom():
    m = cmdb.merge([PROFILES["ORA2"], PROFILES["WEB1"], PROFILES["OLD1"]])
    assert m["servers"] == 3 and m["environments"] == ["DECOM-SOAK", "PRODUCTION", "TEST"]
    assert m["owners"] == ["NA UNIX", "NA WINDOWS"] and m["sox"] and m["decom"]
    assert [a["acronym"] for a in m["apps"]] == ["BILL", "CRM"]
    assert cmdb.merge([]) is None
    assert cmdb.is_decom(PROFILES["OLD1"]) and not cmdb.is_decom(PROFILES["ORA1"]) and not cmdb.is_decom(None)


class GroupCur:
    def execute(self, sql, params=None):
        self._rows = [("pure1", "hg-ora", '["ora1", "ora2"]'), ("pure1", "hg-esx", '["esx01"]')]
        return self

    def fetchall(self):
        return self._rows


def test_volume_context_hosts_groups_and_volume_group_fallback():
    vols = [
        {"array_name": "hpe1", "vendor": "hpe", "volume_name": "bill-data", "hosts": ["a1-01_ora1", "web1"], "host_groups": []},
        {"array_name": "pure1", "vendor": "pure", "volume_name": "x", "hosts": [], "host_groups": ["hg-ora"]},
        {"array_name": "pure1", "vendor": "pure", "volume_name": "web1/data01", "hosts": [], "host_groups": ["hg-esx"]},
        {"array_name": "pure1", "vendor": "pure", "volume_name": "nobody/data", "hosts": ["esx01"], "host_groups": []},
        {"array_name": "hpe1", "vendor": "hpe", "volume_name": "unmapped", "hosts": [], "host_groups": []},
    ]
    restore = [_patch(cmdb, profiles=lambda keys: {k: v for k, v in PROFILES.items() if k in keys}),
               _patch(volumes_api, is_postgres=lambda: True, get_db_cursor=fake_cursor(GroupCur()))]
    try:
        assert volumes_api._attach_cmdb(vols) is True
    finally:
        for r in restore:
            r()
    a, b, c, d, e = (v["cmdb"] for v in vols)
    assert a["servers"] == 2 and a["via"] == "hosts" and [x["acronym"] for x in a["apps"]] == ["BILL", "CRM"]
    assert b["servers"] == 2 and b["sox"] and b["owners"] == ["NA UNIX"]           # through the host group
    assert c["via"] == "volume group" and c["servers"] == 1 and c["environments"] == ["TEST"]   # ESX-only -> vgroup
    assert d["via"] == "hosts" and d["apps"][0]["acronym"] == "VSPHERE"             # vgroup unknown: keep the ESX
    assert e is None


if __name__ == "__main__":
    run_tests(dict(globals()), "CMDB context")
