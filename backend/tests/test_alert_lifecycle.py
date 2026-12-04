"""
Alert ids, timestamps, severities and resolution across vendors (alert_utils plus the
Oracle, Dell, Pure, Hitachi and StorageGRID collectors), and volume notes.

    cd backend && python tests/test_alert_lifecycle.py
"""

import subprocess
import sys

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import FakeCursor, fake_cursor, run_tests

from app.collectors import alert_utils as au
from app.collectors.base import CollectorResult
from app.collectors.dell import alerts as dell
from app.collectors.hitachi import alerts as hit
from app.collectors.netapp import storagegrid_alerts as sg
from app.collectors.oracle import alerts as ora
from app.collectors.pure import alerts as pure
from app.schemas.array import ArrayConfig


# ── ids ──────────────────────────────────────────────────────────────────────

def test_stable_ids_survive_a_new_process():
    here = au.stable_message_id("oracle", "4f6a-uuid")
    code = ("import sys; sys.path.insert(0, 'tests'); import collector_stubs; "
            "from app.collectors.alert_utils import stable_message_id as s; "
            "print(s('oracle', '4f6a-uuid'))")
    other = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env={"PYTHONHASHSEED": "12345", **__import__("os").environ})
    assert int(other.stdout.strip().splitlines()[-1]) == here
    assert 0 < here < 2 ** 31 - 1


def test_oracle_and_dell_ids_no_longer_use_hash():
    import re
    for mod in (ora, dell):   # a call like hash(x) — the docstrings may say "hash()"
        assert not re.search(r"\bhash\([^)]", open(mod.__file__, encoding="utf-8").read()), mod


# ── timestamps ───────────────────────────────────────────────────────────────

def test_js_date_strings_parse():
    assert au.to_iso_utc("Wed Dec 02 2026 21:30:26 GMT+0000 (UTC)") == "2026-12-02T21:30:26Z"
    assert au.to_iso_utc("Tue Nov 04 2025 23:14:14 GMT-0700 (MST)") == "2025-11-05T06:14:14Z"
    assert au.to_iso_utc(1745350207068) == "2025-04-22T19:30:07Z"          # epoch ms
    assert au.to_iso_utc("2026-12-03T12:15:06.442Z") == "2026-12-03T12:15:06Z"
    assert au.to_iso_utc("garbage") == "garbage" and au.to_iso_utc(None) == ""


def test_old_js_dated_problem_no_longer_passes_recency_gate():
    assert au.opened_recently("Tue Nov 04 2025 23:14:14 GMT+0000 (UTC)", 24) is False
    assert au.opened_recently("", 24) is True and au.opened_recently("??", 24) is True


# ── severities ───────────────────────────────────────────────────────────────

def test_one_severity_scale():
    n = au.normalize_severity
    assert [n(x) for x in ("Critical", "FATAL", "emergency", "alert", "Acute", "Serious")] == ["critical"] * 6
    assert [n(x) for x in ("major", "Minor", "error", "warning", "degraded", "Moderate")] == ["warning"] * 6
    assert [n(x) for x in ("notice", "info", "informational", "Service", "hidden", None, "?")] == ["info"] * 7


def test_dell_unity_severity_enum():
    assert [dell.unity_severity(i) for i in range(9)] == [
        "critical", "critical", "critical", "warning", "warning", "info", "info", "info", "info"]


def test_netapp_map_matches_shared_scale():
    from app.collectors.netapp import alerts as na
    for raw, sev in na._SEVERITY_MAP.items():
        assert au.normalize_severity(raw) == sev, raw


# ── vendor parsing ───────────────────────────────────────────────────────────

def test_oracle_problem_message():
    m = ora.problem_to_message({"uuid": "u-1", "description": "Slow reads", "severity": "Minor",
                                "type": "Defect", "impact": "disk",
                                "diagnosed": "Wed Dec 02 2026 21:30:26 GMT+0000 (UTC)"}, "o1")
    assert m["message_id"] == au.stable_message_id("oracle", "u-1")
    assert m["opened"] == "2026-12-02T21:30:26Z"
    assert m["opened_raw"] == "Wed Dec 02 2026 21:30:26 GMT+0000 (UTC)"
    assert m["severity"] == "warning"


