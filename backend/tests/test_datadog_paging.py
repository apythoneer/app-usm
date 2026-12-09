"""
Datadog paging: location of an array, the paging scope (vendor x location,
severities, mute rules), dispatch gating, and recovery events that carry the same
aggregation key, host and tags as the alert they clear.

    cd backend && python tests/test_datadog_paging.py
"""

import json

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import FakeCursor, fake_cursor, run_tests

from app.collectors import alert_utils as au
from app.services import notification as nt
import app.db.session as session


SCOPE = {
    "targets": ["pure|Cloud-AZU", "netapp|ODC"],
    "severities": ["critical"],
    "mute": [{"vendor": "", "field": "event", "op": "contains", "value": "phone home",
              "enabled": True, "note": "phone-home nag"}],
}


def _alert(vendor="pure", severity="critical", event="Controller failed", **kw):
    return {"vendor": vendor, "severity": severity, "event": event, "array_name": "a1",
            "message_id": 7, "opened": "2026-12-08T10:00:00+00:00", **kw}


# ── location ─────────────────────────────────────────────────────────────────

def test_location_is_dc_or_csp():
    assert au.paging_location("ODC") == "ODC"
    assert au.paging_location("odc") == "ODC"
    assert au.paging_location("Cloud-AZU-EUS2") == "Cloud-AZU"
    assert au.paging_location("cloud-aws-eus2-2a") == "Cloud-AWS"
    assert au.paging_location("Cloud-GCP-CUS1-1a") == "Cloud-GCP"
    assert au.paging_location("") == "Unassigned"
    assert au.paging_location(None) == "Unassigned"


# ── decision ─────────────────────────────────────────────────────────────────

def test_scope_pages_only_selected_pairs():
    assert au.paging_decision(SCOPE, _alert(), "Cloud-AZU")[0]
    assert au.paging_decision(SCOPE, _alert(vendor="netapp"), "ODC")[0]
    assert not au.paging_decision(SCOPE, _alert(vendor="netapp"), "Cloud-AZU")[0]   # CVO not selected
    assert not au.paging_decision(SCOPE, _alert(), "ODC")[0]                         # Pure at ODC not selected


def test_scope_severities_and_mute():
    pages, why = au.paging_decision(SCOPE, _alert(severity="warning"), "Cloud-AZU")
    assert not pages and "warning" in why
    pages, why = au.paging_decision(SCOPE, _alert(event="A new version of the phone home service"), "Cloud-AZU")
    assert not pages and "muted" in why
    off = dict(SCOPE, mute=[dict(SCOPE["mute"][0], enabled=False)])
    assert au.paging_decision(off, _alert(event="phone home"), "Cloud-AZU")[0]


def test_no_scope_and_no_env_lists_pages_nothing():
    from app.core.config import get_settings
    st = get_settings()
    saved = (st.datadog_notify_groups, st.datadog_notify_vendors)
    try:
        st.datadog_notify_groups, st.datadog_notify_vendors = "", ""
        pages, why = au.paging_decision(None, _alert(), "Cloud-AZU", "cloud-azu-eus2")
        assert not pages and "no paging scope" in why
        st.datadog_notify_groups = "Cloud-AZU"
        assert au.paging_decision(None, _alert(), "Cloud-AZU", "cloud-azu-eus2")[0]
        assert not au.paging_decision(None, _alert(), "ODC", "odc")[0]
    finally:
        st.datadog_notify_groups, st.datadog_notify_vendors = saved


# ── dispatch ─────────────────────────────────────────────────────────────────

def _dispatch(alerts, scope, groups, notified=None):
    from app.core.config import get_settings
    st = get_settings()
    cur = FakeCursor({
        "datadog_paging_enabled": [("datadog_paging_enabled", "true"),
                                   ("datadog_paging_since", "2026-12-01T00:00:00+00:00")],
        "datadog_paging_scope": [(json.dumps(scope),)],
        "managed_arrays": list(groups.items()),
        "SELECT datadog_notified": notified or [],
    })
    sent = []
    orig = (session.get_db_cursor, nt.send_datadog_alert, st.datadog_enabled)
    au._paging_cache.update(enabled=None, since=None, ts=0.0)
    au._scope_cache.update(scope=None, ts=0.0)
    au._group_cache.clear()
    au._group_cache_ts = 0.0
    try:
        session.get_db_cursor = fake_cursor(cur)
        nt.send_datadog_alert = lambda a, check_severity=True: sent.append(dict(a)) or {"id": "1", "uid": "u", "url": ""}
        st.datadog_enabled = True
        n = au.dispatch_datadog_new("USM", "pure", alerts)
    finally:
        session.get_db_cursor, nt.send_datadog_alert, st.datadog_enabled = orig
    return n, sent, cur


