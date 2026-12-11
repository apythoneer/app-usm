"""
Notification service — Microsoft Teams webhooks, ServiceNow (future).

The Teams alert is delivered through a Power Automate / Workflows webhook whose
flow contains its OWN Adaptive Card. That flow card binds its fields to FLAT
keys read from the trigger body via expressions like
``@{triggerBody()?['array_name']}``. Therefore this service must POST a flat
JSON object whose keys match the flow exactly — NOT an Adaptive Card envelope.

Flow-expected keys (do not rename without updating the Power Automate flow):
    array_name, severity, event, message_id, component, opened
"""

import json
import logging
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests
from typing import Optional

from app.core.config import get_settings

logger = logging.getLogger("usm.notification")
settings = get_settings()


# ---------------------------------------------------------------------------
# Teams webhook URL — read at send time (app_settings, short cache)
# ---------------------------------------------------------------------------
# The URL is saved from Settings -> Notifications into app_settings
# ('teams_webhook_url'). It used to be read once at startup, so a saved URL never
# reached the collector until it restarted. Now every send reads it through a
# 60s cache, like the Datadog paging runtime toggle. A row holding "" means
# Teams is disabled; no row falls back to the TEAMS_WEBHOOK_URL env value.
#
# The URL carries its own credential (the Power Automate `sig=` query value), so
# it is never logged or returned by the API — see mask_webhook_url().
_WEBHOOK_TTL_S = 60.0
_webhook_lock = threading.Lock()
_webhook_url: Optional[str] = None   # None = not loaded yet
_webhook_loaded_at = 0.0


def teams_webhook_url(max_age: float = _WEBHOOK_TTL_S) -> str:
    """Current Teams webhook URL ('' = disabled), cached for `max_age` seconds.

    Also keeps settings.teams_webhook_url in sync, because several collectors
    check that attribute before sending."""
    global _webhook_url, _webhook_loaded_at
    now = time.monotonic()
    with _webhook_lock:
        if _webhook_url is not None and now - _webhook_loaded_at < max_age:
            return _webhook_url
        previous = _webhook_url
    from app.api.v1.settings import _db_get_setting  # lazy: avoids an import cycle
    raw = _db_get_setting("teams_webhook_url")
    if raw is not None:
        url = raw.strip()
    elif previous is not None:
        url = previous            # no row, or the DB blipped: keep what we had
    else:
        url = (settings.teams_webhook_url or "").strip()
    with _webhook_lock:
        _webhook_url, _webhook_loaded_at = url, time.monotonic()
    settings.teams_webhook_url = url
    return url


def set_teams_webhook_url_cache(url: str) -> None:
    """Record a just-saved URL in this process (no DB read needed)."""
    global _webhook_url, _webhook_loaded_at
    url = (url or "").strip()
    with _webhook_lock:
        _webhook_url, _webhook_loaded_at = url, time.monotonic()
    settings.teams_webhook_url = url


def refresh_teams_webhook_url() -> None:
    """Scheduler job (collector): re-read the URL so collector gates see changes."""
    try:
        teams_webhook_url(max_age=0)
    except Exception as e:
        logger.warning(f"Teams webhook refresh failed ({type(e).__name__})")


def mask_webhook_url(url: str) -> str:
    """A safe hint for a webhook URL: host + last 4 characters, never the path/sig."""
    url = (url or "").strip()
    if not url:
        return ""
    try:
        host = urlsplit(url).hostname or ""
    except Exception:
        host = ""
    tail = url[-4:] if len(url) >= 16 else ""
    if host and tail:
        return f"{host}/…{tail}"
    return host or "configured"


def severity_enabled(severity: str) -> bool:
    """Return True if the given severity is configured to trigger a Teams alert."""
    enabled = {
        s.strip().lower()
        for s in (settings.teams_severities or "").split(",")
        if s.strip()
    }
    return severity.lower() in enabled


def _post(url: str, payload: dict) -> bool:
    # Never log the exception text: requests puts the full URL (with its sig=
    # credential) into HTTPError/ConnectionError messages. Status or type only.
    try:
        resp = requests.post(url, json=payload, timeout=10)
    except Exception as e:
        logger.error(f"Teams POST failed ({type(e).__name__})")
        return False
    if resp.status_code >= 400:
        logger.error(f"Teams POST failed (HTTP {resp.status_code})")
        return False
    return True


