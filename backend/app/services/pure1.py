"""
Pure1 licensing: Evergreen subscriptions, subscription licences (reserved vs used
capacity), and per-array subscription assets and support contracts, read from the
Pure1 REST API (api.pure1.purestorage.com) once a day.

Auth (read-only API registration in Pure1 Manage): a JWT {iss: App ID} signed RS256
with the registered private key is exchanged at /oauth2/1.0/token for a bearer token
(~10 h). Both come from KeePass, read through PURE1_KEEPASS_URL (default KEEPASS_URL):
  PURE1_APP_ID_KEY       Password = App ID (pure1:apikey:...)
  PURE1_PRIVATE_KEY_KEY  Password = the PKCS#8 private key as ONE line (base64 body,
                         no BEGIN/END lines): the broker returns only Username and
                         Password, so the key can't live in notes or an attachment.

Storage (Postgres only; SQL Server is rollback-only): three snapshot tables, replaced
as a whole on each successful run, so a failed run keeps the last good data:
  pure1_subscriptions  one row per subscription (service, status, term, dates)
  pure1_licenses       one row per subscription licence: reserved and effective-used
                       bytes, average on-demand bytes, data reduction, array count
  pure1_assets         one row per array: licence / subscription, activation,
                       support contract dates, Pure1's capacity and used bytes, and
                       the ORBITS array_name it matches (case-insensitive name)

Evergreen//One capacity is EFFECTIVE (after data reduction), unlike the physical
used capacity ORBITS shows elsewhere: the two are not comparable one to one.
"""

import logging
import time
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from app.core.config import get_settings
from app.db.session import get_db_cursor, is_postgres

logger = logging.getLogger("usm.pure1")
settings = get_settings()

TOKEN_PATH = "/oauth2/1.0/token"
API_PREFIX = "/api/1.latest"
PAGE_LIMIT = 200
HTTP_TIMEOUT = 60

# ---------------------------------------------------------------------------
# Pure helpers (no I/O): unit-tested in tests/test_pure1.py
# ---------------------------------------------------------------------------

def pem_from_one_line(one_line: str) -> str:
    """The KeePass one-line key body -> a PEM private key (64-char lines)."""
    body = "".join((one_line or "").split())
    if body.startswith("-----BEGIN"):
        raise ValueError("expected the key body only, without BEGIN/END lines")
    if not body:
        raise ValueError("empty private key")
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END PRIVATE KEY-----\n"


def ms_date(v) -> Optional[date]:
    """Pure1 timestamp (epoch milliseconds) -> UTC date; None stays None."""
    if v is None or v == "":
        return None
    try:
        return datetime.fromtimestamp(float(v) / 1000, tz=timezone.utc).date()
    except (TypeError, ValueError, OverflowError):
        return None


def metric_value(m) -> Optional[float]:
    """Pure1 wraps numbers as {"data": n, "unit": ..., "metric": ...}."""
    if isinstance(m, dict):
        v = m.get("data")
    else:
        v = m
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def subscription_rows(items: List[dict]) -> List[dict]:
    return [{
        "id": s.get("id") or s.get("name"),
        "name": s.get("name"),
        "service": s.get("service"),
        "status": s.get("status"),
        "start_date": ms_date(s.get("start_date")),
        "expiration_date": ms_date(s.get("expiration_date")),
        "term_months": s.get("subscription_term"),
    } for s in items if s.get("id") or s.get("name")]


def license_rows(items: List[dict]) -> List[dict]:
    return [{
        "id": l.get("id") or l.get("name"),
        "name": l.get("name"),
        "subscription_name": (l.get("subscription") or {}).get("name"),
        "service_tier": l.get("service_tier"),
        "start_date": ms_date(l.get("start_date")),
        "expiration_date": ms_date(l.get("expiration_date")),
        "reserved_bytes": metric_value(l.get("reservation")),
        "effective_used_bytes": metric_value(l.get("usage")),
        "on_demand_avg_bytes": metric_value(l.get("average_on_demand")),
        "data_reduction": metric_value(l.get("pre_ratio")),
        "array_count": sum(1 for r in (l.get("resources") or []) if r.get("resource_type") == "arrays"),
    } for l in items if l.get("id") or l.get("name")]


