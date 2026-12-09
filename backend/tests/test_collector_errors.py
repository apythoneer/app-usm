"""
Honest collector outcomes: classified failure reasons instead of a blanket
"Authentication failed", a separate `stale` state for runs that fetched nothing new,
the per-job ok/stale/failed counts, the HPE host fallback and the Pure REST 2 logout.

    cd backend && python tests/test_collector_errors.py
"""

import asyncio
import sys
import types

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import run_tests

import requests

from app.collectors import base
from app.collectors.base import (
    BaseCollector, describe_credential_error, describe_http_status, describe_request_error,
)
from app.schemas.array import ArrayConfig

# scheduler.py imports APScheduler at module level; CI installs only pure-Python deps
try:
    import apscheduler  # noqa: F401
except ImportError:
    for name in ("apscheduler", "apscheduler.schedulers", "apscheduler.schedulers.asyncio",
                 "apscheduler.triggers", "apscheduler.triggers.cron", "apscheduler.triggers.interval"):
        sys.modules[name] = types.ModuleType(name)
    sys.modules["apscheduler.schedulers.asyncio"].AsyncIOScheduler = object
    sys.modules["apscheduler.triggers.cron"].CronTrigger = object
    sys.modules["apscheduler.triggers.interval"].IntervalTrigger = object


# ── reason classification ────────────────────────────────────────────────────

def test_request_errors_are_classified():
    h = "hvdnp5409-sp.corp.intranet"
    assert describe_request_error(requests.exceptions.ConnectTimeout("x"), h) == f"connect timeout ({h})"
    assert describe_request_error(requests.exceptions.ReadTimeout("x"), h) == f"read timeout ({h})"
    dns = requests.exceptions.ConnectionError(
        "HTTPSConnectionPool: Max retries exceeded (Caused by NameResolutionError(\"Failed to "
        "resolve 'x' ([Errno -2] Name or service not known)\"))")
    assert describe_request_error(dns, h) == f"DNS did not resolve ({h})"
    refused = requests.exceptions.ConnectionError("[Errno 111] Connection refused")
    assert describe_request_error(refused, h) == f"connection refused ({h})"
    assert describe_request_error(requests.exceptions.ConnectionError("reset"), h) == f"host unreachable ({h})"
    assert describe_request_error(requests.exceptions.SSLError("bad cert"), h) == f"TLS error ({h})"


def test_http_and_keepass_reasons():
    assert describe_http_status(404, "a") == "HTTP 404 from a"
    assert describe_http_status(401, "a") == "credentials rejected (HTTP 401 from a)"
    assert describe_http_status(503, "a", "GET pools") == "GET pools: HTTP 503 from a"
    e = Exception("Cannot retrieve credentials for 'F900': 404 Client Error: Not Found for url")
    assert describe_credential_error(e, "F900") == "no KeePass entry 'F900'"
    assert describe_credential_error(Exception("timed out"), "F900").startswith("KeePass unavailable")


# ── BaseCollector.run outcomes ───────────────────────────────────────────────

class Client:
    def __init__(self, err=None):
        self.last_error = err


def make(ctype="metrics", auth=True, data=None, err=None):
    class Fake(BaseCollector):
        VENDOR, COLLECTOR_TYPE = "hitachi", ctype

        def __init__(self):
            super().__init__(ArrayConfig(name="HV1", vendor="hitachi"))
            self.client = Client(err)

        def authenticate(self):
            return auth

        def collect(self):
            return data

        def save(self, d, result):
            return True

        def _write_to_cache(self, d):
            pass
    return Fake()


def test_auth_failure_reports_the_real_cause():
    r = make(auth=False, err="connect timeout (hvdnp5409-sp.corp.intranet)").run()
    assert not r.success and r.errors == ["connect timeout (hvdnp5409-sp.corp.intranet)"]
    assert r.to_dict()["status"] == "failed"
    r = make(auth=False).run()            # client recorded nothing: old wording
    assert r.errors == ["Authentication failed"]


