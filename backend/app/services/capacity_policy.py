"""
Capacity policy: the operating reserve and the utilisation thresholds.

One definition, used by every capacity endpoint (arrays, fleet stats, capacity
breakdown, daily trend / projection, forecast, growth, fleet overview, Excel
export):

  * Reserve — CAPACITY_RESERVE_PCT (default 25) of each array's vendor-reported
    usable capacity is held back as operating overhead. 1 PB usable counts as
    750 TB **effective usable**. The vendor figure is still reported unchanged.
  * Effective utilisation = used / effective usable. It can exceed 100% (the
    array is eating into the reserve) — reported as is, never clamped.
  * End-of-life arrays (services/array_lifecycle) add only their used capacity
    to fleet totals, with no reserve taken off it. Callers pass that part as
    `exempt`: effective usable = (usable - exempt) * (1 - reserve) + exempt.
  * Levels — effective utilisation >= CAPACITY_WARN_PCT (65) is "warning",
    >= CAPACITY_CRIT_PCT (75) is "critical". The frontend mirrors these in
    frontend/src/utils/capacity.ts.

Pure functions, no database: safe to import anywhere (API, scheduler, chat).
"""

from datetime import datetime, timedelta
from typing import Optional

from app.core.config import get_settings

OK = "ok"
WARNING = "warning"
CRITICAL = "critical"


def reserve_pct() -> float:
    """The configured reserve, clamped to 0..90 %."""
    pct = float(get_settings().capacity_reserve_pct or 0)
    return min(max(pct, 0.0), 90.0)


def reserve_factor() -> float:
    """Share of vendor usable that counts as effective usable (0.75 by default)."""
    return 1.0 - reserve_pct() / 100.0


def warn_pct() -> float:
    return float(get_settings().capacity_warn_pct)


def crit_pct() -> float:
    return float(get_settings().capacity_crit_pct)


def effective_usable(usable: Optional[float], exempt: float = 0.0) -> Optional[float]:
    """Vendor usable -> effective usable, in the same unit (bytes, TiB…).
    `exempt` is the part of `usable` that is end-of-life arrays' used capacity:
    it counts in full (no reserve on capacity that will never take new data)."""
    if usable is None:
        return None
    exempt = min(max(float(exempt or 0.0), 0.0), float(usable))
    return (float(usable) - exempt) * reserve_factor() + exempt


def effective_util_pct(used: Optional[float], usable: Optional[float],
                       exempt: float = 0.0) -> Optional[float]:
    """used / effective usable * 100 (may exceed 100). None without a usable figure."""
    if used is None or usable is None:
        return None
    eff = effective_usable(usable, exempt)
    if not eff or eff <= 0:
        return None
    return float(used) / eff * 100.0


def effective_from_vendor_pct(vendor_pct: Optional[float]) -> Optional[float]:
    """Vendor utilisation % (used / usable) -> effective utilisation %."""
    if vendor_pct is None:
        return None
    factor = reserve_factor()
    return float(vendor_pct) / factor if factor > 0 else None


def array_effective_util_pct(used_bytes, total_bytes, vendor_pct) -> Optional[float]:
    """Effective utilisation for one array row: from bytes when both are known,
    else derived from the vendor's own %."""
    try:
        if used_bytes is not None and total_bytes is not None and float(total_bytes) > 0:
            return effective_util_pct(float(used_bytes), float(total_bytes))
    except (TypeError, ValueError):
        pass
    try:
        return effective_from_vendor_pct(float(vendor_pct)) if vendor_pct is not None else None
    except (TypeError, ValueError):
        return None


def capacity_level(pct: Optional[float]) -> Optional[str]:
    """ok | warning | critical for an effective utilisation %; None if unknown."""
    if pct is None:
        return None
    if pct >= crit_pct():
        return CRITICAL
    if pct >= warn_pct():
        return WARNING
    return OK


def round_or_none(v: Optional[float], nd: int = 2) -> Optional[float]:
    return round(v, nd) if v is not None else None


def effective_projection(used: float, usable: float, slope_per_day: float,
                         stable_slope: float, exempt: float = 0.0) -> dict:
    """Headroom and time-to-full against EFFECTIVE usable.

    `used`, `usable` and `slope_per_day` share one unit (TiB, TiB/day). Already at
    or past effective usable -> 0 days (full today), whatever the trend; growing
    faster than `stable_slope` -> headroom / slope days; otherwise not filling.
    """
    eff = effective_usable(usable, exempt) or 0.0
    headroom = eff - used
    days: Optional[int] = None
    if eff > 0 and headroom <= 0:
        days = 0
    elif slope_per_day > stable_slope:
        days = int(round(headroom / slope_per_day))
    return {
        "effective_usable_tb": round(eff, 2),
        "effective_headroom_tb": round(max(headroom, 0.0), 2),
        "effective_days_to_full": days,
        "effective_projected_full_date": (
            (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d") if days is not None else None),
    }


def policy() -> dict:
    """The policy as the UI needs it for labels (GET /analytics/capacity-policy)."""
    return {
        "capacity_reserve_pct": reserve_pct(),
        "capacity_warn_pct": warn_pct(),
        "capacity_crit_pct": crit_pct(),
    }