def test_dell_alert_message_and_query():
    m = dell.alert_to_message({"id": "alert_76702", "severity": 4, "state": 1,
                               "timestamp": "2026-12-03T12:15:06.442Z", "message": "old software"}, "emm")
    assert m["message_id"] == au.stable_message_id("dell", "alert_76702")
    assert m["severity"] == "warning"           # was "critical"
    assert dell.ALERT_QUERY["filter"] == "state ne 2"
    assert dell.ALERT_QUERY["orderby"] == "timestamp desc"


def test_pure_v2_open_alerts_only():
    a = {"name": "108119", "state": "open", "severity": "warning", "issue": "high utilization",
         "summary": "(storage:array.capacity): high utilization", "component_type": "storage",
         "component_name": "array.capacity", "created": 1745350207068, "actual": "80.09%"}
    m = pure.v2_alert_to_message(a, "p1")
    assert m["message_id"] == 108119            # = the v1 message id
    assert m["event"] == "high utilization" and m["opened"] == "2025-04-22T19:30:07Z"
    assert pure.v2_alert_to_message({**a, "state": "closed"}, "p1") is None
    assert pure.v2_alert_to_message({**a, "name": "x"}, "p1") is None


class PureFake:
    def __init__(self, items):
        self.items, self.params = items, None

    def get_v2(self, endpoint, params=None):
        self.params = (endpoint, params)
        return self.items

    def get(self, *a, **k):
        raise AssertionError("v1 message history must not be read")


def test_pure_collect_uses_open_filter_and_fails_safe():
    c = pure.PureAlertsCollector(ArrayConfig(name="p1", vendor="pure"))
    c.client = PureFake([])
    d = c.collect()
    assert c.client.params == ("alerts", {"filter": "state='open'"})
    assert d == {"messages": [], "fetch_ok": True}
    c.client = PureFake(None)
    assert c.collect()["fetch_ok"] is False


# ── adoption: no duplicate burst when ids change ─────────────────────────────

def test_adopt_rekeys_open_row_matched_on_event_and_opened():
    cur = FakeCursor({"SELECT TOP 1 id FROM": [(42,)]})
    assert au.adopt_open_alert(cur, "USM", "o1", "oracle", 777, "Slow reads",
                               ("2026-12-02T21:30:26Z", "Wed Dec 02 2026 21:30:26 GMT+0000 (UTC)"),
                               [777, 888])
    sel, params = cur.sql("SELECT TOP 1 id FROM")[0]
    assert "resolved=0" in sel and "opened IN (?,?)" in sel and "message_id NOT IN (?,?)" in sel
    assert params == ("o1", "oracle", "Slow reads", "2026-12-02T21:30:26Z",
                      "Wed Dec 02 2026 21:30:26 GMT+0000 (UTC)", 777, 888)
    assert cur.sql("UPDATE")[0][1] == (777, 42)
    assert not au.adopt_open_alert(FakeCursor(), "USM", "o1", "oracle", 1, "e", ("x",))


def test_oracle_first_run_with_new_ids_updates_instead_of_inserting():
    def lookup(params):
        # the row is found by message_id only after it was re-keyed
        return [(42, None, "2026-12-01")] if adopted["done"] else []
    adopted = {"done": False}

    class Cur(FakeCursor):
        def execute(self, sql, *params):
            super().execute(sql, *params)
            if sql.startswith("UPDATE") and "SET message_id" in sql:
                adopted["done"] = True
            return self

    cur = Cur({"SELECT TOP 1 id FROM": [(42,)], "SELECT id, alerted": lookup})
    ora.get_db_cursor = fake_cursor(cur)
    ora.push_datadog_resolutions = lambda *a: 0
    ora.dispatch_datadog_new = lambda *a: 0
    c = ora.OracleAlertsCollector(ArrayConfig(name="o1", vendor="oracle", cred_key="k"))
    msg = ora.problem_to_message({"uuid": "u", "description": "Slow reads", "severity": "Major",
                                  "diagnosed": "Wed Dec 02 2026 21:30:26 GMT+0000 (UTC)"}, "o1")
    assert c.save({"messages": [msg], "fetch_ok": True}, CollectorResult("o1", "oracle", "alerts"))
    assert not cur.sql("INSERT INTO")                 # no duplicate row
    assert cur.sql("SET message_id")                  # old row re-keyed
    assert cur.sql("UPDATE USM.messages SET event")   # then updated as existing


# ── per-source resolution ────────────────────────────────────────────────────

