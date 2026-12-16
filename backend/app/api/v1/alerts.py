"""
Alerts API — unified alert feed across all vendors.
"""

from typing import List, Optional
from fastapi import APIRouter, Query
from fastapi.concurrency import run_in_threadpool

from app.db.session import get_db_cursor, rows_to_dicts
from app.schemas.alert import AlertSchema
from app.core.config import get_settings
from app.core.timefmt import iso_utc
from app.services import fleet_scope

router = APIRouter(prefix="/alerts", tags=["alerts"])
settings = get_settings()
SCHEMA = settings.db_schema

ALERT_SORT_COLS = {
    "id", "array_name", "vendor", "severity", "event",
    "component_name", "opened", "closed", "occurrence_count", "last_seen",
    "event_occurrences",
}

# "Paged to Datadog": datadog_notified is stamped when the event is sent and kept
# after the recovery (datadog_resolved). Alerts recovered before datadog_resolved
# existed had datadog_notified cleared and keep only their event id / link.
PAGED_SQL = (
    "(m.datadog_notified IS NOT NULL OR COALESCE(m.datadog_event_id, '') <> '' "
    "OR COALESCE(m.datadog_event_url, '') <> '')"
)


def _fetch_alerts(
    array_name: Optional[str],
    severity: Optional[str],
    vendor: Optional[str],
    resolved: Optional[bool],
    suppressed: bool,
    limit: int,
    offset: int,
    sort_by: Optional[str] = None,
    sort_dir: str = "desc",
    paged: Optional[bool] = None,
    event: Optional[str] = None,
    group: Optional[str] = None,
) -> dict:
    # Filters compare case-insensitively, as SQL Server's collation did (Postgres
    # compares text exactly, so ?severity=Critical matched nothing).
    where = ["m.suppressed = ?"]
    params: list = [1 if suppressed else 0]

    if array_name:
        where.append("LOWER(m.array_name) = LOWER(?)")
        params.append(array_name)
    # Severity is applied after collapsing in the Active view (below), so a problem
    # counts under the severity of its latest firing, exactly as on the Dashboard.
    sev_filter = "LOWER(m.severity) = LOWER(?)" if severity else None
    if sev_filter and resolved is not False:
        where.append(sev_filter)
        params.append(severity)
    if vendor:
        where.append("LOWER(m.vendor) = LOWER(?)")
        params.append(vendor)
    if event:
        where.append("m.event = ?")
        params.append(event)
    if resolved is not None:
        where.append("m.resolved = ?")
        params.append(1 if resolved else 0)

    # Same scope as the Dashboard: alerts on disabled arrays and on duplicate
    # identities of one cluster (a NetApp reached as cluster-mgmt + each node) are
    # not listed. An explicit array_name filter shows that array regardless.
    if not array_name:
        excluded = sorted({n.lower() for n in fleet_scope.load_scope().excluded if n})
        if excluded:
            where.append(f"LOWER(m.array_name) NOT IN ({', '.join('?' * len(excluded))})")
            params.extend(excluded)

    # Paged filter: applied after collapsing in the Active view (like severity), so it
    # matches the badge on the row that is shown.
    paged_filter = None
    if paged is not None:
        paged_filter = PAGED_SQL if paged else f"NOT {PAGED_SQL}"
        if resolved is not False:
            where.append(paged_filter)

    where_clause = " WHERE " + " AND ".join(where)

    # Active view: one row per open problem (array + event + component) — the
    # latest firing; repeats show in Occurrences. Matches the Dashboard count
    # (fleet_scope.open_alert_groups_sql). Resolved / All list every row (history).
    collapse = resolved is False
    # group="event" (Active view only): one row per array + event across its components
    # (e.g. one expired-certificate event on six SVMs), the latest firing, with
    # component_count = how many open component-level problems it stands for.
    by_event = collapse and group == "event"

    # Sorting
    direction = "DESC" if sort_dir.lower() == "desc" else "ASC"
    if sort_by == "event_occurrences":
        order = f"event_occurrences {direction}, m.id DESC"
    elif sort_by and sort_by in ALERT_SORT_COLS:
        order = f"m.{sort_by} {direction}, m.id DESC"
    else:
        order = "m.id DESC"

    # Total count
    if by_event:
        source = (
            f"(SELECT g.*, ROW_NUMBER() OVER (PARTITION BY g.array_name, g.event ORDER BY g.id DESC) AS ev_rn, "
            f"COUNT(*) OVER (PARTITION BY g.array_name, g.event) AS component_count "
            f"FROM (SELECT m.*, ROW_NUMBER() OVER (PARTITION BY m.array_name, m.event, "
            f"COALESCE(m.component_name, '') ORDER BY m.id DESC) AS grp_rn "
            f"FROM {SCHEMA}.messages m WITH (NOLOCK){where_clause}) g WHERE g.grp_rn = 1) m"
        )
        outer_where = " WHERE m.ev_rn = 1"
    elif collapse:
        source = (
            f"(SELECT m.*, ROW_NUMBER() OVER (PARTITION BY m.array_name, m.event, "
            f"COALESCE(m.component_name, '') ORDER BY m.id DESC) AS grp_rn "
            f"FROM {SCHEMA}.messages m WITH (NOLOCK){where_clause}) m"
        )
        outer_where = " WHERE m.grp_rn = 1"
    if collapse:
        if sev_filter:
            outer_where += f" AND {sev_filter}"
            params.append(severity)
        if paged_filter:
            outer_where += f" AND {paged_filter}"
    else:
        source = f"{SCHEMA}.messages m WITH (NOLOCK)"
        outer_where = where_clause

    with get_db_cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) FROM {source}{outer_where}", params)
        total = cursor.fetchone()[0]

    # Paginated data. event_occurrences = unified "how many times this event
    # occurred on this array" = SUM(occurrence_count) over the same (array, event)
    # signature (active + resolved), correct for both stable-id and
    # insert-per-event vendors.
    #
    # One grouped pass joined in, not a correlated SUM per row: that ran once for
    # every row up to OFFSET+LIMIT (~110k-row table), so sorting by
    # event_occurrences or paging deep took ~30 s and hit the statement timeout.
    sql = (
        f"SELECT m.*, eo.event_occurrences "
        f"FROM {source} "
        f"LEFT JOIN ("
        f"  SELECT array_name, event, SUM(occurrence_count) AS event_occurrences "
        f"  FROM {SCHEMA}.messages WITH (NOLOCK) WHERE suppressed = 0 "
        f"  GROUP BY array_name, event"
        f") eo ON eo.array_name = m.array_name AND eo.event = m.event"
        f"{outer_where} "
        f"ORDER BY {order} OFFSET ? ROWS FETCH NEXT ? ROWS ONLY"
    )
    with get_db_cursor() as cursor:
        cursor.execute(sql, params + [offset, limit])
        rows = rows_to_dicts(cursor, cursor.fetchall())

    return {"total": total, "rows": rows}