def test_no_data_runs_are_stale_not_ok():
    r = make("metrics", data={"array_name": "HV1"}, err="GET pools: HTTP 503 from x").run()
    assert r.success and r.status == "stale"
    assert r.warnings == ["no capacity data this cycle; kept last-known metrics (GET pools: HTTP 503 from x)"]
    assert make("metrics", data={"capacity_total": 0}).run().status == "ok"    # standby head
    assert make("volumes", data={"volumes": {}, "hosts": {}}).run().status == "stale"
    assert make("volumes", data={"volumes": {}, "complete": True}).run().status == "ok"
    assert make("volumes", data={"volumes": {"v": {}}}).run().status == "ok"
    assert make("alerts", data={"messages": [], "fetch_ok": False}).run().status == "stale"
    assert make("alerts", data={"messages": [], "fetch_ok": True}).run().status == "ok"
    partial = make("alerts", data={"messages": [], "fetch_ok": True, "ok_sources": ["DKC"],
                                   "all_sources_ok": False}).run()
    assert partial.status == "stale" and "only DKC alert sources answered" in partial.warnings[0]


# ── scheduler counts ─────────────────────────────────────────────────────────

def test_job_status_counts_ok_stale_failed():
    from app.collectors import scheduler as sch
    arrays = [ArrayConfig(name=n, vendor="hitachi") for n in ("a", "b", "c", "d")]
    out = {
        "a": {"array_name": "a", "success": True, "status": "ok", "errors": [], "warnings": []},
        "b": {"array_name": "b", "success": True, "status": "stale", "errors": [],
              "warnings": ["no capacity data this cycle; kept last-known metrics"]},
        "c": {"array_name": "c", "success": False, "status": "failed", "errors": ["read timeout (c)"]},
        "d": {"array_name": "d", "success": False, "error": "crashed"},
    }
    sch.load_arrays = lambda: arrays
    sch.in_my_zone = lambda a: True
    sch._run_collector_sync = lambda vendor, ctype, arr: out[arr.name]
    asyncio.run(sch.run_collector_job("hitachi", "metrics"))
    st = sch.get_job_status()["hitachi_metrics"]
    assert (st["arrays_total"], st["arrays_success"], st["arrays_stale"], st["arrays_failed"]) == (4, 1, 1, 2)
    assert st["last_errors"] == [["read timeout (c)"], ["crashed"]]
    assert st["last_warnings"] == [{"array_name": "b", "warnings": out["b"]["warnings"]}]


# ── clients ──────────────────────────────────────────────────────────────────

class Resp:
    def __init__(self, code, body=None):
        self.status_code, self._body, self.text = code, body or {}, ""

    def json(self):
        return self._body


class Session:
    """Scripted requests.Session: host -> response or exception."""

    def __init__(self, by_host):
        self.by_host, self.calls = by_host, []
        self.headers, self.verify = {}, True

    def _answer(self, method, url, **kw):
        self.calls.append((method, url, kw.get("headers")))
        host = url.split("//", 1)[1].split("/", 1)[0].split(":", 1)[0]
        r = self.by_host.get(host, Resp(200))
        if isinstance(r, Exception):
            raise r
        return r

    def post(self, url, **kw):
        return self._answer("POST", url, **kw)

    def get(self, url, **kw):
        return self._answer("GET", url, **kw)

    def delete(self, url, **kw):
        return self._answer("DELETE", url, **kw)


def test_hpe_falls_back_from_fqdn_to_mgmt_ip():
    from app.collectors.hpe import client as hc
    hc.get_credentials = lambda key: {"username": "u", "password": "p"}
    c = hc.HPEClient("09rw", "HPE_sanadmin", fqdn="hpomp09rw.corp.intranet",
                     model="Primera A670", mgmt_ip="151.117.35.21")
    c._session = Session({
        "hpomp09rw.corp.intranet": requests.exceptions.ConnectionError("Name or service not known"),
        "151.117.35.21": Resp(201, {"key": "k"}),
    })
    assert c.authenticate()
    assert c.base_url == "https://151.117.35.21:443/api/v1" and c.last_error is None
    # every address fails: the reason names each one
    c = hc.HPEClient("09rw", "k", fqdn="f.example", mgmt_ip="10.0.0.1")
    c._session = Session({"f.example": requests.exceptions.ConnectionError("Name or service not known"),
                          "10.0.0.1": requests.exceptions.ConnectTimeout("t"),
                          "09rw": requests.exceptions.ConnectTimeout("t")})
    assert not c.authenticate()
    assert c.last_error.startswith("DNS did not resolve (f.example); connect timeout (10.0.0.1)")
    # an address that answers and rejects the login ends the search
    c = hc.HPEClient("09rw", "k", fqdn="f.example", mgmt_ip="10.0.0.1")
    c._session = Session({"f.example": Resp(403)})
    assert not c.authenticate() and c.last_error == "credentials rejected (HTTP 403 from f.example)"