def asset_rows(assets: List[dict], contracts: List[dict], orbits_names: List[str]) -> List[dict]:
    """One row per array: its subscription asset, joined to its support contract
    (by array name) and to the ORBITS array of the same name (case-insensitive)."""
    by_lower = {n.lower(): n for n in orbits_names if n}
    support: Dict[str, Tuple[Optional[date], Optional[date]]] = {}
    for c in contracts:
        name = ((c.get("resource") or {}).get("name") or "").lower()
        if not name:
            continue
        start, end = ms_date(c.get("start_date")), ms_date(c.get("end_date"))
        # several contracts per array: keep the one that runs longest
        if name not in support or (end and (support[name][1] is None or end > support[name][1])):
            support[name] = (start, end)
    rows = []
    for a in assets:
        name = a.get("name")
        if not name:
            continue
        arr = a.get("array") or {}
        space = arr.get("space") or {}
        s_start, s_end = support.get(name.lower(), (None, None))
        rows.append({
            "name": name,
            "array_name": by_lower.get(name.lower()),
            "model": arr.get("model"),
            "version": arr.get("version"),
            "license_name": (a.get("license") or {}).get("name"),
            "subscription_name": (a.get("subscription") or {}).get("name"),
            "activation_date": ms_date(a.get("activation_date")),
            "end_of_life_date": ms_date(a.get("end_of_life_date")),
            "support_start": s_start,
            "support_end": s_end,
            "capacity_bytes": metric_value(space.get("capacity")),
            "used_bytes": metric_value(space.get("total_used")),
        })
    # arrays with a support contract but no subscription asset (perpetual / Forever)
    seen = {r["name"].lower() for r in rows}
    for c in contracts:
        name = (c.get("resource") or {}).get("name")
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        s_start, s_end = support[name.lower()]
        rows.append({"name": name, "array_name": by_lower.get(name.lower()), "model": None, "version": None,
                     "license_name": None, "subscription_name": None, "activation_date": None,
                     "end_of_life_date": None, "support_start": s_start, "support_end": s_end,
                     "capacity_bytes": None, "used_bytes": None})
    return rows


# ---------------------------------------------------------------------------
# Pure1 API
# ---------------------------------------------------------------------------

def _keepass_password(key: str) -> str:
    base = (settings.pure1_keepass_url or settings.keepass_url).rstrip("/")
    resp = requests.get(f"{base}/{key}", timeout=15)
    resp.raise_for_status()
    pw = (resp.json() or {}).get("Password") or ""
    if not pw:
        raise RuntimeError(f"KeePass entry '{key}' has no password")
    return pw


def _token(app_id: str, private_key_pem: str) -> str:
    from jose import jwt
    now = int(time.time())
    assertion = jwt.encode({"iss": app_id, "iat": now, "exp": now + 300}, private_key_pem, algorithm="RS256")
    resp = requests.post(
        settings.pure1_api_url.rstrip("/") + TOKEN_PATH,
        data={"grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
              "subject_token": assertion,
              "subject_token_type": "urn:ietf:params:oauth:token-type:jwt"},
        timeout=HTTP_TIMEOUT)
    if resp.status_code != 200:
        raise RuntimeError(f"Pure1 token exchange failed: HTTP {resp.status_code} {resp.text[:200]}")
    return resp.json()["access_token"]


def _get_all(session: requests.Session, path: str, params: Optional[dict] = None) -> List[dict]:
    """Every item of a Pure1 collection, following continuation_token."""
    url = settings.pure1_api_url.rstrip("/") + API_PREFIX + "/" + path.lstrip("/")
    q = {"limit": PAGE_LIMIT, **(params or {})}
    items: List[dict] = []
    for _ in range(100):  # hard stop; the fleet is ~35 arrays
        resp = session.get(url, params=q, timeout=HTTP_TIMEOUT)
        if resp.status_code != 200:
            raise RuntimeError(f"Pure1 GET {path}: HTTP {resp.status_code} {resp.text[:200]}")
        body = resp.json() or {}
        items.extend(body.get("items") or [])
        token = body.get("continuation_token")
        if not token:
            break
        q = {"limit": PAGE_LIMIT, "continuation_token": token}
    return items


def fetch() -> Dict[str, List[dict]]:
    """Read everything from Pure1 (raw items). Raises on any failure."""
    app_id = _keepass_password(settings.pure1_app_id_key)
    pem = pem_from_one_line(_keepass_password(settings.pure1_private_key_key))
    token = _token(app_id, pem)
    with requests.Session() as s:
        s.headers.update({"Authorization": f"Bearer {token}", "User-Agent": "orbits-pure1"})
        return {
            "subscriptions": _get_all(s, "subscriptions"),
            "licenses": _get_all(s, "subscription-licenses"),
            "assets": _get_all(s, "subscription-assets"),
            "contracts": _get_all(s, "arrays/support-contracts"),
        }


# ---------------------------------------------------------------------------
# Storage (Postgres)
# ---------------------------------------------------------------------------