def send_teams_alert(
    array_name: str,
    vendor: str,
    severity: str,
    event: str,
    component: Optional[str] = None,
    message_id: Optional[str] = None,
    opened: Optional[str] = None,
    webhook_url: Optional[str] = None,
) -> bool:
    """Send a storage alert notification to Microsoft Teams via webhook.

    Posts a FLAT JSON body matching the Power Automate flow's trigger schema.
    The flow renders its own Adaptive Card from these keys.

    The URL is read at send time (teams_webhook_url(), 60s cache). `webhook_url`
    is kept for existing callers, which pass the startup value of
    settings.teams_webhook_url; the runtime value wins so a URL saved or cleared
    in Settings takes effect without a restart.
    """
    url = teams_webhook_url()
    if not url:
        logger.debug("Teams webhook not configured, skipping notification")
        return False

    payload = {
        "array_name": array_name,
        "vendor": vendor,
        "severity": severity.upper(),
        "event": event,
        "component": component or "N/A",
        "message_id": message_id or "N/A",
        "opened": opened or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }

    ok = _post(url, payload)
    if ok:
        logger.info(f"Teams notification sent for {array_name}: {event}")
    return ok


def send_teams_message(title: str, message: str, severity: str = "info") -> bool:
    """Send a generic Teams message (used for test cards, digests, etc.).

    Mapped onto the same flat flow schema so the flow's card renders it.
    """
    url = teams_webhook_url()
    if not url:
        return False
    payload = {
        "array_name": title,
        "vendor": "USM",
        "severity": severity.upper(),
        "event": message,
        "component": "N/A",
        "message_id": "N/A",
        "opened": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }
    return _post(url, payload)


# ---------------------------------------------------------------------------
# Datadog Event Management (replaces the legacy ServiceNow/Zabbix ticket path)
# ---------------------------------------------------------------------------
# Storage alerts are posted to Datadog's v2 event intake. Lumen's monitoring team
# ingests them and maps onto ServiceNow (title→short desc, message→description,
# host→CMDB enrichment). Deduplication + resolution both key off `aggregation_key`:
# the SAME key with status='error'/'warn' opens/updates the event, and with
# status='ok' resolves it — which is exactly how our absence-based closure clears
# an alert on the array. So a Datadog event's lifecycle mirrors USM.messages.

logger_dd = logging.getLogger("usm.notification.datadog")

# USM severity → Datadog status + numeric priority ('1' highest … '5' lowest)
_DD_STATUS = {"critical": "error", "warning": "warn", "info": "info"}
_DD_PRIORITY = {"critical": "2", "warning": "3", "info": "4"}


def datadog_severity_enabled(severity: str) -> bool:
    """True if this severity is configured to be pushed to Datadog."""
    if not settings.datadog_enabled:
        return False
    enabled = {
        s.strip().lower()
        for s in (settings.datadog_severities or "").split(",")
        if s.strip()
    }
    return (severity or "").lower() in enabled


def datadog_agg_key(vendor: str, array_name: str, message_id) -> str:
    """Deterministic Datadog aggregation key for one alert.

    Identical for the open (error/warn) and resolve (ok) posts so Datadog treats
    them as the same event. Datadog caps this at 100 chars — keep it short and
    truncate defensively.
    """
    src = settings.datadog_source or "usm"
    return f"source:{src}-{vendor}-{array_name}-{message_id}"[:100]


def _dd_ui_base() -> str:
    """Datadog UI base URL derived from the intake host (for event deep-links).
    e.g. event-management-intake.us5.datadoghq.com -> https://us5.datadoghq.com"""
    try:
        host = settings.datadog_events_url.split("/")[2]
        host = host.replace("event-management-intake.", "").replace("api.", "")
        return f"https://{host}"
    except Exception:
        return "https://app.datadoghq.com"


def validate_datadog_key() -> dict:
    """Check the configured Datadog API key against Datadog (GET /api/v1/validate).
    Sends no event. Returns {"ok": bool, "detail": str}; never includes the key."""
    api_key = _datadog_api_key()
    if not api_key:
        return {"ok": False, "detail": f"No API key: KeePass entry '{settings.datadog_cred_key}' "
                                       f"not found or empty, and DATADOG_API_KEY is not set"}
    try:
        host = settings.datadog_events_url.split("/")[2]
        host = "api." + host.replace("event-management-intake.", "").replace("api.", "")
        resp = requests.get(f"https://{host}/api/v1/validate",
                            headers={"DD-API-KEY": api_key}, timeout=10)
        if resp.status_code == 200 and (resp.json() or {}).get("valid"):
            return {"ok": True, "detail": f"API key valid ({host})"}
        return {"ok": False, "detail": f"Datadog rejected the key (HTTP {resp.status_code}, {host})"}
    except Exception as e:
        return {"ok": False, "detail": f"Datadog not reachable: {type(e).__name__}"}


