"""
Datadog test event (Settings -> Datadog -> Send test event) and the send outcome
the UI shows: what Datadog answered, why a post failed, and the last-ok / last-error
record kept in app_settings for the collector's posts.

    cd backend && python tests/test_datadog_test_event.py
"""

import asyncio
import json

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import FakeCursor, fake_cursor, run_tests

import requests

from app.core.config import get_settings
from app.services import notification as nt
import app.db.session as session

KEY = "dd-test-key-0123456789"


class Resp:
    def __init__(self, status, body=None, text=""):
        self.status_code, self._body, self.text = status, body, text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def _run(fn, post, enabled=True):
    """Run fn with a fake requests.post, a fixed API key and a recording DB cursor."""
    st = get_settings()
    cur = FakeCursor()
    posts = []

    def fake_post(url, headers=None, data=None, timeout=None):
        posts.append({"url": url, "headers": headers, "payload": json.loads(data)})
        if isinstance(post, Exception):
            raise post
        return post

    orig = (nt.requests.post, st.datadog_enabled, st.datadog_api_key, session.get_db_cursor)
    nt.requests.post, st.datadog_enabled, st.datadog_api_key = fake_post, enabled, KEY
    session.get_db_cursor = fake_cursor(cur)
    nt._dd_recorded.update(key=None, ts=0.0)
    try:
        return fn(), posts, cur
    finally:
        nt.requests.post, st.datadog_enabled, st.datadog_api_key, session.get_db_cursor = orig
        nt._dd_recorded.update(key=None, ts=0.0)


def _writes(cur, key):
    return [p for sql, p in cur.calls if sql.startswith("UPDATE") and key in p]


ACCEPTED = Resp(202, {"data": {"attributes": {"attributes": {"evt": {"id": 42, "uid": "AbC"}}}},
                      "links": {"self": "https://us5.datadoghq.com/event/event?uid=AbC"}})


def test_test_event_not_sent_when_datadog_is_off():
    r, posts, _ = _run(nt.send_datadog_test_event, ACCEPTED, enabled=False)
    assert posts == [] and r["ok"] is False and r["sent"] is False
    assert "DATADOG_ENABLED=false" in r["detail"]


def test_test_event_is_labelled_and_cannot_page():
    r, posts, cur = _run(nt.send_datadog_test_event, ACCEPTED)
    assert r["ok"] and r["sent"] and r["http_status"] == 202
    assert r["event_id"] == "42" and r["event_url"].endswith("uid=AbC")
    attrs = posts[0]["payload"]["data"]["attributes"]
    assert attrs["title"].startswith("[TEST]") and "test:true" in attrs["tags"]
    # status ok + its own host and key: cannot open or join a work item
    assert attrs["attributes"]["status"] == "ok" and attrs["host"] == "orbits-test"
    assert "-test-" in attrs["aggregation_key"]
    assert _writes(cur, "datadog_last_ok")


def test_rejected_post_explains_and_is_recorded():
    resp = Resp(403, {"errors": ["Forbidden"]})
    r, _, cur = _run(nt.send_datadog_test_event, resp)
    assert r["ok"] is False and r["sent"] and r["http_status"] == 403
    assert r["detail"] == "HTTP 403: API key not allowed (Forbidden)"
    assert r["response"] == {"errors": ["Forbidden"]}
    rec = json.loads(_writes(cur, "datadog_last_error")[0][0])
    assert rec["detail"] == r["detail"] and rec["action"] == "test event" and rec["at"]
    assert KEY not in json.dumps(r) and KEY not in json.dumps(cur.calls)


def test_unreachable_datadog_says_so():
    r, _, _ = _run(nt.send_datadog_test_event, requests.exceptions.ConnectTimeout("boom"))
    assert r["ok"] is False and r["sent"] is False and r["http_status"] is None
    assert r["detail"].startswith("Datadog not reachable: connect timeout")


def test_collector_post_failure_recorded_once_per_outcome():
    def twice():
        a = nt.post_datadog_event("t", "m", "arr1", "k", [], "error", "2")
        b = nt.post_datadog_event("t", "m", "arr1", "k", [], "error", "2")
        return a, b
    (a, b), posts, cur = _run(twice, Resp(500, None, "upstream"))
    assert a is None and b is None and len(posts) == 2
    errs = _writes(cur, "datadog_last_error")
    assert len(errs) == 1     # same failure again within 10 min: not re-written
    rec = json.loads(errs[0][0])
    assert rec["detail"] == "HTTP 500: Datadog server error (upstream)" and rec["action"] == "page for arr1"


def test_collector_post_success_keeps_old_return_shape():
    r, _, cur = _run(lambda: nt.post_datadog_event("t", "m", "arr1", "k", [], "ok", "5"), ACCEPTED)
    assert r == {"id": "42", "uid": "AbC", "url": "https://us5.datadoghq.com/event/event?uid=AbC"}
    assert _writes(cur, "datadog_last_ok")


def test_paging_status_returns_last_outcome():
    from app.api.v1 import settings as api
    stored = {"datadog_last_ok": "2026-12-10T20:00:00Z",
              "datadog_last_error": json.dumps({"at": "2026-12-10T21:00:00Z",
                                                "detail": "HTTP 429: rate limited by Datadog",
                                                "action": "page for arr1"})}
    orig = api._db_get_setting
    api._db_get_setting = lambda k: stored.get(k)
    try:
        d = asyncio.run(api.get_datadog_paging())
    finally:
        api._db_get_setting = orig
    assert d["last_ok_at"] == "2026-12-10T20:00:00Z"
    assert d["last_error"]["detail"].startswith("HTTP 429") and d["last_error"]["action"] == "page for arr1"


if __name__ == "__main__":
    run_tests(dict(globals()), "datadog test event")