def test_dispatch_pages_in_scope_only_and_stamps():
    alerts = [_alert(array_name="azpure", message_id=1),
              _alert(array_name="odcpure", message_id=2),
              _alert(array_name="azpure", message_id=3, severity="warning")]
    n, sent, cur = _dispatch(alerts, SCOPE, {"azpure": "Cloud-AZU-EUS2", "odcpure": "ODC"})
    assert n == 1 and [a["message_id"] for a in sent] == [1]
    assert sent[0]["paging_location"] == "Cloud-AZU"
    assert len(cur.sql("UPDATE USM.messages SET datadog_notified")) == 1


def test_dispatch_skips_alerts_opened_before_switch_on():
    n, sent, _ = _dispatch([_alert(array_name="azpure", opened="2026-11-01T00:00:00+00:00")],
                           SCOPE, {"azpure": "Cloud-AZU-EUS2"})
    assert n == 0 and not sent


def test_dispatch_skips_open_event_but_repages_after_recovery():
    groups = {"azpure": "Cloud-AZU-EUS2"}
    # Datadog event still open (sent, no recovery yet): never paged twice.
    n, sent, _ = _dispatch([_alert(array_name="azpure")], SCOPE, groups,
                           notified=[("2026-12-08 10:05:00", None)])
    assert n == 0 and not sent
    # Recovery already sent and the alert re-opened: pages again, clears the recovery.
    n, sent, cur = _dispatch([_alert(array_name="azpure")], SCOPE, groups,
                             notified=[("2026-12-08 10:05:00", "2026-12-08 11:00:00")])
    assert n == 1 and len(sent) == 1
    assert any("datadog_resolved=NULL" in sql for sql, _ in cur.calls)


def test_recovery_keeps_send_time_and_stamps_resolved():
    from app.core.config import get_settings
    st = get_settings()
    cur = FakeCursor({"resolved=1": [(7, "Controller failed", "critical", "controller")],
                      "managed_arrays": [("azpure", "Cloud-AZU-EUS2")]})
    orig = (session.get_db_cursor, nt.resolve_datadog_alert, st.datadog_enabled)
    au._group_cache.clear()
    au._group_cache_ts = 0.0
    try:
        session.get_db_cursor = fake_cursor(cur)
        nt.resolve_datadog_alert = lambda *a, **kw: {"id": "2"}
        st.datadog_enabled = True
        n = au.push_datadog_resolutions("USM", "azpure", "pure")
    finally:
        session.get_db_cursor, nt.resolve_datadog_alert, st.datadog_enabled = orig
    sqls = [sql for sql, _ in cur.calls]
    assert n == 1
    assert any("datadog_resolved IS NULL" in q for q in sqls if q.startswith("SELECT message_id"))
    assert any(q.startswith("UPDATE USM.messages SET datadog_resolved=GETDATE()") for q in sqls)
    assert not any("datadog_notified=NULL" in q for q in sqls)


# ── recovery tags ────────────────────────────────────────────────────────────

def test_recovery_carries_same_key_host_and_tags():
    from app.core.config import get_settings
    st = get_settings()
    posts = []
    orig = (nt.post_datadog_event, st.datadog_enabled)
    try:
        nt.post_datadog_event = lambda **kw: posts.append(kw) or {"id": "1", "uid": "", "url": ""}
        st.datadog_enabled = True
        alert = _alert(array_name="azpure", component_type="controller", paging_location="Cloud-AZU")
        nt.send_datadog_alert(alert, check_severity=False)
        nt.resolve_datadog_alert("pure", "azpure", 7, "Controller failed", severity="critical",
                                 component_type="controller", location="Cloud-AZU")
    finally:
        nt.post_datadog_event, st.datadog_enabled = orig
    opened, resolved = posts
    assert opened["agg_key"] == resolved["agg_key"]
    assert opened["host"] == resolved["host"] == "azpure"
    assert sorted(opened["tags"]) == sorted(resolved["tags"])
    assert "location:Cloud-AZU" in opened["tags"] and resolved["status"] == "ok"


def test_validate_without_key_explains():
    from app.core.config import get_settings
    st = get_settings()
    saved = st.datadog_api_key
    try:
        st.datadog_api_key = ""
        r = nt.validate_datadog_key()      # KeePass is stubbed to fail in tests
        assert r["ok"] is False and "No API key" in r["detail"]
    finally:
        st.datadog_api_key = saved


if __name__ == "__main__":
    run_tests(dict(globals()), "datadog paging")