def _datadog_api_key() -> str:
    """Resolve the Datadog API key: explicit env override wins, else KeePass
    (Password field of the DATADOG_CRED_KEY entry). Returns '' if unavailable."""
    if settings.datadog_api_key:
        return settings.datadog_api_key
    try:
        from app.services.keepass import get_credentials
        creds = get_credentials(settings.datadog_cred_key)
        return creds.get("password") or ""
    except Exception as e:
        logger_dd.error(f"Datadog API key unavailable from KeePass '{settings.datadog_cred_key}': {e}")
        return ""


# ── Datadog send outcome, visible in the UI ─────────────────────────────────
# Events are posted from the collector process, so a failure used to live only in
# its log. The outcome of the latest post is kept in app_settings
# ('datadog_last_ok' = time of the last accepted event, 'datadog_last_error' =
# JSON {at, detail, action}) and shown in Settings -> Datadog and on the Alerts
# page. Writes are throttled: on a change of outcome or detail, else every 10 min.
_DD_RECORD_EVERY_S = 600
_dd_recorded: dict = {"key": None, "ts": 0.0}


def _set_app_setting(key: str, value: str) -> None:
    from app.db.session import get_db_cursor
    schema = settings.db_schema
    with get_db_cursor() as cur:
        cur.execute(
            f"UPDATE {schema}.app_settings SET setting_value=?, updated_at=GETDATE() WHERE setting_key=?",
            (value, key),
        )
        if not cur.rowcount:
            cur.execute(f"INSERT INTO {schema}.app_settings (setting_key, setting_value) VALUES (?, ?)",
                        (key, value))


def record_datadog_outcome(ok: bool, detail: str = "", action: str = "") -> None:
    """Remember the latest Datadog post outcome for the UI. Never raises."""
    marker = ("ok",) if ok else ("error", detail, action)
    now = time.monotonic()
    if _dd_recorded["key"] == marker and now - _dd_recorded["ts"] < _DD_RECORD_EVERY_S:
        return
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        if ok:
            _set_app_setting("datadog_last_ok", at)
        else:
            _set_app_setting("datadog_last_error",
                             json.dumps({"at": at, "detail": detail[:300], "action": action}))
        _dd_recorded.update(key=marker, ts=now)
    except Exception as e:
        logger_dd.warning(f"could not record the Datadog send outcome (non-fatal): {e}")


def _dd_http_failure(resp) -> str:
    """A non-2xx intake response -> a readable reason, with Datadog's own message."""
    code = resp.status_code
    hint = {400: "Datadog rejected the event", 401: "API key rejected", 403: "API key not allowed",
            408: "Datadog timed out", 413: "event too large", 429: "rate limited by Datadog"}.get(
        code, "Datadog server error" if code >= 500 else "unexpected response")
    said = ""
    try:
        errs = (resp.json() or {}).get("errors")
        if errs:
            said = "; ".join(e if isinstance(e, str) else (e.get("detail") or e.get("title") or str(e))
                             for e in errs)[:200]
    except Exception:
        said = (resp.text or "").strip()[:200]
    return f"HTTP {code}: {hint}" + (f" ({said})" if said else "")


def _dd_response_body(resp):
    try:
        return resp.json()
    except Exception:
        return (resp.text or "")[:1000]


