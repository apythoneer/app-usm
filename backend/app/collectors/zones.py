"""
Collector routing: which collector polls which array.

Each array belongs to one network zone: managed_arrays.collector_zone, or
COLLECTOR_HOME_ZONE (default "aws") when empty. A collector with COLLECTOR_ZONE set
polls only its zone's arrays, and only the home-zone collector runs the fleet-wide
jobs. With COLLECTOR_ZONE unset a collector polls every array (the legacy behaviour).

Today: the AWS EKS collector is the home zone; the AKS collector ("azure") polls the
arrays AWS can't reach (Azure Pure CBS + CVOs, and the 3PARs, whose WSAPI port 8080
times out from AWS).
"""

from app.core.config import get_settings
from app.schemas.array import ArrayConfig


def _norm(z) -> str:
    return (z or "").strip().lower()


def array_zone(array: ArrayConfig) -> str:
    """The zone whose collector polls this array."""
    return _norm(array.collector_zone) or _norm(get_settings().collector_home_zone)


def in_my_zone(array: ArrayConfig) -> bool:
    mine = _norm(get_settings().collector_zone)
    return not mine or array_zone(array) == mine


def runs_fleet_jobs() -> bool:
    """Fleet-wide jobs (daily stats, cleanups, inventory sync, capacity alerts) run once,
    on the home-zone collector, never on a satellite."""
    s = get_settings()
    mine = _norm(s.collector_zone)
    return not mine or mine == _norm(s.collector_home_zone)