@router.get("")
async def list_alerts(
    array_name: Optional[str] = Query(default=None),
    severity: Optional[str] = Query(default=None),
    vendor: Optional[str] = Query(default=None),
    resolved: Optional[bool] = Query(default=None),
    suppressed: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    sort_by: Optional[str] = Query(default=None),
    sort_dir: str = Query(default="desc"),
    paged: Optional[bool] = Query(default=None, description="true = only alerts sent to Datadog"),
    event: Optional[str] = Query(default=None, description="exact event name"),
    group: Optional[str] = Query(default=None, pattern="^event$",
                                 description="Active view only: 'event' = one row per array + event"),
):
    """List alerts with pagination, filtering, and sorting."""
    result = await run_in_threadpool(
        _fetch_alerts, array_name, severity, vendor, resolved, suppressed,
        limit, offset, sort_by, sort_dir, paged, event, group,
    )
    return {
        "total": result["total"],
        "limit": limit,
        "offset": offset,
        "data": [_row_to_alert(r) for r in result["rows"]],
    }


def _row_to_alert(row: dict) -> AlertSchema:
    return AlertSchema(
        id=row.get("id"),
        array_name=row.get("array_name", ""),
        vendor=row.get("vendor", "pure"),
        message_id=row.get("message_id"),
        event=row.get("event"),
        severity=row.get("severity", "unknown"),
        component_type=row.get("component_type"),
        component_name=row.get("component_name"),
        opened=row.get("opened"),
        closed=row.get("closed"),
        expected=row.get("expected"),
        actual=row.get("actual"),
        collected_at=row.get("collected_at"),
        teams_notified=iso_utc(row.get("teams_notified")),
        snow_ticket=row.get("snow_ticket"),
        datadog_notified=iso_utc(row.get("datadog_notified")),
        datadog_event_id=row.get("datadog_event_id"),
        datadog_event_url=row.get("datadog_event_url"),
        datadog_resolved=iso_utc(row.get("datadog_resolved")),
        datadog_paged=bool(row.get("datadog_notified") or row.get("datadog_event_id")
                           or row.get("datadog_event_url")),
        occurrence_count=row.get("occurrence_count") or 1,
        event_occurrences=row.get("event_occurrences"),
        component_count=row.get("component_count"),
        first_seen=iso_utc(row.get("first_seen")),
        last_seen=iso_utc(row.get("last_seen")),
        suppressed=bool(row.get("suppressed", 0)),
        resolved=bool(row.get("resolved", 0)),
    )