def test_resolve_scope_is_applied():
    cur = FakeCursor()
    au.resolve_absent_alerts(cur, "USM", "a", "netapp", [5], scope_where=" AND component_type=?",
                             scope_params=("alarm",))
    sql, params = cur.calls[0]
    assert "resolved=0 AND component_type=?" in sql and params[1:4] == ("a", "netapp", "alarm")


def _resolves(module, collector, data):
    cur = FakeCursor()
    module.get_db_cursor = fake_cursor(cur)
    module.push_datadog_resolutions = lambda *a: 0
    collector.save(data, CollectorResult("a", "x", "alerts"))
    return cur.sql("SET resolved=1")


def test_hitachi_failed_source_keeps_its_alerts_open():
    c = hit.HitachiAlertsCollector(ArrayConfig(name="a", vendor="hitachi", cred_key="k"))
    r = _resolves(hit, c, {"messages": [], "fetch_ok": True, "ok_sources": ["DKC", "CTL2"],
                           "all_sources_ok": False})
    assert [p[3:5] for _, p in r] == [("DKC", "DKC:%"), ("CTL2", "CTL2:%")]
    r = _resolves(hit, c, {"messages": [], "fetch_ok": True, "ok_sources": ["DKC", "CTL1", "CTL2"],
                           "all_sources_ok": True})
    assert len(r) == 1 and "component_name" not in r[0][0]
    assert not _resolves(hit, c, {"messages": [], "fetch_ok": False, "ok_sources": []})


def test_storagegrid_failed_source_keeps_its_alerts_open():
    c = sg.StorageGridAlertsCollector(ArrayConfig(name="a", vendor="storagegrid", cred_key="k"))
    r = _resolves(sg, c, {"messages": [], "fetch_ok": True, "ok_sources": ["alarm"]})
    assert len(r) == 1 and r[0][1][3] == "alarm" and "component_type=?" in r[0][0]
    r = _resolves(sg, c, {"messages": [], "fetch_ok": True, "ok_sources": ["alarm", "alert"]})
    assert len(r) == 1 and "component_type" not in r[0][0]


# ── volume notes ─────────────────────────────────────────────────────────────

def test_notes_overlay_and_upsert():
    import asyncio
    from app.api.v1 import volumes as api
    cur = FakeCursor({"FROM USM.volume_notes": [("a1", "v1", "keep me")]})
    api.get_db_cursor = fake_cursor(cur)
    rows = [{"array_name": "a1", "volume_name": "v1", "notes": None},
            {"array_name": "a1", "volume_name": "v2", "notes": "stale"}]
    api._attach_notes(rows)
    assert [r["notes"] for r in rows] == ["keep me", None]

    cur = FakeCursor({"SELECT COUNT(*)": [(1,)]})
    cur.rowcount = 0
    api.get_db_cursor = fake_cursor(cur)

    class Upd(FakeCursor):
        def execute(self, sql, *params):
            super().execute(sql, *params)
            if sql.startswith("UPDATE"):
                self.rowcount = 0                   # no row yet -> INSERT
            return self
    cur = Upd({"SELECT COUNT(*)": [(1,)]})
    api.get_db_cursor = fake_cursor(cur)
    assert asyncio.run(api.update_volume_notes("a1", "v1", api.NoteUpdate(notes="hi")))["success"]
    assert cur.sql("INSERT INTO USM.volume_notes") and not cur.sql("volumes_cache SET")
    cur = Upd({"SELECT COUNT(*)": [(1,)]})
    api.get_db_cursor = fake_cursor(cur)
    asyncio.run(api.update_volume_notes("a1", "v1", api.NoteUpdate(notes="")))
    assert cur.sql("DELETE FROM USM.volume_notes")


def test_volume_notes_init_is_idempotent_sql():
    from app.db import session
    cur = FakeCursor()
    session.get_db_cursor = fake_cursor(cur)
    session.is_postgres = lambda: False
    session.init_volume_notes()
    create, copy = cur.calls[0][0], cur.calls[1][0]
    assert "IF NOT EXISTS" in create and "UNIQUE (array_name, volume_name)" in create
    assert "NOT EXISTS (SELECT 1 FROM USM.volume_notes" in copy and "GROUP BY" in copy


if __name__ == "__main__":
    run_tests(dict(globals()), "alert lifecycle / notes")