def _post_event_payload(payload: dict, action: str) -> dict:
    """POST one event to the v2 intake. Never raises, never returns the API key.

    Returns {ok, http_status, detail, id, uid, url, response}; records the outcome
    for the UI (record_datadog_outcome)."""
    out = {"ok": False, "http_status": None, "detail": "", "id": "", "uid": "", "url": "", "response": None}
    api_key = _datadog_api_key()
    if not api_key:
        out["detail"] = (f"No API key: KeePass entry '{settings.datadog_cred_key}' not found or empty, "
                         f"and DATADOG_API_KEY is not set")
        logger_dd.warning(f"Datadog {action} not sent: {out['detail']}")
        record_datadog_outcome(False, out["detail"], action)
        return out
    host = (settings.datadog_events_url.split("/") + ["", "", ""])[2]
    try:
        resp = requests.post(
            settings.datadog_events_url,
            headers={"Content-Type": "application/json", "DD-API-KEY": api_key},
            data=json.dumps(payload),
            timeout=10,
        )
    except Exception as e:
        from app.collectors.base import describe_request_error
        out["detail"] = "Datadog not reachable: " + describe_request_error(e, host)
        logger_dd.error(f"Datadog {action} failed: {out['detail']}")
        record_datadog_outcome(False, out["detail"], action)
        return out

    out["http_status"] = resp.status_code
    out["response"] = _dd_response_body(resp)
    if not 200 <= resp.status_code < 300:
        out["detail"] = _dd_http_failure(resp)
        logger_dd.error(f"Datadog {action} failed: {out['detail']}")
        record_datadog_outcome(False, out["detail"], action)
        return out

    # Capture the event's numeric id, uid and deep-link so the alert can be traced
    # back. Datadog events are append-only (no PATCH), so this is the only handle.
    try:
        j = out["response"] if isinstance(out["response"], dict) else {}
        data = j.get("data", {}) or {}
        evt = ((data.get("attributes", {}) or {}).get("attributes", {}) or {}).get("evt", {}) or {}
        out["uid"] = evt.get("uid") or ""
        out["id"] = str(evt.get("id") or "")
        out["url"] = ((j.get("links", {}) or {}).get("self")) or (
            f"{_dd_ui_base()}/event/event?uid={out['uid']}" if out["uid"] else "")
    except Exception:
        pass
    out["ok"] = True
    out["detail"] = f"Accepted by Datadog (HTTP {resp.status_code})"
    record_datadog_outcome(True)
    return out


def _event_payload(title: str, message: str, host: str, agg_key: str, tags: list,
                   status: str, priority: str) -> dict:
    return {
        "data": {
            "type": "event",
            "attributes": {
                "category": "alert",
                "title": title[:500],
                "message": message,
                "host": host,
                "aggregation_key": agg_key[:100],
                "tags": tags,
                "attributes": {"status": status, "priority": priority},
            }
        }
    }


def post_datadog_event(
    title: str,
    message: str,
    host: str,
    agg_key: str,
    tags: list,
    status: str,
    priority: str,
) -> Optional[dict]:
    """POST a single custom event to Datadog's v2 event-management intake.

    status: 'error' | 'warn' | 'ok' (use 'ok' to resolve). Returns a dict
    {id, uid, url} on 2xx (fields may be '' if unparseable), None on failure.
    """
    if not settings.datadog_enabled:
        return None
    action = "recovery" if status == "ok" else "page"
    r = _post_event_payload(_event_payload(title, message, host, agg_key, tags, status, priority),
                            f"{action} for {host}")
    return {"id": r["id"], "uid": r["uid"], "url": r["url"]} if r["ok"] else None


