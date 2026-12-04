"""
One timestamp format on the wire: ISO-8601 UTC with a `Z`.

The database stores naive timestamps that are UTC (history copied from SQL Server
is naive MST — the accepted design, docs/postgres-migration.md). Serialised as-is,
"2026-12-04T05:28:33" carries no offset and every browser parses it as LOCAL time,
so the UI showed times 6-7 h off (alert "Seen" after "Reported", Analytics x-axis
in the future, Hardware "as of" wrong). The API also emitted three styles: ISO with
a T, `str(datetime)` with a space, and legacy SQL Server text ("Oct 22 2026  2:13PM").

UtcJSONResponse (app/core/utc_response.py — the app's default response class, see
main.py) applies normalize_payload() to every JSON response:
  * offset-less date-times ("YYYY-MM-DD[T ]HH:MM[:SS[.ffffff]]") -> "...THH:MM:SS[.ffffff]Z"
  * legacy SQL Server text ("Mon DD YYYY HH:MMAM")              -> ISO + Z
Values that already carry an offset (vendor alert times such as
"2026-11-25T01:05:24-07:00") and date-only values ("2026-12-01") are untouched.
"""

import re
from datetime import datetime, timezone
from typing import Any, Optional

_NAIVE_ISO = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(:\d{2}(?:\.\d{1,9})?)?$")
_LEGACY = re.compile(r"^([A-Z][a-z]{2}) +(\d{1,2}) (\d{4}) +(\d{1,2}):(\d{2})(AM|PM)$")


def iso_utc(value: Any) -> Optional[str]:
    """A datetime (naive = UTC) or timestamp string -> ISO-8601 UTC with Z.
    None/'' -> None; anything unparseable is returned unchanged as a string."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.isoformat() + "Z"
    return normalize_ts(str(value))


def normalize_ts(s: str) -> str:
    """Rewrite one string if it is an offset-less or legacy timestamp."""
    if len(s) < 16 or len(s) > 32:
        return s
    c = s[0]
    if c.isdigit():
        m = _NAIVE_ISO.match(s)
        if not m:
            return s
        return f"{m.group(1)}T{m.group(2)}{m.group(3) or ':00'}Z"
    if c.isalpha():
        m = _LEGACY.match(s)
        if not m:
            return s
        try:
            dt = datetime.strptime(" ".join(m.groups()[:4]) + f":{m.group(5)}{m.group(6)}",
                                   "%b %d %Y %I:%M%p")
        except ValueError:
            return s
        return dt.isoformat() + "Z"
    return s


def normalize_payload(obj: Any) -> Any:
    """Walk a JSON-ready structure and normalise every timestamp string."""
    if isinstance(obj, str):
        return normalize_ts(obj)
    if isinstance(obj, dict):
        return {k: normalize_payload(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [normalize_payload(v) for v in obj]
    if isinstance(obj, datetime):
        return iso_utc(obj)
    return obj