def test_netapp_reports_why_it_could_not_connect():
    """A CVO that times out on every address used to show "Authentication failed"
    even though its KeePass credentials were fine."""
    from app.collectors.netapp import client as nc
    nc.get_credentials = lambda key: {"username": "u", "password": "p"}
    shared = Session({"cvo.example": requests.exceptions.ConnectTimeout("t"),
                      "10.0.0.9": requests.exceptions.ConnectTimeout("t"),
                      "cvo1": requests.exceptions.ConnectionError("Name or service not known")})
    real_session = nc.requests.Session
    nc.requests.Session = lambda: shared
    try:
        c = nc.NetAppClient("cvo1", "DII-collector account", fqdn="cvo.example", mgmt_ip="10.0.0.9")
        assert not c.authenticate()
        assert c.last_error == ("connect timeout (cvo.example); connect timeout (10.0.0.9); "
                                "DNS did not resolve (cvo1)")
        # a box that answers and rejects the login is a credentials problem
        shared.by_host = {"cvo.example": Resp(401)}
        assert not c.authenticate()
        assert c.last_error == "credentials rejected (HTTP 401 from cvo.example)"
        # success clears the previous reason
        shared.by_host = {}
        assert c.authenticate() and c.last_error is None
    finally:
        nc.requests.Session = real_session
    nc.get_credentials = lambda key: {"username": "", "password": ""}
    c = nc.NetAppClient("cvo1", "k", fqdn="cvo.example")
    assert not c.authenticate() and c.last_error == "KeePass entry 'k' has no username/password"


def test_hpe_eventlog_pull_gets_its_own_timeout():
    """Busy arrays need 60-90s to return the event log; the client default is 60s."""
    from app.collectors.hpe import alerts as ha
    seen = {}

    class Client:
        def get(self, endpoint, timeout=60):
            seen["endpoint"], seen["timeout"] = endpoint, timeout
            return {"members": [{"id": 7, "category": 2, "severity": 2, "time": "t"},
                                {"id": 8, "category": 1, "severity": 6, "time": "t"}]}

    col = ha.HPEAlertsCollector.__new__(ha.HPEAlertsCollector)
    col.array_name, col.client = "3vbe", Client()
    out = col.collect()
    assert seen["timeout"] == ha.settings.hpe_eventlog_timeout == 180
    assert seen["endpoint"].startswith("eventlog/minutes:")
    assert out["fetch_ok"] and [m["message_id"] for m in out["messages"]] == [7]


def test_missing_keepass_entry_is_named():
    from app.collectors.oracle import client as oc

    def gone(key):
        raise Exception(f"Cannot retrieve credentials for '{key}': 404 Client Error: Not Found")
    oc.get_credentials = gone
    c = oc.OracleZFSClient("o1", "ZFS_root")
    assert not c.authenticate() and c.last_error == "no KeePass entry 'ZFS_root'"


def test_pure_disconnect_logs_out_of_rest2():
    from app.collectors.pure import client as pc
    c = pc.PureClient("p1", fqdn="p1.example")
    c.session = Session({})
    c._v2_token = "tok"
    c.disconnect()
    posts = [x for x in c.__dict__.get("calls", [])]  # noqa: F841 (session dropped)
    assert c.session is None and c._v2_token is None


def test_pure_disconnect_sends_logout_with_token():
    from app.collectors.pure import client as pc
    c = pc.PureClient("p1", fqdn="p1.example")
    s = Session({})
    c.session, c._v2_token = s, "tok"
    c.disconnect()
    assert ("POST", f"https://p1.example/api/{pc.API_V2}/logout", {"x-auth-token": "tok"}) in s.calls
    assert s.calls[-1][0] == "DELETE"     # then the v1 session


if __name__ == "__main__":
    run_tests(dict(globals()), "collector error/status")