def send_datadog_test_event() -> dict:
    """Post one clearly labelled test event (Settings -> Datadog -> Send test event).

    It is sent with status 'ok' (Datadog's recovery status) under its own
    aggregation key and host, so it cannot open or join a work item, and is tagged
    test:true. Returns what Datadog answered: {ok, sent, http_status, detail,
    event_id, event_url, sent_at, title, tags, response}."""
    now = datetime.now(timezone.utc)
    src = settings.datadog_source or "usm"
    title = "[TEST] ORBITS test event - no action needed"
    tags = [f"source:{src}", f"env:{settings.datadog_env}", "test:true"]
    base = {"ok": False, "sent": False, "http_status": None, "event_id": "", "event_url": "",
            "sent_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "title": title, "tags": tags, "response": None}
    if not settings.datadog_enabled:
        return {**base, "detail": "Not sent: Datadog is off in this environment (DATADOG_ENABLED=false)."}
    message = (
        "This is a **test event** sent from ORBITS (Settings -> Datadog -> Send test event) "
        "to check the connection to Datadog.\n\n"
        "It has status OK, so it does not open a work item or a ServiceNow incident. "
        "No action is needed."
    )
    r = _post_event_payload(
        _event_payload(title, message, "orbits-test", f"source:{src}-test-{now:%Y%m%d%H%M%S}",
                       tags, "ok", "5"),
        "test event")
    return {**base, "ok": r["ok"], "sent": r["http_status"] is not None, "http_status": r["http_status"],
            "detail": r["detail"], "event_id": r["id"], "event_url": r["url"], "response": r["response"]}


def _dd_component(alert: dict) -> str:
    ct = (alert.get("component_type") or "").strip()
    cn = (alert.get("component_name") or "").strip()
    return f"{ct}: {cn}".strip(": ").strip() or "N/A"


def _dd_tags(vendor: str, array_name: str, severity: str, alert: dict) -> list:
    """Tags of an alert's Datadog event. The open and the recovery ('ok') event of
    one alert must carry the same tags (and host and aggregation_key): Datadog
    matches the recovery to the open alert that way."""
    tags = [
        f"source:{settings.datadog_source or 'usm'}",
        f"vendor:{vendor}",
        f"array:{array_name}",
        f"env:{settings.datadog_env}",
    ]
    if severity:
        tags.append(f"severity:{severity.lower()}")
    location = (alert.get("paging_location") or "").strip()
    if location:
        tags.append(f"location:{location}")
    ct = (alert.get("component_type") or "").strip()
    if ct:
        tags.append(f"component:{ct}")
    return tags


def send_datadog_alert(alert: dict, check_severity: bool = True) -> Optional[dict]:
    """Open/update a Datadog event for a new critical/warning storage alert.

    `alert` is the collector's message dict (array_name, vendor, severity, event,
    component_type, component_name, message_id, opened). No-op unless the severity
    is enabled for Datadog (check_severity=False when the caller already applied
    the paging scope). Returns {id, uid, url} on success, else None.
    """
    severity = (alert.get("severity") or "").lower()
    if not settings.datadog_enabled:
        return None
    if check_severity and not datadog_severity_enabled(severity):
        return None
    vendor = alert.get("vendor") or ""
    array_name = alert.get("array_name") or ""
    message_id = alert.get("message_id")
    event = (alert.get("event") or "").strip() or "Storage alert"
    component = _dd_component(alert)

    title = f"{array_name}: {event}"[:200]
    message = (
        f"**Storage alert — {vendor.upper()}**\n\n"
        f"- **Array:** {array_name}\n"
        f"- **Severity:** {severity.upper()}\n"
        f"- **Component:** {component}\n"
        f"- **Event:** {event}\n"
        f"- **Opened:** {alert.get('opened') or 'N/A'}\n"
        f"- **Alert ID:** {message_id}"
    )
    if alert.get("expected") or alert.get("actual"):
        message += f"\n- **Expected:** {alert.get('expected') or 'N/A'}\n- **Actual:** {alert.get('actual') or 'N/A'}"

    ok = post_datadog_event(
        title=title,
        message=message,
        host=array_name,
        agg_key=datadog_agg_key(vendor, array_name, message_id),
        tags=_dd_tags(vendor, array_name, severity, alert),
        status=_DD_STATUS.get(severity, "info"),
        priority=_DD_PRIORITY.get(severity, "4"),
    )
    if ok:
        logger_dd.info(f"Datadog event opened for {array_name}: {event[:60]}")
    return ok


def resolve_datadog_alert(vendor: str, array_name: str, message_id, event: str = "",
                          severity: str = "", component_type: str = "", location: str = "") -> bool:
    """Resolve (status='ok') a previously-opened Datadog event: same aggregation
    key, host and tags as the open event, so Datadog clears that work item.
    Called when USM's absence-based closure clears the alert."""
    if not settings.datadog_enabled:
        return False
    title = f"{array_name}: {event or 'alert'} — RESOLVED"[:200]
    message = (
        f"Storage alert resolved on **{array_name}** ({vendor.upper()}).\n\n"
        f"- **Alert ID:** {message_id}\n- **Event:** {event or 'N/A'}"
    )
    ok = post_datadog_event(
        title=title,
        message=message,
        host=array_name,
        agg_key=datadog_agg_key(vendor, array_name, message_id),
        tags=_dd_tags(vendor, array_name, severity,
                      {"component_type": component_type, "paging_location": location}),
        status="ok",
        priority="5",
    )
    if ok:
        logger_dd.info(f"Datadog event resolved for {array_name} (id {message_id})")
    return ok