_TABLES = {
    "pure1_subscriptions": """
        "id" varchar(64) PRIMARY KEY, "name" varchar(128), "service" varchar(128),
        "status" varchar(64), "start_date" date, "expiration_date" date,
        "term_months" integer, "collected_at" timestamp NOT NULL""",
    "pure1_licenses": """
        "id" varchar(64) PRIMARY KEY, "name" varchar(128), "subscription_name" varchar(128),
        "service_tier" varchar(128), "start_date" date, "expiration_date" date,
        "reserved_bytes" double precision, "effective_used_bytes" double precision,
        "on_demand_avg_bytes" double precision, "data_reduction" double precision,
        "array_count" integer, "collected_at" timestamp NOT NULL""",
    "pure1_assets": """
        "name" varchar(255) PRIMARY KEY, "array_name" varchar(255), "model" varchar(64),
        "version" varchar(32), "license_name" varchar(128), "subscription_name" varchar(128),
        "activation_date" date, "end_of_life_date" date, "support_start" date, "support_end" date,
        "capacity_bytes" double precision, "used_bytes" double precision,
        "collected_at" timestamp NOT NULL""",
}
_COLUMNS = {
    "pure1_subscriptions": ["id", "name", "service", "status", "start_date", "expiration_date", "term_months"],
    "pure1_licenses": ["id", "name", "subscription_name", "service_tier", "start_date", "expiration_date",
                       "reserved_bytes", "effective_used_bytes", "on_demand_avg_bytes", "data_reduction",
                       "array_count"],
    "pure1_assets": ["name", "array_name", "model", "version", "license_name", "subscription_name",
                     "activation_date", "end_of_life_date", "support_start", "support_end",
                     "capacity_bytes", "used_bytes"],
}


def _table(name: str) -> str:
    from app.db.pg_compat import physical_name, physical_schema
    return f'"{physical_schema()}"."{physical_name(name)}"'


def ensure_tables() -> None:
    with get_db_cursor() as cur:
        for name, cols in _TABLES.items():
            cur.execute_native(f"CREATE TABLE IF NOT EXISTS {_table(name)} ({cols})")


def save(rows: Dict[str, List[dict]]) -> Dict[str, int]:
    """Replace the three snapshot tables in one transaction."""
    ensure_tables()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    counts = {}
    with get_db_cursor() as cur:
        for name, cols in _COLUMNS.items():
            data = rows[name]
            cur.execute_native(f"DELETE FROM {_table(name)}")
            sql = (f"INSERT INTO {_table(name)} ({', '.join(f'{chr(34)}{c}{chr(34)}' for c in cols)}, \"collected_at\") "
                   f"VALUES ({', '.join(['%s'] * (len(cols) + 1))})")
            for r in data:
                cur.execute_native(sql, tuple(r.get(c) for c in cols) + (now,))
            counts[name] = len(data)
    return counts


def _orbits_pure_arrays() -> List[str]:
    schema = settings.db_schema
    with get_db_cursor() as cur:
        cur.execute(f"SELECT array_name FROM {schema}.managed_arrays WHERE vendor = 'pure'")
        return [r[0] for r in cur.fetchall()]


def run_sync() -> Dict[str, Any]:
    """Scheduler entry point: fetch from Pure1 and replace the snapshot tables."""
    if not settings.pure1_enabled:
        return {"enabled": False}
    if not is_postgres():
        return {"enabled": True, "skipped": "Pure1 tables are Postgres-only"}
    t0 = time.monotonic()
    raw = fetch()
    rows = {
        "pure1_subscriptions": subscription_rows(raw["subscriptions"]),
        "pure1_licenses": license_rows(raw["licenses"]),
        "pure1_assets": asset_rows(raw["assets"], raw["contracts"], _orbits_pure_arrays()),
    }
    counts = save(rows)
    unmatched = sorted(r["name"] for r in rows["pure1_assets"] if not r["array_name"])
    return {"enabled": True, **counts, "unmatched_arrays": unmatched,
            "duration_s": round(time.monotonic() - t0, 1)}


# ---------------------------------------------------------------------------
# Reads (API + lifecycle feed)
# ---------------------------------------------------------------------------

def _rows(name: str) -> List[dict]:
    cols = _COLUMNS[name] + ["collected_at"]
    with get_db_cursor() as cur:
        cur.execute_native(f"SELECT {', '.join(chr(34) + c + chr(34) for c in cols)} FROM {_table(name)}")
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def read_all() -> Dict[str, List[dict]]:
    """The stored snapshot; empty lists before the first run (or off Postgres)."""
    if not is_postgres():
        return {n: [] for n in _COLUMNS}
    try:
        return {n: _rows(n) for n in _COLUMNS}
    except Exception as e:  # tables not created yet (job never ran)
        if "does not exist" in str(e):
            return {n: [] for n in _COLUMNS}
        raise
