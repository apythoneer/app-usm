"""
Shared alert-lifecycle helpers used by every vendor alert collector.

Centralizes two things that were previously missing or copy-pasted:

- resolve_absent_alerts(): absence-based closure. Vendor alert APIs (Pure, HPE,
  Hitachi, Dell, Oracle) return the array's CURRENT open/active alert set; when
  an alert clears it simply drops off. None of the collectors marked those rows
  resolved, so cleared alerts showed as active forever and USM.messages grew
  unbounded. This marks any of a vendor's open rows that are no longer in the
  current set as resolved.

- opened_recently(): a recency gate for notifications, so ingesting a backlog of
  long-open alerts (e.g. after the Pure open=true fetch fix) records/shows them
  but does not re-page. Genuinely new alerts open within a poll cycle, well
  inside the window.

NetApp is intentionally NOT a caller: its EMS events are point-in-time log
entries (no open/closed lifecycle), so it uses age-based resolution instead.
"""

import hashlib
import logging
import re
from datetime import datetime, timezone
from typing import List, Optional

logger = logging.getLogger("usm.alerts.lifecycle")


def parse_alert_time(value) -> Optional[datetime]:
    """Parse the timestamps vendors put in `opened`: ISO 8601 (with or without Z /
    offset; naive = UTC), epoch seconds or milliseconds (Pure REST 2), and the
    JavaScript Date.toString() form the Oracle ZFSSA API returns
    ("Wed Dec 02 2026 21:30:26 GMT+0000 (UTC)"). None if unparseable."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        secs = value / 1000.0 if value > 1e11 else float(value)
        return datetime.fromtimestamp(secs, tz=timezone.utc)
    else:
        text = str(value).strip()
        dt = None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            m = _JS_DATE.match(text)
            if m:
                try:
                    dt = datetime.strptime(f"{m.group(1)} {m.group(2) or '+0000'}",
                                           "%a %b %d %Y %H:%M:%S %z")
                except ValueError:
                    dt = None
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# "Wed Dec 02 2026 21:30:26 GMT+0000 (UTC)" — the trailing zone name is optional.
_JS_DATE = re.compile(r"^([A-Z][a-z]{2} [A-Z][a-z]{2} \d{1,2} \d{4} \d{2}:\d{2}:\d{2})"
                      r"(?: GMT([+-]\d{4}))?")


def to_iso_utc(value) -> str:
    """Normalise a vendor timestamp to ISO 8601 UTC ("2026-12-02T21:30:26Z").
    Unparseable values are returned unchanged (as text) rather than dropped."""
    dt = parse_alert_time(value)
    if dt is None:
        return "" if value is None else str(value)
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def opened_recently(opened: Optional[str], max_age_hours: int) -> bool:
    """True if `opened` is within max_age_hours of now. Unknown/unparseable
    timestamps default to True (notify rather than silently drop)."""
    dt = parse_alert_time(opened)
    if dt is None:
        return True
    age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    return age_hours <= max_age_hours


# ---------------------------------------------------------------------------
# One severity scale for every vendor
# ---------------------------------------------------------------------------
# Each vendor's native levels -> USM's critical / warning / info. Before 2026-12 every
# collector had its own map and they disagreed (NetApp "warning" -> info, HPE minor ->
# warning but Oracle/StorageGRID minor -> info, Dell's numeric map assumed the wrong
# enum so a Unity WARNING became critical). The rule now:
#   critical  the array says it is critical/fatal/emergency (X.733 critical; syslog
#             emergency/alert/critical; Hitachi Acute/Serious)
#   warning   any other fault: major, minor, error, warning, degraded, moderate
#   info      notices and informational events
# Configurable overrides (apply_severity_overrides) still run after this.
CANONICAL_SEVERITY = {
    "emergency": "critical", "alert": "critical", "critical": "critical",
    "fatal": "critical", "acute": "critical", "serious": "critical",
    "major": "warning", "minor": "warning", "error": "warning", "warning": "warning",
    "degraded": "warning", "moderate": "warning",
    "notice": "info", "info": "info", "informational": "info", "information": "info",
    "service": "info", "debug": "info", "ok": "info", "hidden": "info", "unknown": "info",
}


def normalize_severity(raw, default: str = "info") -> str:
    """Vendor severity name (any case) -> critical / warning / info."""
    return CANONICAL_SEVERITY.get(str(raw or "").strip().lower(), default)


# ---------------------------------------------------------------------------
# Stable alert ids
# ---------------------------------------------------------------------------
def stable_message_id(*parts) -> int:
    """Deterministic INT message_id (1..2^31-2) from an alert's identity.

    Python's hash() is salted per process (PYTHONHASHSEED), so ids built with it
    changed on every pod restart: every open alert was inserted again under a new
    id, the old row resolved, and Teams re-notified. md5 is stable across processes
    and hosts; the modulo keeps it inside the INT column. Same construction as the
    Hitachi and StorageGRID collectors already use."""
    key = ":".join(str(p) for p in parts)
    return int(hashlib.md5(key.encode("utf-8")).hexdigest()[:8], 16) % 2147483647


def adopt_open_alert(cursor, schema: str, array_name: str, vendor: str, message_id: int,
                     event: str, opened_values, current_ids=()) -> bool:
    """Move an existing OPEN row for the same alert onto `message_id`.

    For the first run after an alert's id scheme changes: the row stored under the
    old id is matched on array + vendor + event + opened (any of `opened_values`, so
    a re-formatted timestamp still matches) and re-keyed, keeping its notification
    and Datadog state, instead of a duplicate insert + re-notification. Rows already
    keyed to one of this cycle's ids (`current_ids`) are never taken, so two alerts
    with the same text and time can't steal each other's row. Returns True when a
    row was adopted (the caller then treats the alert as existing)."""
    opened = [o for o in dict.fromkeys(opened_values or []) if o not in (None, "")]
    if not opened or not event:
        return False
    taken = sorted({int(i) for i in current_ids if i is not None} | {int(message_id)})
    cursor.execute(
        f"SELECT TOP 1 id FROM {schema}.messages WITH (NOLOCK) "
        f"WHERE array_name=? AND vendor=? AND resolved=0 AND event=? "
        f"AND opened IN ({','.join('?' * len(opened))}) "
        f"AND message_id NOT IN ({','.join('?' * len(taken))}) "
        f"ORDER BY id DESC",
        (array_name, vendor, event[:500], *opened, *taken),
    )
    row = cursor.fetchone()
    if not row:
        return False
    cursor.execute(f"UPDATE {schema}.messages SET message_id=? WHERE id=?", (message_id, row[0]))
    logger.info(f"[{array_name}] {vendor} alert re-keyed to stable id {message_id} (row {row[0]})")
    return True


# ---------------------------------------------------------------------------
# Custom severity overrides
# ---------------------------------------------------------------------------
# Vendors report a severity, but it isn't always how the team wants to treat the
# event (e.g. Pure reports a controller reboot as "warning"; we want "critical").
# Rules are stored as a JSON list in app_settings['alert_severity_overrides'] and
# applied to each alert message BEFORE save/notify, so both the stored severity and
# any Datadog/Teams paging reflect the override. Rule shape:
#   {"vendor": "pure"|"", "field": "event"|"component_type"|"component_name"|"any",
#    "op": "contains"|"equals"|"startswith"|"regex", "value": "reboot",
#    "severity": "critical"|"warning"|"info", "enabled": true, "note": "..."}
_override_cache: dict = {"rules": None, "ts": 0.0}


def _load_severity_overrides(schema: str) -> list:
    """Load override rules from app_settings (JSON), cached 60s."""
    import time
    now = time.monotonic()
    if _override_cache["rules"] is not None and (now - _override_cache["ts"]) < 60:
        return _override_cache["rules"]
    import json
    from app.db.session import get_db_cursor
    rules: list = []
    try:
        with get_db_cursor() as cur:
            cur.execute(
                f"SELECT setting_value FROM {schema}.app_settings WITH (NOLOCK) "
                f"WHERE setting_key='alert_severity_overrides'"
            )
            row = cur.fetchone()
        if row and row[0]:
            parsed = json.loads(row[0])
            if isinstance(parsed, list):
                rules = parsed
        _override_cache.update(rules=rules, ts=now)
    except Exception as e:
        logger.warning(f"severity-override load failed (non-fatal): {e}")
        return _override_cache["rules"] or []
    return rules


def _rule_matches(rule: dict, msg: dict) -> bool:
    val = (rule.get("value") or "").lower()
    if not val:
        return False
    field = (rule.get("field") or "event").lower()
    if field == "any":
        hay = " ".join(str(msg.get(k) or "") for k in
                       ("event", "component_type", "component_name", "actual")).lower()
    else:
        hay = str(msg.get(field) or "").lower()
    op = (rule.get("op") or "contains").lower()
    if op == "equals":
        return hay == val
    if op == "startswith":
        return hay.startswith(val)
    if op == "regex":
        import re
        try:
            return re.search(val, hay) is not None
        except re.error:
            return False
    return val in hay  # default: contains


def apply_severity_overrides(messages: list, schema: Optional[str] = None) -> int:
    """Rewrite msg['severity'] for any message matching a configured rule. First
    matching (enabled) rule wins. Returns the number of messages changed. Non-fatal."""
    if not messages:
        return 0
    if schema is None:
        from app.core.config import get_settings
        schema = get_settings().db_schema
    rules = _load_severity_overrides(schema)
    if not rules:
        return 0
    changed = 0
    for msg in messages:
        for rule in rules:
            if not rule.get("enabled", True):
                continue
            rv = (rule.get("vendor") or "").lower()
            if rv and rv != (msg.get("vendor") or "").lower():
                continue
            if _rule_matches(rule, msg):
                new_sev = (rule.get("severity") or "").lower()
                if new_sev and new_sev != (msg.get("severity") or "").lower():
                    msg["severity"] = new_sev
                    changed += 1
                break  # first matching rule wins for this message
    return changed


def resolve_absent_alerts(cursor, schema: str, array_name: str, vendor: str,
                          current_ids: List, scope_where: str = "",
                          scope_params: tuple = ()) -> int:
    """Mark <vendor> alerts for <array_name> resolved when they are no longer in
    the array's current open set (current_ids). Returns the number resolved.

    scope_where / scope_params narrow it to the rows one alert SOURCE produced
    (e.g. " AND component_type=?", ("alarm",)) for collectors that read several
    sources: when one source fails, only the sources that answered may resolve
    their own rows. Resolving everything absent after a partial fetch closed the
    failed source's alerts, which reopened (and re-paged) next cycle.

    CALLER CONTRACT: only call this when the alert fetch SUCCEEDED (for that
    scope). Calling it after a failed/empty fetch would resolve every open alert.
    """
    now = datetime.now().isoformat()
    closed_expr = "CASE WHEN closed IS NULL OR closed='' THEN ? ELSE closed END"
    ids = [i for i in current_ids if i is not None]
    if ids:
        placeholders = ",".join("?" * len(ids))
        cursor.execute(
            f"""UPDATE {schema}.messages
                SET resolved=1, closed={closed_expr}
                WHERE array_name=? AND vendor=? AND resolved=0{scope_where}
                  AND message_id NOT IN ({placeholders})""",
            (now, array_name, vendor, *scope_params, *ids),
        )
    else:
        # Array reports zero open alerts -> resolve all our open rows for it.
        cursor.execute(
            f"""UPDATE {schema}.messages
                SET resolved=1, closed={closed_expr}
                WHERE array_name=? AND vendor=? AND resolved=0{scope_where}""",
            (now, array_name, vendor, *scope_params),
        )
    n = cursor.rowcount or 0
    if n > 0:
        logger.info(f"[{array_name}] resolved {n} {vendor} alerts no longer open on the array")
    return n


# Cache of array_name -> group_label so the Datadog group gate doesn't hit the DB
# on every notification. Groups change rarely; refresh every 5 minutes.
_group_cache: dict = {}
_group_cache_ts: float = 0.0


def _array_groups(schema: str) -> dict:
    """array_name -> group_label (lowercased), cached for 5 min."""
    global _group_cache, _group_cache_ts
    import time
    now = time.monotonic()
    if _group_cache and (now - _group_cache_ts) < 300:
        return _group_cache
    from app.db.session import get_db_cursor
    m: dict = {}
    try:
        with get_db_cursor() as cur:
            cur.execute(f"SELECT array_name, group_label FROM {schema}.managed_arrays WITH (NOLOCK)")
            for name, grp in cur.fetchall():
                m[name] = (grp or "").lower()
        _group_cache = m
        _group_cache_ts = now
    except Exception as e:
        logger.warning(f"array-group lookup for Datadog gate failed (non-fatal): {e}")
        return _group_cache or {}
    return m


def _datadog_group_allowed(schema: str, array_name: str, allowed_prefixes: list) -> bool:
    """True if this array's group_label starts with one of the allowed prefixes.
    Empty allow-list means all groups are allowed."""
    if not allowed_prefixes:
        return True
    grp = _array_groups(schema).get(array_name, "")
    return any(grp.startswith(p) for p in allowed_prefixes)


def paging_location(group_label: Optional[str]) -> str:
    """Paging location of an array: its data centre, or its cloud provider.

    group_label is a DC code ("ODC", "ddc") or "Cloud-<CSP>-<region>"
    ("Cloud-AZU-EUS2"). Paging is chosen per DC and per CSP, not per region:
        "ODC" -> "ODC",  "Cloud-AWS-EUS2-2a" -> "Cloud-AWS",  "" -> "Unassigned"
    """
    g = (group_label or "").strip()
    if not g:
        return "Unassigned"
    parts = g.split("-")
    if parts[0].lower() == "cloud":
        return f"Cloud-{parts[1].upper()}" if len(parts) > 1 and parts[1] else "Cloud"
    return g.upper()


# Datadog paging scope, edited in Settings -> Datadog and stored in app_settings
# 'datadog_paging_scope' as JSON:
#   {"targets":    ["pure|Cloud-AZU", "netapp|ODC", ...],   # vendor|location pairs that page
#    "severities": ["critical", "warning"],                  # severities that page
#    "mute":       [{"vendor": "", "field": "event", "op": "contains",
#                    "value": "phone home", "enabled": true, "note": ""}]}  # never page these
# No saved scope = the legacy env allow-lists (DATADOG_NOTIFY_GROUPS / _VENDORS /
# DATADOG_SEVERITIES) when any is set, else nothing pages: paging is opt-in.
_scope_cache: dict = {"scope": None, "ts": 0.0}
PAGEABLE_SEVERITIES = ("critical", "warning")


def _load_paging_scope(schema: str) -> Optional[dict]:
    """The saved paging scope (dict) or None if never saved. Cached 30s."""
    import json
    import time
    now = time.monotonic()
    if _scope_cache["ts"] and (now - _scope_cache["ts"]) < 30:
        return _scope_cache["scope"]
    from app.db.session import get_db_cursor
    scope = None
    try:
        with get_db_cursor() as cur:
            cur.execute(
                f"SELECT setting_value FROM {schema}.app_settings WITH (NOLOCK) "
                f"WHERE setting_key='datadog_paging_scope'"
            )
            row = cur.fetchone()
        if row and row[0]:
            parsed = json.loads(row[0])
            if isinstance(parsed, dict):
                scope = parsed
        _scope_cache.update(scope=scope, ts=now)
    except Exception as e:
        logger.warning(f"datadog paging scope read failed (non-fatal): {e}")
        return _scope_cache["scope"]
    return scope


def paging_decision(scope: Optional[dict], alert: dict, location: str, group: str = "") -> tuple:
    """(pages: bool, reason: str) for one alert under a paging scope.

    scope None -> legacy env allow-lists; with none of them set nothing pages."""
    vendor = (alert.get("vendor") or "").lower()
    severity = (alert.get("severity") or "").lower()
    if scope is None:
        from app.core.config import get_settings
        s = get_settings()
        groups = [g.strip().lower() for g in (s.datadog_notify_groups or "").split(",") if g.strip()]
        vendors = [v.strip().lower() for v in (s.datadog_notify_vendors or "").split(",") if v.strip()]
        if not groups and not vendors:
            return False, "no paging scope saved"
        if groups and not any((group or "").lower().startswith(g) for g in groups):
            return False, "group not in DATADOG_NOTIFY_GROUPS"
        if vendors and vendor not in vendors:
            return False, "vendor not in DATADOG_NOTIFY_VENDORS"
        sevs = {x.strip().lower() for x in (s.datadog_severities or "").split(",") if x.strip()}
        if severity not in sevs:
            return False, f"severity {severity or '?'} not paged"
        return True, "env allow-list"
    targets = {str(t).lower() for t in (scope.get("targets") or [])}
    if f"{vendor}|{location.lower()}" not in targets:
        return False, f"{vendor} at {location} not paged"
    sevs = {str(x).lower() for x in (scope.get("severities") or [])}
    if severity not in sevs:
        return False, f"severity {severity or '?'} not paged"
    for rule in scope.get("mute") or []:
        if not rule.get("enabled", True):
            continue
        rv = (rule.get("vendor") or "").lower()
        if rv and rv != vendor:
            continue
        if _rule_matches(rule, alert):
            return False, f"muted: {rule.get('note') or rule.get('value')}"
    return True, "in scope"


# Runtime paging toggle + high-water mark, read from the app_settings table so a
# UI toggle takes effect in the collector process (a SEPARATE container) without a
# redeploy. Cached briefly so the gate doesn't hit the DB on every alert.
_paging_cache: dict = {"enabled": None, "since": None, "ts": 0.0}


def _paging_runtime(schema: str):
    """Return (enabled: bool, since_iso: Optional[str]) from app_settings, cached 30s.
    Defaults to enabled + no high-water when the settings are absent (preserves
    prior behavior until someone toggles the switch)."""
    import time
    now = time.monotonic()
    if _paging_cache["ts"] and (now - _paging_cache["ts"]) < 30:
        return _paging_cache["enabled"], _paging_cache["since"]
    from app.db.session import get_db_cursor
    enabled, since = True, None
    try:
        with get_db_cursor() as cur:
            cur.execute(
                f"SELECT setting_key, setting_value FROM {schema}.app_settings WITH (NOLOCK) "
                f"WHERE setting_key IN ('datadog_paging_enabled','datadog_paging_since')"
            )
            d = {k: v for k, v in cur.fetchall()}
        if "datadog_paging_enabled" in d:
            enabled = str(d["datadog_paging_enabled"]).strip().lower() in ("1", "true", "yes", "on")
        since = d.get("datadog_paging_since")
        _paging_cache.update(enabled=enabled, since=since, ts=now)
    except Exception as e:
        logger.warning(f"datadog paging runtime read failed (non-fatal): {e}")
        if _paging_cache["enabled"] is not None:
            return _paging_cache["enabled"], _paging_cache["since"]
    return enabled, since


def _opened_after(opened, since_iso) -> bool:
    """True if the alert's opened time is at/after the paging high-water mark.
    No high-water set, or unparseable timestamps → True (don't silently drop)."""
    if not since_iso or not opened:
        return True
    try:
        from datetime import datetime, timezone
        o = datetime.fromisoformat(str(opened).replace("Z", "+00:00"))
        s = datetime.fromisoformat(str(since_iso).replace("Z", "+00:00"))
        if o.tzinfo is None:
            o = o.replace(tzinfo=timezone.utc)
        if s.tzinfo is None:
            s = s.replace(tzinfo=timezone.utc)
        return o >= s
    except Exception:
        return True


def dispatch_datadog_new(schema: str, vendor: str, alerts: List[dict]) -> int:
    """Open a Datadog event for each new critical/warning alert and stamp
    datadog_notified so the resolver can later close it and it isn't re-opened.

    `alerts` is the collector's list of new message dicts. send_datadog_alert()
    self-filters on severity + datadog_enabled, so passing the full new-alert list
    is safe (info-level and disabled → no-op). Non-fatal per alert.

    Datadog paging is gated by, in order:
      1. env DATADOG_ENABLED (hard master — integration configured at all),
      2. the runtime on/off switch (app_settings 'datadog_paging_enabled', toggled
         from the UI without a redeploy),
      3. the paging scope (app_settings 'datadog_paging_scope', Settings -> Datadog):
         which vendor x location (DC or CSP) pairs page, which severities, and
         "never page" mute rules. See paging_decision(),
      4. the high-water mark (app_settings 'datadog_paging_since') — only alerts
         opened at/after the switch was turned on page, so enabling never backfills,
      5. per-alert idempotency (skip if it already carries a Datadog event) — so a
         restart never re-pages.
    All of this is Datadog-ONLY; Teams notifications happen separately in the
    collector and are unaffected.
    """
    from app.core.config import get_settings
    settings = get_settings()
    if not settings.datadog_enabled or not alerts:
        return 0
    enabled, since = _paging_runtime(schema)
    if not enabled:
        return 0
    from app.services.notification import send_datadog_alert
    from app.db.session import get_db_cursor

    scope = _load_paging_scope(schema)
    groups = _array_groups(schema)

    n = 0
    for alert in alerts:
        alert.setdefault("vendor", vendor)
        arr = alert.get("array_name")
        mid = alert.get("message_id")
        group = groups.get(arr, "")
        location = paging_location(group)
        pages, why = paging_decision(scope, alert, location, group)
        if not pages:
            logger.debug(f"[{arr}] not paged to Datadog: {why}")
            continue
        alert["paging_location"] = location
        # High-water — only page alerts opened at/after the switch was turned on.
        if not _opened_after(alert.get("opened"), since):
            continue
        # Idempotency — never re-page an alert that already has a Datadog event
        # (covers restarts and the Teams-disabled case).
        try:
            with get_db_cursor() as cur:
                cur.execute(
                    f"SELECT datadog_notified, datadog_resolved FROM {schema}.messages WITH (NOLOCK) "
                    f"WHERE array_name=? AND message_id=?", (arr, mid),
                )
                row = cur.fetchone()
            # Skip while its Datadog event is still open; once the recovery was sent,
            # a re-opened alert pages again (as before datadog_resolved existed).
            if row and row[0] and not (len(row) > 1 and row[1]):
                continue
        except Exception:
            pass
        try:
            # Severity was already checked against the scope above.
            res = send_datadog_alert(alert, check_severity=False)
            if res:
                event_id = (res.get("id") or res.get("uid") or "")[:120]
                event_url = (res.get("url") or "")[:300]
                with get_db_cursor() as cur:
                    cur.execute(
                        f"UPDATE {schema}.messages SET datadog_notified=GETDATE(), "
                        f"datadog_resolved=NULL, datadog_event_id=?, datadog_event_url=? "
                        f"WHERE array_name=? AND message_id=?",
                        (event_id, event_url, arr, mid),
                    )
                n += 1
        except Exception as e:
            logger.warning(f"[{arr}] datadog open failed (non-fatal): {e}")
    return n


def push_datadog_resolutions(schema: str, array_name: str, vendor: str) -> int:
    """Send a Datadog 'ok' (resolve) event for every alert of <array_name>/<vendor>
    that USM has marked resolved but still carries an open Datadog event
    (datadog_notified set, datadog_resolved NULL). On a successful resolve post, stamp
    datadog_resolved so it is never pushed again; datadog_notified (the send time) is
    kept for the Alerts page. Returns the number resolved in Datadog.

    Call this AFTER resolution has been committed (its own short cursors, so a slow
    Datadog POST never holds the collector's transaction open). No-op unless Datadog
    is enabled. Non-fatal — a failed post leaves datadog_resolved NULL to retry next cycle.
    """
    from app.core.config import get_settings
    if not get_settings().datadog_enabled:
        return 0
    from app.services.notification import resolve_datadog_alert
    from app.db.session import get_db_cursor

    try:
        with get_db_cursor() as cur:
            cur.execute(
                f"""SELECT message_id, event, severity, component_type FROM {schema}.messages WITH (NOLOCK)
                    WHERE array_name=? AND vendor=? AND resolved=1
                      AND datadog_notified IS NOT NULL AND datadog_resolved IS NULL""",
                (array_name, vendor),
            )
            pending = cur.fetchall()
    except Exception as e:
        logger.warning(f"[{array_name}] datadog-resolve query failed (non-fatal): {e}")
        return 0

    # The recovery carries the same aggregation_key, host AND tags as the alert it
    # clears (Datadog matches them up that way), so rebuild the open event's tags.
    location = paging_location(_array_groups(schema).get(array_name, "")) if pending else ""
    n = 0
    for message_id, event, severity, component_type in pending:
        try:
            if resolve_datadog_alert(vendor, array_name, message_id, event or "",
                                     severity=severity or "", component_type=component_type or "",
                                     location=location):
                with get_db_cursor() as cur:
                    cur.execute(
                        f"UPDATE {schema}.messages SET datadog_resolved=GETDATE() "
                        f"WHERE array_name=? AND vendor=? AND message_id=?",
                        (array_name, vendor, message_id),
                    )
                n += 1
        except Exception as e:
            logger.warning(f"[{array_name}] datadog-resolve for {message_id} failed (non-fatal): {e}")
    if n:
        logger.info(f"[{array_name}] resolved {n} {vendor} alerts in Datadog")
    return n
